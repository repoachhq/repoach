"""Application services for the Claude-compatible API."""

from __future__ import annotations

import asyncio
import math
import time
import traceback
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from loguru import logger

from repoach.core.redaction import redact_error
from repoach.llm_proxy.config.settings import Settings
from repoach.llm_proxy.core.anthropic import (
    format_error_event,
    get_token_count,
    get_user_facing_error_message,
)
from repoach.llm_proxy.providers.base import BaseProvider
from repoach.llm_proxy.providers.exceptions import (
    UNBOOTABLE_REASON,
    APIError,
    AuthenticationError,
    BillingError,
    InvalidRequestError,
    OutputCapExceededError,
    OverloadedError,
    ProviderError,
    RateLimitError,
    SubscriptionLimitError,
    UpstreamStatusError,
)
from repoach.llm_proxy.providers.rate_limit import GlobalRateLimiter
from repoach.llm_proxy.routing import ModelRef, get_breaker, is_slow_completion, ttl_for_reason
from repoach.llm_proxy.routing import breaker as breaker_module
from repoach.llm_proxy.routing.breaker import (
    ACCOUNT_FAULT_REASONS,
    SUBSCRIPTION_EXHAUSTED,
    SUBSCRIPTION_REASONS,
    escalated_ttl,
    wall_clock,
)
from repoach.llm_proxy.routing.breaker_persist import persist_state

from ._failover import FirstByteTimeoutError, PeekResult, peek_for_content
from .model_router import ModelRouter, ResolvedModel, compute_credits_gate_skip_models
from .models.anthropic import MessagesRequest, TokenCountRequest
from .models.responses import TokenCountResponse
from .reserved_filter import strip_reserved_events

__all__ = ["ChainHeldError", "ClaudeProxyService", "compute_credits_gate_skip_models"]

OUTPUT_CAP_REASON = "output_cap_exceeded"
"""The failover reason of a reply that outgrew its output cap (SP-REVIEW-SURVIVES-TRANSPORT-FAILURES D6)."""

GATEWAY_SUBSCRIPTION_TAIL = "every hop ahead of it in the chain failed or was skipped"
"""What a chain that lost its last hop to a subscription hold adds (SP-SUBSCRIPTION-LIMIT-IS-NAMED D4)."""

INVALID_REQUEST_REASON = "invalid_request"
"""The failover reason of a request the provider rejected as malformed (SP-REVIEW-SURVIVES-TRANSPORT-FAILURES D12)."""

REQUEST_REJECTION_STATUSES: frozenset[int] = frozenset({400, 422})
"""Upstream statuses that reject the request itself, never the provider serving it.

A 400 (Anthropic ``invalid_request_error``) and a 422 (unprocessable
request) say the request's shape is wrong. A 404 is deliberately left out:
it names a model id the provider does not serve, a per-candidate dead hop
SP-CHAIN-DEAD-HOP-QUARANTINE quarantines. 401/403 (auth), 402 (billing),
429 (rate) and 5xx keep their own reasons and keep striking the breaker."""

NO_TRIP_REASONS: frozenset[str] = frozenset({OUTPUT_CAP_REASON, INVALID_REQUEST_REASON})
"""Failover reasons that never trip the breaker: the request's shape failed, not the candidate.

On 2026-11-04 the Sentinel's ``max_output_tokens`` failure on #288 tripped
``claude_code/opus``; with every other opus candidate already tripped, the
refuter's judge calls that followed found no candidate and each deferred
its finding (``All 1 provider candidate(s) are currently breaker-tripped``).

On 2026-11-27 (CI run 45986316427) every reviewer call to the direct
``anthropic`` provider carried ``temperature``, which the 5.5 models reject
with a 400 ``invalid_request_error``; each rejection struck the breaker as
``empty_completion`` until Anthropic was quarantined for the whole job and
the chains fell back to providers without credits. A rejected request
still fails over, since the next candidate may accept the same request,
but it strikes nothing: the same request would be rejected again, and
the provider is healthy."""


class ChainHeldError(HTTPException):
    """A chain exhausted before dispatch whose configured tail is held for a subscription limit.

    Carries the sentence defined by SP-SUBSCRIPTION-LIMIT-IS-NAMED D4 in
    ``hold_message`` so the dispatcher maps it without parsing the HTTP detail
    dict; on the wire it is the same 502 with
    ``{"error": "subscription_exhausted", "message": ...}``.

    Args:
        message: The hold sentence (SP-SUBSCRIPTION-LIMIT-IS-NAMED D4) placed
            in both the wire detail and ``hold_message``.
        headers: Optional response headers, e.g. ``{"Retry-After": ...}``.
    """

    def __init__(self, *, message: str, headers: dict[str, str] | None = None) -> None:
        super().__init__(
            status_code=502,
            detail={"error": SUBSCRIPTION_EXHAUSTED, "message": message},
            headers=headers,
        )
        self.hold_message = message


TokenCounter = Callable[[list[Any], str | list[Any] | None, list[Any] | None], int]

ProviderGetter = Callable[[str], BaseProvider]


def _classify_failover_reason(exc: BaseException) -> str:
    """Classify a failover-triggering exception into a spec-vocabulary reason.

    Returns one of: ``first_byte_timeout``, ``timeout``, ``rate_limited``,
    ``provider_5xx``, ``provider_4xx``, ``auth_failed``,
    ``invalid_request``, ``transport_error``, or
    ``exception:<TypeName>`` as the fallback.

    The vocabulary mirrors SP-LLM-PROXY-FAILOVER-LOG so operator
    dashboards can group fallbacks by upstream symptom regardless of
    which provider raised them. A 400 or 422 is ``invalid_request``
    whichever way it arrives (:data:``REQUEST_REJECTION_STATUSES``), so it
    never strikes the breaker; a 400 the transport mapped to
    :class:``BillingError`` (credit balance too low) arrives as a 402 and is
    ``provider_402``, which does. ``FirstByteTimeoutError`` is checked
    BEFORE the generic ``"timeout"`` substring test — per
    SP-PROXY-FIRST-BYTE-DEADLINE its class name itself contains
    "Timeout", so testing the substring first would silently collapse
    every first-byte timeout into the generic ``"timeout"`` reason.
    ``UpstreamStatusError`` is checked before the generic
    ``ProviderError`` branch so a status recovered off the SSE wire
    (SP-BREAKER-LIVE-REASONS) gets the same granular reason a live
    raised exception of the matching type would have produced.
    """
    if isinstance(exc, FirstByteTimeoutError):
        return "first_byte_timeout"
    if isinstance(exc, OutputCapExceededError):
        return OUTPUT_CAP_REASON
    if isinstance(exc, SubscriptionLimitError):
        return SUBSCRIPTION_EXHAUSTED
    if isinstance(exc, UpstreamStatusError):
        status = exc.status_code
        if status in REQUEST_REJECTION_STATUSES:
            return INVALID_REQUEST_REASON
        if status in (401, 403):
            return "auth_failed"
        if status == 429:
            return "rate_limited"
        if 500 <= status < 600:
            return "provider_5xx"
        if 400 <= status < 500:
            return f"provider_{status}"
        return "api_error"
    exc_name = type(exc).__name__
    name_lower = exc_name.lower()
    if "timeout" in name_lower:
        return "timeout"
    if isinstance(exc, RateLimitError):
        return "rate_limited"
    if isinstance(exc, OverloadedError):
        return "provider_5xx"
    if isinstance(exc, AuthenticationError):
        return "auth_failed"
    if isinstance(exc, BillingError):
        return "provider_402"
    if isinstance(exc, InvalidRequestError):
        return INVALID_REQUEST_REASON
    if isinstance(exc, APIError):
        status = getattr(exc, "status_code", None)
        if status in REQUEST_REJECTION_STATUSES:
            return INVALID_REQUEST_REASON
        if isinstance(status, int):
            if 500 <= status < 600:
                return "provider_5xx"
            if 400 <= status < 500:
                return f"provider_{status}"
        return "api_error"
    if isinstance(exc, ProviderError):
        return "provider_error"
    if any(
        keyword in name_lower
        for keyword in ("transport", "connection", "disconnect", "protocol", "network")
    ):
        return "transport_error"
    return f"exception:{exc_name}"


