"""The gateway's pre-dispatch budget check for metered hops (SP-ANTHROPIC-BUDGET-GUARD D2, D3).

The chain walk (:meth:`~repoach.llm_proxy.api.services.ClaudeProxyService._stream_with_failover`)
asks :func:`skip_for_budget` about every candidate before it dispatches
one, next to the rate-limit skip of SP-FAILOVER-SKIPS-BLOCKED-PROVIDER:
a candidate of a metered provider (``anthropic/*``, or any provider whose
resolved host is the Anthropic API host, amendment 0.14) whose estimate would
pass the budget, whose model has no price row, or whose spend table
cannot be read is skipped with zero dispatch cost and a named reason.
What happens next is ``[budget].on_exhausted``: the next hop of the
chain (``next_hop``, the default) or the end of the chain (``refuse``).

A metered candidate whose stream completed is recorded from the
``usage`` that stream reported (:class:`SpendMeter`); a complete stream
reporting no token records nothing.  An incomplete one (disconnect,
cancel, mid-stream failure, peek timeout) is recorded at the upper bound
(:func:`record_incomplete`, through
:func:`~repoach.providers.budget.record_upper_bound`): the reported prompt count, else the
estimate, and an output of at least ``max_tokens``.  A call the upstream
refused with a 4xx before any token, raised or in-band, is not recorded
(:meth:`MeteredCall.fail`, D11).  Each recorded call adds
one ``repoach_metering`` event (:func:`metering_event`) carrying its
cost and the running total, which the capability gateway hands to the
review process (:class:`~repoach.llm_proxy.api.models.agent_v1.Metering`).

The table lives in the gateway's state database
(``settings.breaker_probe_seed_db``, SP-PROXY-STATE-PERSIST) unless
``REPOACH_BUDGET_DB_PATH`` pins another file.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from loguru import logger
from pydantic import BaseModel, ConfigDict

from repoach.core.paths import project_root
from repoach.llm_proxy.api.models.agent_v1 import METERING_EVENT
from repoach.llm_proxy.providers.anthropic_messages import ANTHROPIC_DEFAULT_MAX_TOKENS
from repoach.llm_proxy.routing.refs import ModelRef
from repoach.providers.budget import (
    REFUSAL_LEDGER_UNWRITABLE,
    BudgetConfig,
    BudgetRefusedError,
    BudgetState,
    Reservation,
    admit,
    failed_call_is_billed,
    fallback_sentence,
    is_metered_provider,
    load_budget_config,
    price_spend,
    record_spend,
    record_upper_bound,
    refusal_head,
    refused_sentence,
    render_budget_line,
    request_max_tokens,
    request_prompt_tokens,
    reserve,
    state_json,
)
from repoach.providers.errors import ProviderConfigError
from repoach.providers.prices import SUBSCRIPTION_PROVIDERS

DEFAULT_HOST = "api.anthropic.com"
"""The host of a metered provider whose transport names no base URL."""


class BudgetSkip(BaseModel):
    """Why a metered candidate was not dispatched.

    Attributes:
        reason: One of :data:`~repoach.providers.budget.BUDGET_REFUSALS`.
        message: The first half of the refusal sentence
            (:func:`~repoach.providers.budget.refusal_head`): the figures
            for ``budget_exhausted``.
        state: The running total when it could be read.
    """

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    reason: str
    message: str
    state: BudgetState | None = None


def resolved_host(provider: Any) -> str:
    """The hostname a provider's transport posts to; ``""`` when it names no base URL."""
    base_url = str(getattr(provider, "_base_url", "") or "")
    if not base_url:
        return ""
    return urlparse(base_url).hostname or ""


def is_metered(candidate: ModelRef, host: str) -> bool:
    """True for a candidate the guard meters (D2, amendment 0.14).

    A provider named in :data:`~repoach.providers.budget.METERED_PROVIDERS`
    is metered whatever its host; any other candidate is metered when its
    resolved ``host`` is a metered host, so a generic provider pointed at
    ``api.anthropic.com`` under another name is refused like
    ``anthropic/*``. An empty host never meters by itself.
    """
    return is_metered_provider(candidate.provider_id, host)


def gateway_budget_config(state_db: str) -> BudgetConfig:
    """Return the gateway's budget, read once per process (D4).

    Args:
        state_db: The gateway's state database (``settings.breaker_probe_seed_db``).
    """
    return load_budget_config(project_root(), Path(state_db).expanduser())


def candidate_host(provider: Any) -> str:
    """Return the API host a metered provider's transport posts to (the price lookup key)."""
    return resolved_host(provider) or DEFAULT_HOST


def skip_for_budget(
    candidate: ModelRef, config: BudgetConfig, request: Any, *, host: str
) -> tuple[BudgetSkip | None, Reservation | None]:
    """Judge one candidate before dispatch and hold its estimate when it may go.

    The estimate's output bound is the request's ``max_tokens``, else the
    transport's default (:data:`ANTHROPIC_DEFAULT_MAX_TOKENS`), what the
    upstream would be allowed to produce.

    Args:
        candidate: The chain entry.
        config: The gateway's budget.
        request: The :class:`MessagesRequest` about to be sent.
        host: The API host the candidate's transport reaches.

    Returns:
        ``(None, None)`` for an unmetered candidate; ``(None, reservation)``
        for an admitted call, whose reservation the caller releases once
        the call is recorded or failed; ``(skip, None)`` naming the reason
        (``budget_exhausted``, ``unpriced_model``, ``budget_ledger_unwritable``)
        with its figures.
    """
    if not is_metered(candidate, host):
        return None, None
    max_tokens = request_max_tokens(request, default=ANTHROPIC_DEFAULT_MAX_TOKENS)
    try:
        reservation = reserve(
            config,
            host=host,
            model=candidate.model,
            prompt_tokens=request_prompt_tokens(request),
            max_tokens=max_tokens,
            on=datetime.now(UTC).date(),
        )
    except BudgetRefusedError as exc:
        return BudgetSkip(reason=exc.reason, message=refusal_head(exc), state=exc.state), None
    return None, reservation


class SpendMeter:
    """Reads the ``usage`` a metered stream reports, chunk by chunk.

    A transport yields whole events or single lines, so the text is kept
    and split on blank lines; every count takes the largest value seen on
    ``message_start`` or ``message_delta``, as ``aggregate_sse_stream`` does.
    ``completed`` turns True on ``message_stop`` or a ``message_delta``
    carrying a ``stop_reason``: only then are the counts final.
    """

    def __init__(self) -> None:
        self._pending = ""
        self.completed = False
        self.input = 0
        self.output = 0
        self.cache_read = 0
        self.cache_write = 0

    def feed(self, chunk: str | bytes) -> None:
        """Read the complete events of ``chunk`` (the rest waits for the next one)."""
        text = chunk.decode("utf-8", errors="replace") if isinstance(chunk, bytes) else chunk
        self._pending += text
        *events, self._pending = self._pending.split("\n\n")
        for event in events:
            self._read(event)

    def close(self) -> None:
        """Read whatever is left once the stream ended."""
        if self._pending.strip():
            self._read(self._pending)
        self._pending = ""

    def _read(self, event: str) -> None:
        for line in event.splitlines():
            if not line.startswith("data:"):
                continue
            try:
                data = json.loads(line[len("data:") :].strip())
            except json.JSONDecodeError as exc:
                logger.debug("budget_meter_skipped_line error={}", str(exc)[:120])
                continue
            if not isinstance(data, dict):
                continue
            usage: Any = None
            delta = data.get("delta")
            if data.get("type") == "message_stop" or (
                data.get("type") == "message_delta"
                and isinstance(delta, dict)
                and delta.get("stop_reason")
            ):
                self.completed = True
            if data.get("type") == "message_start":
                usage = (data.get("message") or {}).get("usage")
            elif data.get("type") == "message_delta" or "usage" in data:
                usage = data.get("usage")
            if isinstance(usage, dict):
                self.input = max(self.input, int(usage.get("input_tokens") or 0))
                self.output = max(self.output, int(usage.get("output_tokens") or 0))
                self.cache_read = max(
                    self.cache_read, int(usage.get("cache_read_input_tokens") or 0)
                )
                self.cache_write = max(
                    self.cache_write, int(usage.get("cache_creation_input_tokens") or 0)
                )

    @property
    def any_tokens(self) -> bool:
        """True when the stream reported any token (a billed call)."""
        return bool(self.input or self.output or self.cache_read or self.cache_write)