def _rate_limit_blocked_until_iso(limiter: GlobalRateLimiter) -> str:
    """Project a limiter's reactive block onto a wall-clock ISO timestamp.

    ``GlobalRateLimiter`` is deliberately clock-free (monotonic-only,
    mirroring ``BreakerState``) ; this does the same monotonic-to-wall
    projection ``breaker_persist.persist_state`` already does for the
    breaker, so a skipped candidate's log line and user-facing message
    can name a real time instead of a raw monotonic offset.
    """
    now_monotonic = time.monotonic()
    now_wall = datetime.now(UTC)
    remaining_s = limiter.seconds_until_unblocked(now_monotonic)
    return (now_wall + timedelta(seconds=remaining_s)).isoformat()


def _classify_empty_peek(peek: PeekResult) -> str:
    """Classify a content-less :class:`PeekResult` into a failover reason.

    The HTTP transports catch every upstream exception inside the
    streaming generator and degrade it to an in-band SSE error rather
    than raising, so it never reaches :func:`_classify_failover_reason`
    as a live exception (SP-BREAKER-LIVE-REASONS context). When the
    transport recovered the real upstream status onto the wire,
    :attr:`PeekResult.upstream_status_code` carries it here; rebuilding
    an :class:`UpstreamStatusError` from that recovered integer and
    feeding it through the existing classifier recovers the same
    ``provider_402`` / ``auth_failed`` / ``rate_limited`` vocabulary a
    live raised exception would have produced, so
    SP-CHAIN-DEAD-HOP-QUARANTINE's TTL escalation fires on real live
    faults instead of always landing on the generic transient TTL.

    Falls back to ``empty_completion`` — unchanged from before this
    field existed — for a genuinely content-less, non-errored stream,
    or when no status could be recovered.
    """
    if peek.upstream_status_code is not None:
        return _classify_failover_reason(UpstreamStatusError(peek.upstream_status_code))
    return "empty_completion"


def _open_filtered_stream(
    provider: BaseProvider,
    request: MessagesRequest,
    *,
    input_tokens: int,
    request_id: str,
    dispatch_id: str,
    candidate: str,
) -> AsyncIterator[str]:
    """Open ``provider``'s stream for ``request`` behind the reserved-event filter.

    The only place in this module that calls ``provider.stream_response``,
    so no dispatch path can relay upstream bytes without the
    trust-boundary filter (SP-STRIP-RESERVED-EVENTS v0.5).

    Args:
        provider: The provider serving this hop.
        request: The request sent to the provider.
        input_tokens: Counted input tokens of ``request``.
        request_id: Upstream request identifier.
        dispatch_id: Dispatch identifier recorded on the filter's log lines.
        candidate: Provider model ref of the hop, recorded on the filter's
            log lines.

    Returns:
        The upstream stream with reserved gateway events stripped.
    """
    stream = provider.stream_response(request, input_tokens=input_tokens, request_id=request_id)
    return strip_reserved_events(stream, dispatch_id=dispatch_id, candidate=candidate)


class MeteredCall(Protocol):
    """A candidate a :class:`DispatchGuard` admitted; it reads the stream and records the call."""

    def feed(self, chunk: str | bytes) -> None:
        """Read one chunk of the candidate's stream."""

    def finish(self) -> str | None:
        """Record the call (once) and return one SSE event to send after its stream, if any."""

    def fail(self, status: int | None, *, output_cap_exceeded: bool = False) -> str | None:
        """Settle a call that failed (once) by the guard's billing rule; return its SSE event, if any.

        Args:
            status: The upstream HTTP status behind the failure, raised or
                reported in-band; None when no answer came.
            output_cap_exceeded: The reply outgrew its cap.
        """


class GuardRefusal(Protocol):
    """A candidate a :class:`DispatchGuard` refused before dispatch."""

    reason: str
    refuse: bool

    def stop_message(self) -> str:
        """The terminal error of a chain that ends at this refusal."""

    def fallback_event(self, served_by: str, provider_id: str, *, dispatch_id: str) -> str:
        """The SSE event naming the hop that served after this refusal."""


def _fail_metered(call: MeteredCall | None, exc: Exception) -> str | None:
    """Settle a metered call whose dispatch raised ``exc``; the guard decides whether it is billed.

    The dispatch layer only reads what the error says (its upstream
    status, whether the reply outgrew its cap); the billing rule is the
    guard's (:meth:`MeteredCall.fail`).
    """
    if call is None:
        return None
    return call.fail(
        getattr(exc, "status_code", None),
        output_cap_exceeded=isinstance(exc, OutputCapExceededError),
    )


def _settle_peek(call: MeteredCall | None, peek: PeekResult) -> str | None:
    """Settle a metered call from what its peek buffered.

    A peek that recovered an upstream status (the transports report it
    in-band, never raised) settles the call as failed with that status;
    any other peek settles it as finished.
    """
    if call is None:
        return None
    for buffered_chunk in peek.buffered:
        call.feed(buffered_chunk)
    if peek.upstream_status_code is not None:
        return call.fail(peek.upstream_status_code)
    return call.finish()


class _MeteredSlot:
    """The metered call in flight in one chain walk, settled on every exit of the walk."""

    def __init__(self) -> None:
        self.call: MeteredCall | None = None

    def take(self) -> MeteredCall | None:
        """Return the call in flight, if any, and empty the slot (the caller settles it)."""
        call, self.call = self.call, None
        return call

    def settle(self) -> str | None:
        """Record the call in flight, if any, and return its metering event."""
        call = self.take()
        return call.finish() if call is not None else None


class _WalkAccumulator:
    """Per-walk state of one chain walk: the metering events of every settled call
    and the first guard refusal.

    Replaces the hand-threaded ``metering_events: list[str]``,
    ``retry_events: list[str]``, ``first_refusal: GuardRefusal | None``,
    and the ``_keep_event`` free function with a single object that owns
    the collection, the first-refusal semantics, and the iteration protocol.
    """

    def __init__(self) -> None:
        self._events: list[str] = []
        self.first_refusal: GuardRefusal | None = None

    def keep(self, event: str | None) -> None:
        """Keep a settled call's metering event; ``None`` is ignored."""
        if event is not None:
            self._events.append(event)

    def note_refusal(self, refusal: GuardRefusal) -> None:
        """Remember the first refusal only; later refusals are already named in the hop breakdown."""
        if self.first_refusal is None:
            self.first_refusal = refusal

    def __iter__(self) -> Iterator[str]:
        """Iterate the kept metering events in settlement order."""
        return iter(self._events)


class DispatchGuard(Protocol):
    """Judges each chain candidate before dispatch (SP-ANTHROPIC-BUDGET-GUARD D2, D3).

    Injected by the composition root, so this dispatch layer imports
    nothing of what it guards: a refused candidate is skipped with a named
    reason, the chain then ends (``refuse``) or the hop that serves is
    named (``fallback_event``); an admitted one is fed its stream and
    recorded.
    """

    def judge(
        self,
        candidate: ModelRef,
        provider: BaseProvider,
        request: MessagesRequest,
        *,
        dispatch_id: str,
    ) -> tuple[MeteredCall | None, GuardRefusal | None]:
        """Return ``(None, None)`` to dispatch unguarded, an admitted call, or a refusal."""
        ...

    def preview_headers(
        self, candidates: list[tuple[ModelRef, BaseProvider]], request: MessagesRequest
    ) -> dict[str, str]:
        """Judge the chain without holding anything and say it in response headers."""
        ...