def record_metered(
    config: BudgetConfig,
    candidate: ModelRef,
    meter: SpendMeter,
    *,
    host: str,
    run_id: str,
) -> str | None:
    """Record a metered call that ran and return its ``repoach_metering`` event.

    Args:
        config: The gateway's budget.
        candidate: The chain entry that ran.
        meter: What its stream reported.
        host: The API host it reached.
        run_id: The dispatch id, kept on the row.

    Returns:
        The SSE event naming the cost and the new total, None when the
        stream reported no token (nothing billed, nothing recorded) or
        the row could not be written (logged; the next call is refused
        by :func:`skip_for_budget`, since a guard that cannot count does
        not admit).
    """
    meter.close()
    if not meter.any_tokens:
        return None
    try:
        row = price_spend(
            host=host,
            model=candidate.model,
            input_tokens=meter.input,
            output_tokens=meter.output,
            cache_read_tokens=meter.cache_read,
            cache_write_tokens=meter.cache_write,
            on=datetime.now(UTC).date(),
            run_id=run_id,
        )
        state = record_spend(config, row)
    except BudgetRefusedError as exc:
        logger.error(
            "budget_record_failed candidate={} reason={} message={}",
            f"{candidate.provider_id}/{candidate.model}",
            exc.reason,
            str(exc)[:300],
        )
        return None
    return metering_event(
        cost_usd=str(row.cost_usd),
        price_source=row.price_source,
        budget=state_json(state),
    )


class MeteredCall:
    """A metered candidate the guard admitted: its estimate is held until :meth:`finish`.

    The chain walk feeds every chunk the candidate's stream yields, then
    settles it once: :meth:`finish` records a complete stream from its
    real usage and an incomplete one at its upper bound
    (:func:`record_incomplete`); :meth:`fail` settles a call that failed
    by the one rule of D11, so a 4xx before any token is not recorded.
    The hold is released either way and the ``repoach_metering`` event
    returned.  Both are idempotent.
    """

    def __init__(
        self,
        config: BudgetConfig,
        candidate: ModelRef,
        reservation: Reservation,
        *,
        host: str,
        dispatch_id: str,
        prompt_tokens: int,
        max_tokens: int,
    ) -> None:
        self._config = config
        self._candidate = candidate
        self._reservation = reservation
        self._host = host
        self._dispatch_id = dispatch_id
        self._prompt_tokens = prompt_tokens
        self._max_tokens = max_tokens
        self._meter = SpendMeter()
        self._settled = False

    def feed(self, chunk: str | bytes) -> None:
        """Read the usage one chunk of the candidate's stream reports."""
        self._meter.feed(chunk)

    def finish(self) -> str | None:
        """Record what the call used (once), release its hold and return its metering event."""
        if self._settled:
            return None
        self._settled = True
        try:
            self._meter.close()
            if self._meter.completed:
                return record_metered(
                    self._config,
                    self._candidate,
                    self._meter,
                    host=self._host,
                    run_id=self._dispatch_id,
                )
            return record_incomplete(
                self._config,
                self._candidate,
                self._meter,
                prompt_tokens=self._prompt_tokens,
                max_tokens=self._max_tokens,
                host=self._host,
                run_id=self._dispatch_id,
            )
        finally:
            self._reservation.release()

    def fail(self, status: int | None, *, output_cap_exceeded: bool = False) -> str | None:
        """Settle a call that failed (once): record its upper bound unless the upstream refused it (D11).

        A call whose stream reported any token, or one
        :func:`~repoach.providers.budget.failed_call_is_billed` bills
        (no answer, a 5xx, a reply past its cap), is settled as
        :meth:`finish` does; a 4xx before any token is not recorded and
        its hold is released.

        Args:
            status: The upstream HTTP status behind the failure, raised or
                reported in-band; None when no answer came.
            output_cap_exceeded: The reply outgrew its cap.

        Returns:
            The ``repoach_metering`` event of a recorded call, else None.
        """
        if self._settled:
            return None
        self._meter.close()
        if self._meter.any_tokens or failed_call_is_billed(
            status, output_cap_exceeded=output_cap_exceeded
        ):
            return self.finish()
        self._settled = True
        self._reservation.release()
        return None


class BudgetRefusal:
    """A metered candidate the guard refused, with what the chain does next (D3).

    Attributes:
        reason: ``budget_exhausted``, ``unpriced_model`` or ``budget_ledger_unwritable``.
        refuse: True under ``on_exhausted = "refuse"``: the chain ends here.
        message: The first half of the refusal sentence (the figures).
        state: The running total when it could be read.
    """

    def __init__(self, skip: BudgetSkip, *, refuse: bool) -> None:
        self.reason = skip.reason
        self.message = skip.message
        self.state = skip.state
        self.refuse = refuse

    def stop_message(self) -> str:
        """``<figures>; next hop not taken``: the chain's terminal error."""
        note = refused_sentence(self.message)
        logger.error("proxy_chain_budget_refused reason={} note={}", self.reason, note)
        return note

    def fallback_event(self, served_by: str, provider_id: str, *, dispatch_id: str) -> str:
        """Name the hop that served instead, never silently: log ``budget_exhausted_fallback`` and return the event."""
        note = fallback_sentence(
            self.message, served_by, subscription=provider_id in SUBSCRIPTION_PROVIDERS
        )
        budget = state_json(self.state) if self.state is not None else None
        logger.warning(
            "budget_exhausted_fallback",
            dispatch_id=dispatch_id,
            reason=self.reason,
            served_by=served_by,
            note=note,
            budget=budget,
        )
        return metering_event(refusal=self.reason, served_by=served_by, note=note, budget=budget)


class BudgetDispatchGuard:
    """The budget guard as the chain walk sees it: one :meth:`judge` per candidate.

    :meth:`preview_headers` says the same before the stream starts, for a
    ``/v1/messages`` client that reads headers rather than the
    ``repoach_metering`` event.

    The dispatch service takes it as an injected collaborator (its
    ``dispatch_guard``), so the dispatch layer imports nothing of the
    budget: the composition root (``llm_proxy.api.routes``) wires it.
    """

    def __init__(self, state_db: str) -> None:
        self._state_db = state_db

    def judge(
        self, candidate: ModelRef, provider: Any, request: Any, *, dispatch_id: str
    ) -> tuple[MeteredCall | None, BudgetRefusal | None]:
        """Judge one candidate before dispatch.

        Returns:
            ``(None, None)`` for an unmetered candidate, ``(call, None)``
            for an admitted metered one, ``(None, refusal)`` for a refused
            one; a budget configuration that cannot be read refuses
            (``budget_ledger_unwritable``) under the default ``next_hop``.
        """
        if not is_metered(candidate, resolved_host(provider)):
            return None, None
        try:
            config = gateway_budget_config(self._state_db)
        except ProviderConfigError as exc:
            skip = BudgetSkip(reason=REFUSAL_LEDGER_UNWRITABLE, message=str(exc))
            return None, BudgetRefusal(skip, refuse=False)
        host = candidate_host(provider)
        skip, reservation = skip_for_budget(candidate, config, request, host=host)
        if skip is not None:
            logger.warning(
                "proxy_chain_skip_budget",
                dispatch_id=dispatch_id,
                candidate=f"{candidate.provider_id}/{candidate.model}",
                reason=skip.reason,
                refusal=skip.message,
                on_exhausted=config.on_exhausted,
            )
            return None, BudgetRefusal(skip, refuse=config.on_exhausted == "refuse")
        if reservation is None:
            return None, None
        return (
            MeteredCall(
                config,
                candidate,
                reservation,
                host=host,
                dispatch_id=dispatch_id,
                prompt_tokens=request_prompt_tokens(request),
                max_tokens=request_max_tokens(request, default=ANTHROPIC_DEFAULT_MAX_TOKENS),
            ),
            None,
        )

    def preview_headers(
        self, candidates: list[tuple[ModelRef, Any]], request: Any
    ) -> dict[str, str]:
        """Judge the chain's first metered hop without holding anything; return the headers saying it.

        ``x-repoach-budget-refusal`` (the reason), ``x-repoach-budget-note``
        (the figures, then ``next hop not taken`` or the hop expected to
        serve) and ``x-repoach-budget-next-hop`` when a metered hop would
        be refused; ``x-repoach-budget`` (the budget line) when it would be
        admitted; nothing for a chain with no metered hop.  The walk may
        still differ (another call can land in between); the walk's own
        ``repoach_metering`` event names what actually served.
        """
        for index, (candidate, provider) in enumerate(candidates):
            if not is_metered(candidate, resolved_host(provider)):
                continue
            try:
                config = gateway_budget_config(self._state_db)
            except ProviderConfigError as exc:
                return {
                    "x-repoach-budget-refusal": REFUSAL_LEDGER_UNWRITABLE,
                    "x-repoach-budget-note": _ascii(str(exc)[:300]),
                }
            max_tokens = request_max_tokens(request, default=ANTHROPIC_DEFAULT_MAX_TOKENS)
            try:
                state = admit(
                    config,
                    host=candidate_host(provider),
                    model=candidate.model,
                    prompt_tokens=request_prompt_tokens(request),
                    max_tokens=max_tokens,
                    on=datetime.now(UTC).date(),
                )
            except BudgetRefusedError as exc:
                head = refusal_head(exc)
                later = [
                    f"{ref.provider_id}/{ref.model}"
                    for ref, _provider in candidates[index + 1 :]
                    if not is_metered(ref, resolved_host(_provider))
                ]
                if config.on_exhausted == "refuse" or not later:
                    return {
                        "x-repoach-budget-refusal": exc.reason,
                        "x-repoach-budget-note": _ascii(refused_sentence(head)),
                    }
                return {
                    "x-repoach-budget-refusal": exc.reason,
                    "x-repoach-budget-note": _ascii(f"{head}; next hop: {later[0]}"),
                    "x-repoach-budget-next-hop": later[0],
                }
            return {"x-repoach-budget": render_budget_line(state, warn_ratio=config.warn_ratio)}
        return {}