class ClaudeProxyService:
    """Coordinate request optimization, model routing, token count, and providers."""

    def __init__(
        self,
        settings: Settings,
        provider_getter: ProviderGetter,
        model_router: ModelRouter | None = None,
        token_counter: TokenCounter = get_token_count,
        dispatch_guard: DispatchGuard | None = None,
    ):
        self._settings = settings
        self._provider_getter = provider_getter
        self._model_router = model_router or ModelRouter(settings)
        self._token_counter = token_counter
        self._dispatch_guard = dispatch_guard

    def _guard_headers(
        self, chain: list[ResolvedModel], request: MessagesRequest
    ) -> dict[str, str]:
        """The guard's verdict on the chain, as response headers, before the stream starts.

        A ``/v1/messages`` client reads the headers, not the
        ``repoach_metering`` event: a metered hop the budget refuses is
        named there (``x-repoach-budget-refusal``, ``x-repoach-budget-note``,
        ``x-repoach-budget-next-hop``), else the budget line
        (``x-repoach-budget``).  A provider that cannot be built is left out
        of the preview, the rest of the chain is still judged, and the chain
        walk skips it by name (SP-ANTHROPIC-BUDGET-GUARD D12).
        """
        if self._dispatch_guard is None:
            return {}
        candidates: list[tuple[ModelRef, BaseProvider]] = []
        for candidate in chain:
            ref = ModelRef.parse(candidate.provider_model_ref)
            try:
                provider = self._provider_getter(candidate.provider_id)
            except ProviderError as exc:
                logger.warning(
                    "proxy_guard_headers_skipped",
                    candidate=candidate.provider_model_ref,
                    error_type=type(exc).__name__,
                )
                continue
            candidates.append((ref, provider))
        return self._dispatch_guard.preview_headers(candidates, request)

    def open_router_refs_for(self, claude_model_name: str) -> frozenset[str]:
        """Return the ``open_router`` refs configured for ``claude_model_name``.

        Thin passthrough to :meth:`ModelRouter.open_router_refs_for` that
        keeps ``_model_router`` private while giving route handlers
        (SP-BREAKER-PROVIDER-SCOPE) a seam to compute the proactive
        credits-gate exclusion set ahead of dispatch.

        Args:
            claude_model_name: The client-supplied alias to resolve.

        Returns:
            The ``provider/model`` ref strings of every ``open_router``
            entry in the configured chain for ``claude_model_name``.
        """
        return self._model_router.open_router_refs_for(claude_model_name)

    def create_message(
        self,
        request_data: MessagesRequest,
        *,
        skip_models: frozenset[str] = frozenset(),
    ) -> StreamingResponse:
        """Create a chain-walked streaming response.

        Every streaming response is routed
        through :meth:`_stream_with_failover` so the chain-failover
        layer catches transport flaps uniformly for tools-using
        callers (the agent loop) and tools-less ones (reviewers).
        Both walk the SAME chain from
        :meth:`ModelRouter.resolve_chain`; ``claude_code`` stays in it
        as the last-resort backstop and serves tool requests via
        emulation — no per-request filtering.

        Args:
            request_data: Anthropic-shaped ``MessagesRequest`` carrying
                the model alias, messages, optional tools, and
                streaming flag.
            skip_models: SP-PROXY-SEMANTIC-FAILOVER — provider-prefixed
                model refs (the exact ``provider/model`` strings from
                ``chains.env``) the caller has already semantically
                rejected on this retry chain.  Forwarded to
                :meth:`ModelRouter.resolve_chain` so those candidates
                are filtered out of the walk ; defaults to an empty
                frozenset which preserves the full configured chain.

        Returns:
            A :class:`fastapi.responses.StreamingResponse` carrying the
            chain-walked Anthropic SSE stream.

        Raises:
            HTTPException: ``400`` for invalid requests (e.g. empty
                ``messages``); ``502`` when every chain candidate is
                already breaker-tripped before the first dispatch
                attempt (SP-STREAM-EXHAUST-ERROR G2 pre-flight,
                headers not yet committed); or the status code carried
                by the underlying provider exception when one is
                raised. A chain that becomes exhausted only AFTER
                streaming has started instead surfaces as a terminal
                SSE ``error`` event inside the 200 response body — see
                :meth:`_stream_with_failover`.
            ProviderError: Surfaced unchanged so the caller can
                distinguish provider-level failures from generic
                server errors.
        """
        try:
            if not request_data.messages:
                raise InvalidRequestError("messages cannot be empty")

            routed = self._model_router.resolve_messages_request(request_data)
            input_tokens = self._token_counter(
                routed.request.messages, routed.request.system, routed.request.tools
            )
            chain = self._model_router.resolve_chain(
                request_data.model,
                skip_models=skip_models,
            )
            logger.info(
                "CHAIN_RESOLVED: alias={} skip_models={} chain_len={} chain=[{}]",
                request_data.model,
                sorted(skip_models) if skip_models else "[]",
                len(chain),
                ", ".join(c.provider_model_ref for c in chain),
            )
            if self._chain_preflight_exhausted(chain):
                subscription = self._subscription_hold_sentence(
                    self._model_router.configured_tail(request_data.model)
                )
                logger.error(
                    "proxy_chain_exhausted",
                    dispatch_id=f"disp_{uuid.uuid4().hex[:12]}",
                    chain_length=len(chain),
                    attempts=0,
                    attempted=[c.provider_model_ref for c in chain],
                    failures=[],
                    last_error_type=None,
                    last_error_message=None,
                    budget_exhausted=False,
                    preflight=True,
                )
                if subscription is not None:
                    raise ChainHeldError(
                        message=subscription,
                        headers=self._retry_after_header(chain),
                    )
                raise HTTPException(
                    status_code=502,
                    detail=(
                        "All "
                        f"{len(chain)} provider candidate(s) are currently breaker-tripped; "
                        "the chain is exhausted before dispatch. See proxy logs "
                        "(proxy_chain_exhausted) for the per-attempt outcome."
                    ),
                    headers=self._retry_after_header(chain),
                )
            return StreamingResponse(
                self._stream_with_failover(request_data, chain, input_tokens=input_tokens),
                media_type="text/event-stream",
                headers={
                    "X-Accel-Buffering": "no",
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                    **self._guard_headers(chain, request_data),
                },
            )

        except ProviderError:
            raise
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error: {e!s}\n{traceback.format_exc()}")
            raise HTTPException(
                status_code=getattr(e, "status_code", 500),
                detail=get_user_facing_error_message(e),
            ) from e

    def _retry_after_header(self, chain: list[ResolvedModel]) -> dict[str, str] | None:
        """Name, as ``Retry-After``, the seconds until the first candidate of ``chain`` re-opens.

        SP-REVIEW-SURVIVES-TRANSPORT-FAILURES D7: a caller retrying inside a
        transport window waits out a short trip (``breaker_ttl_s``, 120 s)
        and gives up at once on a long one (a 410 is tripped for 7 days)
        instead of retrying a candidate that cannot re-open in time. None
        for an empty chain.
        """
        refs = {ModelRef.parse(candidate.provider_model_ref) for candidate in chain}
        remaining = [
            entry.ttl_remaining_s
            for entry in get_breaker().snapshot(time.monotonic())
            if entry.ref in refs
        ]
        if not remaining:
            return None
        return {"Retry-After": str(max(1, math.ceil(min(remaining))))}

    def _chain_preflight_exhausted(self, chain: list[ResolvedModel]) -> bool:
        """Return whether ``chain`` is already known-exhausted before dispatch.

        SP-STREAM-EXHAUST-ERROR G2: a chain is pre-flight exhausted
        when it is empty or every one of its candidates is currently
        breaker-tripped (:meth:`BreakerState.is_down`) — the same
        breaker read :meth:`_stream_with_failover`'s own walk performs
        per-candidate, just evaluated synchronously up front. When
        this is true the walk is guaranteed to skip every candidate
        without ever dispatching a request, so ``create_message`` can
        return a real HTTP 502 here — before the ``StreamingResponse``
        is even constructed and its 200 headers committed — instead of
        surfacing the eventual exhaustion as an in-band terminal SSE
        error (G1's fallback for the case headers are already on the
        wire).

        Args:
            chain: The chain :meth:`ModelRouter.resolve_chain` just
                resolved for this request.

        Returns:
            ``True`` when no candidate in ``chain`` could possibly be
            dispatched right now.
        """
        if not chain:
            return True
        now = time.monotonic()
        return all(
            get_breaker().is_down(ModelRef.parse(candidate.provider_model_ref), now)
            for candidate in chain
        )

    def _subscription_hold_sentence(self, ref: ModelRef) -> str | None:
        """Return the D4 sentence when ``ref`` is held for a subscription limit, else None.

        SP-SUBSCRIPTION-LIMIT-IS-NAMED: the sentence names the provider
        and the wall-clock time its hold lifts, so a chain that loses its
        last hop to the hold says so instead of ``breaker-tripped``:
        ``subscription exhausted on claude_code until 15:00 CET (held since
        the CLI's answer); <tail>``.
        """
        now = time.monotonic()
        if get_breaker().reason_of(ref, now) not in SUBSCRIPTION_REASONS:
            return None
        remaining = next(
            (e.ttl_remaining_s for e in get_breaker().snapshot(now) if e.ref == ref), 0.0
        )
        until = breaker_module.wall_now() + timedelta(seconds=remaining)
        return (
            f"subscription exhausted on {ref.provider_id} until {wall_clock(until)} "
            f"(held since the CLI's answer); {GATEWAY_SUBSCRIPTION_TAIL}"
        )

    def _exhaustion_cause(
        self, chain: list[ResolvedModel], original_request: MessagesRequest
    ) -> str | None:
        """Return the subscription-hold sentence an exhausted walk ends with, else None.

        When the walked chain does not end on the configured tail (e.g. the
        tail was filtered out as held), a subscription hold on the tail
        explains the exhaustion; the sentence names it
        (SP-SUBSCRIPTION-LIMIT-IS-NAMED D4). An empty chain, or one ending
        on the tail, returns None.
        """
        if not chain:
            return None
        tail = self._model_router.configured_tail(original_request.model)
        if ModelRef.parse(chain[-1].provider_model_ref) == tail:
            return None
        return self._subscription_hold_sentence(tail)

    def _hold_provider(self, ref: ModelRef, reason: str, hold_s: float) -> None:
        """Hold every configured ref of ``ref``'s provider for ``hold_s`` (SP-SUBSCRIPTION-LIMIT-IS-NAMED).

        The refs of every tier's chain are held at once with
        :meth:`BreakerState.hold`, which counts no strike, so the hold
        never escalates to the quarantine TTL however often the answer
        comes back.
        """
        breaker = get_breaker()
        refs = self._model_router.configured_refs_of(ref.provider_id) | {ref}
        now = time.monotonic()
        for held in refs:
            breaker.hold(held, now=now, ttl_s=hold_s, reason=reason)
            self._persist_breaker_state(held)
        logger.warning(
            "breaker_subscription_hold",
            provider=ref.provider_id,
            ref_count=len(refs),
            ttl_s=hold_s,
        )

    def _trip_breaker(
        self,
        candidate: ResolvedModel,
        reason: str,
        *,
        chain: list[ResolvedModel] | None = None,
        exc: BaseException | None = None,
    ) -> None:
        """Mark a failed candidate down so the next request skips it.

        Gated by ``breaker_enabled``.  Composes the quarantine escalation
        policy (SP-CHAIN-DEAD-HOP-QUARANTINE):

        1. Compute a reason-aware base TTL via
           :func:`repoach.llm_proxy.routing.breaker.ttl_for_reason`
           (terminal beats quarantine beats default).
        2. Trip via :meth:`BreakerState.trip_escalating`, which reads
           the ref's consecutive-failure count and applies
           :func:`repoach.llm_proxy.routing.breaker.escalated_ttl` in
           one atomic call — this method never reads
           ``breaker._consecutive_failures`` itself (SP-BREAKER-LIVE-REASONS
           G4 / audit 2026-07-13 M21).
        3. When ``reason`` is an account-class fault and ``chain`` is
           supplied, the primary ref is tripped (with the
           ``_propagated`` reason suffix) via that same call, and the
           identical effective TTL is then applied to every OTHER
           sibling ref of the same provider via
           :meth:`BreakerState.trip_provider`, with a single
           ``breaker_provider_propagated`` log event
           (SP-BREAKER-PROVIDER-SCOPE G1).
        4. Otherwise, trip once at the effective TTL (no
           double-increment) and emit a structured
           ``breaker_quarantined`` log event exactly when the applied
           TTL is the quarantine one.

        A subscription-class reason (:data:`SUBSCRIPTION_REASONS`) comes
        first: every configured ref of the provider is held by
        :meth:`_hold_provider` for the ``ttl_s`` of the
        ``SubscriptionLimitError`` passed as ``exc``, with no strike
        counted (SP-SUBSCRIPTION-LIMIT-IS-NAMED).

        Closes the health loop — see :mod:`repoach.llm_proxy.routing.breaker`.

        Raises:
            ValueError: The breaker is enabled, ``reason`` is a
                subscription reason and ``exc`` is not a
                ``SubscriptionLimitError``. The reason and ``exc`` are
                logged first: this is a programming error
                (SP-SUBSCRIPTION-HOLD-FOLLOWUPS).
        """
        if not self._settings.breaker_enabled:
            return
        ref = ModelRef.parse(candidate.provider_model_ref)
        breaker = get_breaker()
        if reason in SUBSCRIPTION_REASONS:
            if not isinstance(exc, SubscriptionLimitError):
                logger.warning(
                    "breaker_subscription_reason_without_error",
                    reason=reason,
                    exc_type=type(exc).__name__ if exc is not None else "None",
                    exc_message=str(exc)[:200] if exc is not None else "",
                )
                raise ValueError(
                    f"subscription reason {reason!r} arrived without a SubscriptionLimitError"
                )
            self._hold_provider(ref, reason, exc.ttl_s)
            return
        reason_ttl = ttl_for_reason(
            reason,
            default_ttl_s=self._settings.breaker_ttl_s,
            terminal_ttl_s=self._settings.breaker_ttl_terminal_s,
            quarantine_ttl_s=self._settings.breaker_ttl_quarantine_s,
        )
        if reason in ACCOUNT_FAULT_REASONS and chain is not None:
            propagated_reason = f"{reason}_propagated"
            sibling_refs = {
                ModelRef.parse(c.provider_model_ref)
                for c in chain
                if c.provider_id == ref.provider_id
            }
            now = time.monotonic()
            count = breaker.trip_escalating(
                ref,
                now=now,
                base_ttl_s=reason_ttl,
                quarantine_ttl_s=self._settings.breaker_ttl_quarantine_s,
                threshold=self._settings.breaker_quarantine_threshold,
                reason=propagated_reason,
            )
            effective_ttl = escalated_ttl(
                count,
                base_ttl_s=reason_ttl,
                quarantine_ttl_s=self._settings.breaker_ttl_quarantine_s,
                threshold=self._settings.breaker_quarantine_threshold,
            )
            breaker.trip_provider(
                ref.provider_id,
                sibling_refs - {ref},
                now=now,
                ttl_s=effective_ttl,
                reason=propagated_reason,
            )
            logger.warning(
                "breaker_provider_propagated",
                provider=ref.provider_id,
                ref_count=len(sibling_refs),
                ttl_s=effective_ttl,
            )
            for sibling_ref in sibling_refs:
                self._persist_breaker_state(sibling_ref)
            return
        count = breaker.trip_escalating(
            ref,
            now=time.monotonic(),
            base_ttl_s=reason_ttl,
            quarantine_ttl_s=self._settings.breaker_ttl_quarantine_s,
            threshold=self._settings.breaker_quarantine_threshold,
            reason=reason,
        )
        self._persist_breaker_state(ref)
        effective_ttl = escalated_ttl(
            count,
            base_ttl_s=reason_ttl,
            quarantine_ttl_s=self._settings.breaker_ttl_quarantine_s,
            threshold=self._settings.breaker_quarantine_threshold,
        )
        if effective_ttl == self._settings.breaker_ttl_quarantine_s:
            logger.warning(
                "breaker_quarantined",
                ref=str(ref),
                reason=reason,
                count=count,
                ttl_s=effective_ttl,
            )

    def _boot_or_skip(
        self,
        candidate: ResolvedModel,
        *,
        dispatch_id: str,
        attempt_index: int,
        chain_length: int,
        prior_failures: list[tuple[str, str]],
        hop_breakdown: list[dict[str, Any]],
        unbootable_causes: list[str],
    ) -> BaseProvider | None:
        """Return the candidate's provider, or skip a candidate that fails to boot (D12).

        A getter that raises :class:`ProviderError` records the failure and
        the hop, logs ``proxy_chain_skip_unbootable`` and trips the
        candidate's breaker ref under :data:`UNBOOTABLE_REASON`. The
        factory message may quote a configuration value, so it passes
        through :func:`~repoach.core.redaction.redact_error` before any log
        and never reaches the client: the hop and the client-facing cause
        carry the ref and the reason code only.

        Args:
            candidate: The chain candidate to build.
            dispatch_id: The walk's dispatch id.
            attempt_index: The candidate's position in the chain.
            chain_length: The number of candidates in the chain.
            prior_failures: The walk's logged failures, appended to.
            hop_breakdown: The walk's per-hop outcomes, appended to.
            unbootable_causes: The client-facing causes, appended
                ``<ref> skipped: provider_unbootable``.

        Returns:
            The provider, or ``None`` when the candidate was skipped.
        """
        try:
            return self._provider_getter(candidate.provider_id)
        except ProviderError as exc:
            ref = candidate.provider_model_ref
            detail = redact_error(exc.message)[:200]
            logger.warning(
                "proxy_chain_skip_unbootable",
                dispatch_id=dispatch_id,
                candidate=ref,
                attempt=attempt_index + 1,
                chain_length=chain_length,
                chain_remaining=chain_length - attempt_index - 1,
                reason=UNBOOTABLE_REASON,
                error_type=type(exc).__name__,
                error=detail,
            )
            prior_failures.append((ref, f"{UNBOOTABLE_REASON}: {detail}"))
            hop_breakdown.append(
                {"provider_model_ref": ref, "reason": UNBOOTABLE_REASON, "elapsed_s": 0.0}
            )
            unbootable_causes.append(f"{ref} skipped: {UNBOOTABLE_REASON}")
            self._trip_breaker(candidate, UNBOOTABLE_REASON)
            return None

    def _persist_breaker_state(self, ref: ModelRef) -> None:
        """Write-through *ref*'s current breaker state (SP-PROXY-STATE-PERSIST).

        Gated by ``breaker_state_persist_enabled`` — mirrors how
        ``breaker_enabled`` already gates :meth:`_trip_breaker`, so
        disabling persistence stops every write-through call site at
        once; :func:`persist_state` itself carries no internal enable
        check.
        """
        if not self._settings.breaker_state_persist_enabled:
            return
        persist_state(
            get_breaker(),
            ref,
            db_path=Path(self._settings.breaker_probe_seed_db),
            monotonic_now=time.monotonic(),
            wall_clock_now=datetime.now(UTC),
        )

    def _record_completion_outcome(
        self,
        ref: ModelRef,
        latency_s: float,
        output_tokens: int | None,
        *,
        dispatch_id: str,
        request_id: str,
        candidate: ResolvedModel,
        attempt_index: int,
        prior_failures: list[tuple[str, str]],
        budget_retry: bool,
    ) -> None:
        """Apply the slow-strike completion-outcome policy to one content-bearing attempt.

        Shared by both the primary success path and the budget-retry
        success path of :meth:`_stream_with_failover` (SP-BREAKER-SLOW-STRIKE):
        :func:`is_slow_completion` classifies *latency_s*/*output_tokens*,
        :meth:`BreakerState.record_success` folds that outcome into
        *ref*'s k-of-n slow-success window, and a window that reaches
        ``breaker_slow_k`` either logs ``breaker_slow_strike_shadow``
        (shadow mode) or trips *ref* via :meth:`BreakerState.trip_slow`;
        otherwise the attempt logs ``breaker_slow_strike``. A not-slow
        attempt recovers the breaker and persists that state.

        The two call sites differ only in whether/how
        ``proxy_chain_failover_recovered`` fires, captured here by
        *budget_retry* (SP-SLOW-STRIKE-OUTCOME-DEDUP): the primary path
        (``budget_retry=False``) logs it unconditionally whenever
        ``attempt_index > 0``, regardless of the slow/not-slow outcome
        above; the budget-retry path (``budget_retry=True``) logs it
        only from the not-slow branch, with an extra ``budget_retry=True``
        field — both asymmetries are preserved exactly as they existed
        before this method was extracted.
        """
        slow = is_slow_completion(
            latency_s,
            output_tokens,
            gate_s=self._settings.breaker_slow_latency_gate_s,
            tps_floor=self._settings.breaker_slow_tps_floor,
        )
        if slow:
            should_trip = get_breaker().record_success(
                ref,
                True,
                k=self._settings.breaker_slow_k,
                n=self._settings.breaker_slow_n,
            )
            if should_trip:
                if self._settings.breaker_slow_shadow:
                    logger.warning(
                        "breaker_slow_strike_shadow",
                        ref=str(ref),
                        latency_s=latency_s,
                        output_tokens=output_tokens,
                        would_trip=True,
                    )
                else:
                    get_breaker().trip_slow(
                        ref,
                        now=time.monotonic(),
                        ttl_s=self._settings.breaker_slow_ttl_s,
                    )
                    self._persist_breaker_state(ref)
            else:
                logger.warning(
                    "breaker_slow_strike",
                    ref=str(ref),
                    latency_s=latency_s,
                    output_tokens=output_tokens,
                    strikes=sum(1 for v in get_breaker()._slow_history.get(ref, []) if v),
                )
            if not budget_retry and attempt_index > 0:
                logger.info(
                    "proxy_chain_failover_recovered",
                    dispatch_id=dispatch_id,
                    request_id=request_id,
                    served_by=candidate.provider_model_ref,
                    attempt=attempt_index + 1,
                    earlier_failures=attempt_index,
                    prior_failures=prior_failures,
                    latency_s=latency_s,
                )
        else:
            get_breaker().recover(ref)
            self._persist_breaker_state(ref)
            if budget_retry:
                logger.info(
                    "proxy_chain_failover_recovered",
                    dispatch_id=dispatch_id,
                    request_id=request_id,
                    served_by=candidate.provider_model_ref,
                    attempt=attempt_index + 1,
                    earlier_failures=attempt_index,
                    prior_failures=prior_failures,
                    latency_s=latency_s,
                    budget_retry=True,
                )
            elif attempt_index > 0:
                logger.info(
                    "proxy_chain_failover_recovered",
                    dispatch_id=dispatch_id,
                    request_id=request_id,
                    served_by=candidate.provider_model_ref,
                    attempt=attempt_index + 1,
                    earlier_failures=attempt_index,
                    prior_failures=prior_failures,
                    latency_s=latency_s,
                )

    async def _stream_with_failover(
        self,
        original_request: MessagesRequest,
        chain: list[ResolvedModel],
        *,
        input_tokens: int,
    ) -> AsyncIterator[str]:
        """Walk ``chain`` (:meth:`_walk_chain`), settling a metered call on every exit.

        A client that disconnects, a cancelled task, an upstream that fails
        mid-stream or a peek that times out leaves the walk without the
        call's normal finish; the ``finally`` here records it all the same
        (SP-ANTHROPIC-BUDGET-GUARD D2): a call whose stream ended
        incomplete is recorded at its upper-bound estimate.
        """
        slot = _MeteredSlot()
        walk = self._walk_chain(original_request, chain, input_tokens=input_tokens, slot=slot)
        try:
            async for chunk in walk:
                yield chunk
        finally:
            try:
                await walk.aclose()
            finally:
                slot.settle()

    async def _walk_chain(
        self,
        original_request: MessagesRequest,
        chain: list[ResolvedModel],
        *,
        input_tokens: int,
        slot: _MeteredSlot,
    ) -> AsyncIterator[str]:
        """Iterate ``chain`` until a candidate provider yields real content.

        For each candidate the dispatcher peeks at the head of the SSE
        stream; on transient failure (transport error or empty
        completion before any content) it emits a structured
        ``proxy_chain_failover_fired`` event and tries the next
        entry. When the whole chain is exhausted without a usable
        response, a single ``proxy_chain_exhausted`` event is emitted
        — see SP-LLM-PROXY-FAILOVER-LOG for the rationale — and (unless
        the exhaustion is purely budget-driven, see below) a terminal
        Anthropic-shaped SSE ``error`` event carrying an explicit
        ``chain_exhausted`` type is yielded so the client can detect
        the failure deterministically (SP-STREAM-EXHAUST-ERROR).
        Raising here instead would be silently truncated: this
        method is the body iterator of a ``StreamingResponse`` whose
        200 headers Starlette has already committed to the wire
        before the first ``__anext__`` call, so any exception raised
        from inside it can never become the documented HTTP error the
        caller expects — it only aborts the body after a 200 already
        went out. :meth:`ClaudeProxyService.create_message` pre-flights
        the one sub-case that IS knowable before headers are
        committed — every candidate already breaker-tripped — and
        returns a real 502 there instead.

        Both the primary success path and the budget-retry success path
        (SP-BREAKER-SLOW-STRIKE) apply the same recover-or-strike policy
        to every content-bearing completion, implemented once by
        :meth:`_record_completion_outcome` (SP-SLOW-STRIKE-OUTCOME-DEDUP):
        :func:`is_slow_completion` classifies the attempt from its
        full-completion latency and final output tokens,
        :meth:`BreakerState.record_success` folds that outcome into the
        ref's k-of-n slow-success window, and a window that reaches
        ``breaker_slow_k`` either logs ``breaker_slow_strike_shadow``
        (shadow mode) or trips the ref via :meth:`BreakerState.trip_slow`
        for ``breaker_slow_ttl_s`` — a dedicated cool-down that never
        escalates through ``_consecutive_failures``. This is a
        deliberate divergence from the offline-probe doctrine
        (`slowness is not a fault`, ``providers/attribution.py``): live
        dispatch protects the caller waiting on the wire, so a
        slow-but-served completion is a strike, not recovery evidence.

        SP-FAILOVER-SKIPS-BLOCKED-PROVIDER: before dispatching, each
        candidate's provider-scoped :class:`GlobalRateLimiter`
        (``providers/rate_limit.py``) is checked via
        :meth:`GlobalRateLimiter.is_blocked`. The limiter scope is
        shared by every model of the same provider, so a 429 against
        one model (which also trips that model's own breaker ref)
        would otherwise leave sibling models dispatchable — they sleep
        inside the provider's HTTP layer until the block lifts, miss
        ``first_byte_deadline_s``, and get mis-recorded as
        ``first_byte_timeout`` after burning most of the dispatch
        budget. A blocked candidate is skipped with zero dispatch cost
        and a ``rate_limited until <ISO time>`` reason recorded in the
        ``proxy_chain_skip_rate_limited`` log event, ``hop_breakdown``,
        and (if the chain is exhausted) the terminal SSE message. This
        does NOT trip the candidate's own breaker ref — it never
        actually failed, only its provider's shared limiter is cooling
        down.

        SP-CHAIN-REQUEST-BUDGET wraps the whole walk in a single
        wall-clock deadline (``settings.dispatch_total_budget_s``,
        computed once here) so a fully-exhausted chain cannot cost the
        caller the sum of every hop's own timeout. Each candidate's
        ``peek_for_content`` await is clamped to the remaining budget
        via an outer ``asyncio.wait_for`` ; a candidate that would start
        after the budget is already gone is skipped without ever being
        dispatched. ``claude_code`` is exempt from starvation — it
        always gets at least ``claude_code_subprocess_timeout`` seconds
        regardless of how much the earlier hops consumed, since a
        genuine cold start/long generation can exceed 2 minutes before
        the first token. When the chain is exhausted purely because the
        budget ran out, the caller gets a loud ``504`` carrying a
        per-hop breakdown instead of the ordinary ``502``/re-raised
        exhaustion path.

        SP-ANTHROPIC-BUDGET-GUARD: the dispatch guard judges a candidate
        after every other pre-dispatch skip (tripped breaker, blocked rate
        limiter, spent dispatch deadline), so the estimate it holds is
        always for a call that is sent.  Every billed attempt of the walk,
        one that failed over included, is settled into a
        ``repoach_metering`` event, and all of them are yielded before the
        walk ends (after the served stream, or before the terminal error),
        so the client's turn cost sums every one.

        SP-ANTHROPIC-BUDGET-GUARD D12: a candidate whose provider fails to
        boot (the getter raises :class:`ProviderError`) is skipped by
        :meth:`_boot_or_skip` with :data:`UNBOOTABLE_REASON`, its
        scrubbed message logged as ``proxy_chain_skip_unbootable``, and its
        breaker ref is tripped under that reason; the walk goes on to the
        next ref.  A chain that is exhausted names every skipped ref and the
        reason code in its terminal error, never the message.

        SP-STRIP-RESERVED-EVENTS: every upstream stream is filtered at this
        boundary --- reserved gateway event types (repoach_metering,
        budget error types) are dropped and logged, never relayed.
        """
        dispatch_id = f"disp_{uuid.uuid4().hex[:12]}"
        deadline = time.monotonic() + self._settings.dispatch_total_budget_s
        last_error: Exception | None = None
        prior_failures: list[tuple[str, str]] = []
        hop_breakdown: list[dict[str, Any]] = []
        budget_exhausted = False
        acc = _WalkAccumulator()
        subscription_cause: str | None = None
        unbootable_causes: list[str] = []
        for attempt_index, candidate in enumerate(chain):
            acc.keep(slot.settle())
            subscription_cause = None
            candidate_ref = ModelRef.parse(candidate.provider_model_ref)
            if get_breaker().is_down(candidate_ref, time.monotonic()):
                subscription_cause = self._subscription_hold_sentence(candidate_ref)
                logger.info(
                    "proxy_chain_skip_tripped",
                    dispatch_id=dispatch_id,
                    candidate=candidate.provider_model_ref,
                    attempt=attempt_index + 1,
                )
                continue

            provider = self._boot_or_skip(
                candidate,
                dispatch_id=dispatch_id,
                attempt_index=attempt_index,
                chain_length=len(chain),
                prior_failures=prior_failures,
                hop_breakdown=hop_breakdown,
                unbootable_causes=unbootable_causes,
            )
            if provider is None:
                continue
            limiter = provider.rate_limiter
            if limiter is not None and limiter.is_blocked():
                blocked_until_iso = _rate_limit_blocked_until_iso(limiter)
                reason = f"rate_limited until {blocked_until_iso}"
                last_error = RateLimitError(reason)
                prior_failures.append((candidate.provider_model_ref, reason))
                hop_breakdown.append(
                    {
                        "provider_model_ref": candidate.provider_model_ref,
                        "reason": reason,
                        "elapsed_s": 0.0,
                    }
                )
                logger.warning(
                    "proxy_chain_skip_rate_limited",
                    dispatch_id=dispatch_id,
                    candidate=candidate.provider_model_ref,
                    attempt=attempt_index + 1,
                    chain_length=len(chain),
                    chain_remaining=len(chain) - attempt_index - 1,
                    reason=reason,
                    blocked_until=blocked_until_iso,
                )
                continue

            remaining = deadline - time.monotonic()
            if candidate.provider_id == "claude_code":
                effective_timeout = max(remaining, self._settings.claude_code_subprocess_timeout)
            elif remaining <= 0:
                budget_exhausted = True
                hop_breakdown.append(
                    {
                        "provider_model_ref": candidate.provider_model_ref,
                        "reason": "dispatch_budget_exhausted_before_dispatch",
                        "elapsed_s": 0.0,
                    }
                )
                logger.warning(
                    "proxy_dispatch_budget_exhausted_before_dispatch",
                    dispatch_id=dispatch_id,
                    candidate=candidate.provider_model_ref,
                    attempt=attempt_index + 1,
                    budget_s=self._settings.dispatch_total_budget_s,
                )
                continue
            else:
                effective_timeout = remaining

            if self._dispatch_guard is not None:
                slot.call, refusal = self._dispatch_guard.judge(
                    candidate_ref, provider, original_request, dispatch_id=dispatch_id
                )
                if refusal is not None:
                    prior_failures.append((candidate.provider_model_ref, refusal.reason))
                    hop_breakdown.append(
                        {
                            "provider_model_ref": candidate.provider_model_ref,
                            "reason": refusal.reason,
                            "elapsed_s": 0.0,
                        }
                    )
                    if refusal.refuse:
                        for event in acc:
                            yield event
                        yield format_error_event(
                            refusal.reason,
                            f"{refusal.stop_message()} (dispatch_id={dispatch_id})",
                        )
                        return
                    acc.note_refusal(refusal)
                    continue

            request_id = f"req_{uuid.uuid4().hex[:12]}"
            attempt_request = original_request.model_copy(
                update={"model": candidate.provider_model}, deep=True
            )
            logger.info(
                "API_REQUEST: request_id={} model={} messages={} attempt={}/{}",
                request_id,
                attempt_request.model,
                len(attempt_request.messages),
                attempt_index + 1,
                len(chain),
            )
            if self._settings.proxy_log_full_content:
                logger.debug("FULL_PAYLOAD [{}]: {}", request_id, attempt_request.model_dump())
            else:
                logger.debug(
                    "FULL_PAYLOAD [{}]: <redacted> model={} messages={}",
                    request_id,
                    attempt_request.model,
                    len(attempt_request.messages),
                )
            attempt_started = time.monotonic()
            try:
                stream = _open_filtered_stream(
                    provider,
                    attempt_request,
                    input_tokens=input_tokens,
                    request_id=request_id,
                    dispatch_id=dispatch_id,
                    candidate=candidate.provider_model_ref,
                )
                peek = await asyncio.wait_for(
                    peek_for_content(
                        stream, first_byte_deadline_s=self._settings.first_byte_deadline_s
                    ),
                    timeout=effective_timeout,
                )
            except TimeoutError as exc:
                attempt_latency_s = round(time.monotonic() - attempt_started, 3)
                last_error = exc
                budget_exhausted = True
                reason = "dispatch_budget_exhausted"
                prior_failures.append((candidate.provider_model_ref, reason))
                hop_breakdown.append(
                    {
                        "provider_model_ref": candidate.provider_model_ref,
                        "reason": reason,
                        "elapsed_s": attempt_latency_s,
                    }
                )
                logger.warning(
                    "proxy_chain_failover_fired",
                    dispatch_id=dispatch_id,
                    request_id=request_id,
                    attempt=attempt_index + 1,
                    chain_length=len(chain),
                    chain_remaining=len(chain) - attempt_index - 1,
                    primary=candidate.provider_model_ref,
                    primary_reason=reason,
                    primary_error_type=type(exc).__name__,
                    primary_error=str(exc)[:200],
                    latency_s=attempt_latency_s,
                    breaker_strike=True,
                )
                self._trip_breaker(candidate, reason, chain=chain)
                continue
            except Exception as exc:
                attempt_latency_s = round(time.monotonic() - attempt_started, 3)
                last_error = exc
                acc.keep(_fail_metered(slot.take(), exc))
                primary_reason = _classify_failover_reason(exc)
                strikes = primary_reason not in NO_TRIP_REASONS
                prior_failures.append((candidate.provider_model_ref, primary_reason))
                hop_breakdown.append(
                    {
                        "provider_model_ref": candidate.provider_model_ref,
                        "reason": primary_reason,
                        "elapsed_s": attempt_latency_s,
                    }
                )
                logger.warning(
                    "proxy_chain_failover_fired",
                    dispatch_id=dispatch_id,
                    request_id=request_id,
                    attempt=attempt_index + 1,
                    chain_length=len(chain),
                    chain_remaining=len(chain) - attempt_index - 1,
                    primary=candidate.provider_model_ref,
                    primary_reason=primary_reason,
                    primary_error_type=type(exc).__name__,
                    primary_error=str(exc)[:200],
                    latency_s=attempt_latency_s,
                    breaker_strike=strikes,
                )
                if isinstance(exc, SubscriptionLimitError):
                    subscription_cause = exc.sentence(
                        provider=candidate.provider_id, tail=GATEWAY_SUBSCRIPTION_TAIL
                    )
                if strikes:
                    self._trip_breaker(
                        candidate,
                        primary_reason,
                        chain=chain,
                        exc=exc,
                    )
                continue

            attempt_latency_s = round(time.monotonic() - attempt_started, 3)

            if peek.got_content:
                ref = ModelRef.parse(candidate.provider_model_ref)
                self._record_completion_outcome(
                    ref,
                    attempt_latency_s,
                    peek.final_output_tokens,
                    dispatch_id=dispatch_id,
                    request_id=request_id,
                    candidate=candidate,
                    attempt_index=attempt_index,
                    prior_failures=prior_failures,
                    budget_retry=False,
                )
                if acc.first_refusal is not None:
                    yield acc.first_refusal.fallback_event(
                        candidate.provider_model_ref, candidate.provider_id, dispatch_id=dispatch_id
                    )
                for buffered_chunk in peek.buffered:
                    if slot.call is not None:
                        slot.call.feed(buffered_chunk)
                    yield buffered_chunk
                async for chunk in stream:
                    if slot.call is not None:
                        slot.call.feed(chunk)
                    yield chunk
                acc.keep(slot.settle())
                for event in acc:
                    yield event
                return

            acc.keep(_settle_peek(slot.take(), peek))

            if self._settings.budget_retry_enabled and peek.looks_budget_starved:
                retry_peek = await self._retry_with_more_budget(
                    candidate=candidate,
                    provider=provider,
                    attempt_request=attempt_request,
                    input_tokens=input_tokens,
                    dispatch_id=dispatch_id,
                    attempt_index=attempt_index,
                    deadline=deadline,
                    acc=acc,
                )
                if retry_peek is not None and retry_peek.got_content:
                    retry_latency_s = round(time.monotonic() - attempt_started, 3)
                    ref = ModelRef.parse(candidate.provider_model_ref)
                    self._record_completion_outcome(
                        ref,
                        retry_latency_s,
                        retry_peek.final_output_tokens,
                        dispatch_id=dispatch_id,
                        request_id=request_id,
                        candidate=candidate,
                        attempt_index=attempt_index,
                        prior_failures=prior_failures,
                        budget_retry=True,
                    )
                    if acc.first_refusal is not None:
                        yield acc.first_refusal.fallback_event(
                            candidate.provider_model_ref,
                            candidate.provider_id,
                            dispatch_id=dispatch_id,
                        )
                    for buffered_chunk in retry_peek.buffered:
                        yield buffered_chunk
                    for event in acc:
                        yield event
                    return

            empty_reason = _classify_empty_peek(peek)
            strikes = empty_reason not in NO_TRIP_REASONS
            prior_failures.append((candidate.provider_model_ref, empty_reason))
            hop_breakdown.append(
                {
                    "provider_model_ref": candidate.provider_model_ref,
                    "reason": empty_reason,
                    "elapsed_s": attempt_latency_s,
                }
            )
            logger.warning(
                "proxy_chain_failover_fired",
                dispatch_id=dispatch_id,
                request_id=request_id,
                attempt=attempt_index + 1,
                chain_length=len(chain),
                chain_remaining=len(chain) - attempt_index - 1,
                primary=candidate.provider_model_ref,
                primary_reason=empty_reason,
                upstream_status_code=peek.upstream_status_code,
                upstream_error_type=peek.upstream_error_type,
                stream_done=peek.stream_done,
                buffered_events=len(peek.buffered),
                latency_s=attempt_latency_s,
                breaker_strike=strikes,
            )
            if strikes:
                self._trip_breaker(candidate, empty_reason, chain=chain)

        acc.keep(slot.settle())
        for event in acc:
            yield event
        logger.error(
            "proxy_chain_exhausted",
            dispatch_id=dispatch_id,
            chain_length=len(chain),
            attempts=len(chain),
            attempted=[c.provider_model_ref for c in chain],
            failures=prior_failures,
            last_error_type=type(last_error).__name__ if last_error else None,
            last_error_message=str(last_error)[:200] if last_error else None,
            budget_exhausted=budget_exhausted,
        )
        if budget_exhausted:
            logger.error(
                "proxy_dispatch_budget_exhausted",
                dispatch_id=dispatch_id,
                budget_s=self._settings.dispatch_total_budget_s,
                hops=hop_breakdown,
            )
            raise HTTPException(
                status_code=504,
                detail={
                    "error": "dispatch_budget_exhausted",
                    "dispatch_id": dispatch_id,
                    "budget_s": self._settings.dispatch_total_budget_s,
                    "hops": hop_breakdown,
                },
            )
        if last_error is not None:
            exhaustion_message = str(last_error)[:200]
            if unbootable_causes:
                exhaustion_message = f"{exhaustion_message}; {'; '.join(unbootable_causes)}"
        elif unbootable_causes:
            exhaustion_message = "; ".join(unbootable_causes)
        else:
            exhaustion_message = (
                f"All {len(chain)} provider candidate(s) returned empty completions."
            )
        if subscription_cause is None:
            subscription_cause = self._exhaustion_cause(chain, original_request)
        if subscription_cause is not None:
            yield format_error_event(
                SUBSCRIPTION_EXHAUSTED,
                f"{subscription_cause} (dispatch_id={dispatch_id})",
            )
            return
        if isinstance(last_error, OutputCapExceededError):
            yield format_error_event(
                OUTPUT_CAP_REASON,
                f"{str(last_error)[:2000]} (dispatch_id={dispatch_id})",
            )
            return
        yield format_error_event(
            "chain_exhausted",
            f"{exhaustion_message} (dispatch_id={dispatch_id}, "
            "see proxy logs for the per-attempt outcome)",
        )

    async def _retry_with_more_budget(
        self,
        *,
        candidate: ResolvedModel,
        provider: BaseProvider,
        attempt_request: MessagesRequest,
        input_tokens: int,
        dispatch_id: str,
        attempt_index: int,
        deadline: float,
        acc: _WalkAccumulator | None = None,
    ) -> PeekResult | None:
        """Re-issue a budget-starved candidate once with a larger ``max_tokens``.

        A thinking model whose hidden reasoning consumed the whole budget
        returns an empty completion that :func:`peek_for_content` flags as
        ``looks_budget_starved``.  Rather than fail over — discarding a
        capable model that only needed headroom — retry the SAME candidate
        with ``max_tokens`` enlarged by ``budget_retry_factor`` (floored
        and capped), on the ``provider`` the walk already resolved for it.
        Returns the retry's :class:`PeekResult`, or ``None``
        when no enlargement is possible or the retry raised.

        SP-CHAIN-REQUEST-BUDGET: before issuing the retry, ``deadline`` is
        checked against the current clock ; a dispatch whose total budget
        has already run out returns ``None`` immediately without ever
        re-invoking the provider, so this retry cannot silently spend more
        wall clock than the dispatch has left.  When the deadline still has
        headroom, the retry's own ``peek_for_content`` await is clamped to
        the remaining budget the same way the primary attempt is.

        The optional ``acc`` accumulates the retry's metering event into
        the walk's shared accumulator, so the caller yields all events
        (primary + retry) via a single iteration.
        """
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        original_max = attempt_request.max_tokens
        if original_max is None:
            enlarged = self._settings.budget_retry_cap
        else:
            enlarged = min(
                max(
                    original_max * self._settings.budget_retry_factor,
                    self._settings.budget_retry_floor,
                ),
                self._settings.budget_retry_cap,
            )
            if enlarged <= original_max:
                return None
        retry_request = attempt_request.model_copy(update={"max_tokens": enlarged}, deep=True)
        metered: MeteredCall | None = None
        if self._dispatch_guard is not None:
            metered, refusal = self._dispatch_guard.judge(
                ModelRef.parse(candidate.provider_model_ref),
                provider,
                retry_request,
                dispatch_id=dispatch_id,
            )
            if refusal is not None:
                logger.warning(
                    "proxy_budget_retry_skipped",
                    dispatch_id=dispatch_id,
                    candidate=candidate.provider_model_ref,
                    reason=refusal.reason,
                )
                return None
        retry_peek, event = await self._dispatch_budget_retry(
            candidate=candidate,
            provider=provider,
            retry_request=retry_request,
            input_tokens=input_tokens,
            dispatch_id=dispatch_id,
            attempt_index=attempt_index,
            remaining=remaining,
            original_max=original_max,
            enlarged=enlarged,
            metered=metered,
        )
        if acc is not None:
            acc.keep(event)
        return retry_peek

    async def _dispatch_budget_retry(
        self,
        *,
        candidate: ResolvedModel,
        provider: BaseProvider,
        retry_request: MessagesRequest,
        input_tokens: int,
        dispatch_id: str,
        attempt_index: int,
        remaining: float,
        original_max: int | None,
        enlarged: int,
        metered: MeteredCall | None,
    ) -> tuple[PeekResult | None, str | None]:
        """Send the enlarged retry of :meth:`_retry_with_more_budget` on ``provider`` and peek at it.

        The retry's ``metered`` call, when the guard admitted one, is
        settled on every exit: by its peek (:func:`_settle_peek`), by the
        error that ended it (:func:`_fail_metered`), or as finished before
        a cancel or an interrupt propagates.

        Returns:
            The retry's peek (None when it raised) and the metering event
            of its settled call, if any.
        """
        request_id = f"req_{uuid.uuid4().hex[:12]}"
        retry_started = time.monotonic()
        try:
            stream = _open_filtered_stream(
                provider,
                retry_request,
                input_tokens=input_tokens,
                request_id=request_id,
                dispatch_id=dispatch_id,
                candidate=candidate.provider_model_ref,
            )
            retry_peek = await asyncio.wait_for(
                peek_for_content(
                    stream, first_byte_deadline_s=self._settings.first_byte_deadline_s
                ),
                timeout=remaining,
            )
        except Exception as exc:
            logger.warning(
                "proxy_budget_retry_failed",
                dispatch_id=dispatch_id,
                request_id=request_id,
                candidate=candidate.provider_model_ref,
                error_type=type(exc).__name__,
                error=str(exc)[:200],
                latency_s=round(time.monotonic() - retry_started, 3),
            )
            return None, _fail_metered(metered, exc)
        except BaseException:
            if metered is not None:
                metered.finish()
            raise
        logger.info(
            "proxy_budget_retry",
            dispatch_id=dispatch_id,
            request_id=request_id,
            candidate=candidate.provider_model_ref,
            attempt=attempt_index + 1,
            original_max_tokens=original_max,
            enlarged_max_tokens=enlarged,
            got_content=retry_peek.got_content,
            latency_s=round(time.monotonic() - retry_started, 3),
        )
        return retry_peek, _settle_peek(metered, retry_peek)

    def count_tokens(self, request_data: TokenCountRequest) -> TokenCountResponse:
        """Count tokens for a request after applying configured model routing."""
        request_id = f"req_{uuid.uuid4().hex[:12]}"
        with logger.contextualize(request_id=request_id):
            try:
                routed = self._model_router.resolve_token_count_request(request_data)
                tokens = self._token_counter(
                    routed.request.messages, routed.request.system, routed.request.tools
                )
                logger.info(
                    "COUNT_TOKENS: request_id={} model={} messages={} input_tokens={}",
                    request_id,
                    routed.request.model,
                    len(routed.request.messages),
                    tokens,
                )
                return TokenCountResponse(input_tokens=tokens)
            except Exception as e:
                logger.error(
                    "COUNT_TOKENS_ERROR: request_id={} error={}\n{}",
                    request_id,
                    get_user_facing_error_message(e),
                    traceback.format_exc(),
                )
                raise HTTPException(status_code=500, detail=get_user_facing_error_message(e)) from e