def record_incomplete(
    config: BudgetConfig,
    candidate: ModelRef,
    meter: SpendMeter,
    *,
    prompt_tokens: int,
    max_tokens: int,
    host: str,
    run_id: str,
) -> str | None:
    """Record a metered call whose stream ended incomplete through the shared recorder.

    A client that disconnected, a cancelled walk, an upstream that failed
    mid-stream or a peek that timed out leave the real usage unknown;
    :func:`~repoach.providers.budget.record_upper_bound` writes the row
    from what ``meter`` saw and the figures the call was admitted on.

    Returns:
        The ``repoach_metering`` event, None when the row could not be
        written (logged ``budget_record_failed``; the next call is refused).
    """
    meter.close()
    try:
        row, state = record_upper_bound(
            config,
            host=host,
            model=candidate.model,
            prompt_tokens=prompt_tokens,
            max_tokens=max_tokens,
            on=datetime.now(UTC).date(),
            run_id=run_id,
            reported_input=meter.input,
            reported_output=meter.output,
            cache_read_tokens=meter.cache_read,
            cache_write_tokens=meter.cache_write,
        )
    except BudgetRefusedError as exc:
        logger.error(
            "budget_record_failed candidate={} reason={} message={}",
            f"{candidate.provider_id}/{candidate.model}",
            exc.reason,
            str(exc)[:300],
        )
        return None
    return metering_event(
        cost_usd=str(row.cost_usd), price_source=row.price_source, budget=state_json(state)
    )


def _ascii(text: str) -> str:
    """A header value: ASCII only, one line."""
    return text.encode("ascii", errors="replace").decode("ascii").replace("\n", " ")


def metering_event(**fields: Any) -> str:
    """One ``repoach_metering`` SSE event carrying ``fields`` (None values dropped)."""
    payload = {"type": METERING_EVENT, **{k: v for k, v in fields.items() if v is not None}}
    return f"event: {METERING_EVENT}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


__all__ = [
    "METERING_EVENT",
    "BudgetDispatchGuard",
    "BudgetRefusal",
    "BudgetSkip",
    "MeteredCall",
    "SpendMeter",
    "candidate_host",
    "gateway_budget_config",
    "is_metered",
    "metering_event",
    "record_incomplete",
    "record_metered",
    "resolved_host",
    "skip_for_budget",
]
