"""The metered Anthropic budget: every call priced before dispatch, summed, refused by name (SP-ANTHROPIC-BUDGET-GUARD).

One module serves the two places a metered key is used (D1): the
gateway (:mod:`repoach.llm_proxy.routing.budget_gate`, the table in its
state database) and the in-process ``anthropic`` provider
(:mod:`repoach.providers.direct`, the table beside its usage ledger).
Both write ``anthropic_spend`` rows through :func:`record_spend` and read
the running total through :func:`budget_state`; the two never add up to
one total, since one key is used by one of them at a time (A2), unless
both name the same ``REPOACH_BUDGET_DB_PATH``.

A call is judged before it is sent (D2): :func:`admit` estimates it as an
upper bound (the prompt at the input price plus ``max_tokens`` at the
output price, the prompt counted by :func:`request_prompt_tokens`, the
rule :data:`ESTIMATOR_NAME`) and refuses it when the running total plus
the estimate would pass the budget (``budget_exhausted``), when the model
has no price row on the day (``unpriced_model``, D5), or when the table
cannot be read (``budget_ledger_unwritable``: a guard that cannot count
does not admit).  The real usage of an admitted call is recorded, so the
total may pass the budget by at most the real cost of the calls in flight
(admitted, not yet recorded) when the budget is crossed; one call when
calls run one at a time; never when real usage stays under the estimate.

The budget is configuration read once per process (D4,
:func:`load_budget_config`): ``[budget]`` in ``repoach.toml`` or the
``REPOACH_BUDGET_*`` variables, the file never in CI (D10).  A budget
of 0, the default, refuses every metered call: the owner states a
budget before the key spends.
The spend window is not cached with it (D9, :func:`budget_window`): a
``monthly`` window is the calendar month of each call's UTC day, so a
process that runs across 00:00 UTC on the 1st judges the next call
against the new month alone.

No key value, prefix included, ever reaches a log or an error
(:func:`key_kind` names the kind, never the characters, D6).
"""

from __future__ import annotations

import calendar
import json
import math
import os
import threading
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, model_validator
from sqlalchemy import (
    Column,
    Date,
    DateTime,
    Float,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    create_engine,
    func,
    insert,
    select,
)
from sqlalchemy.exc import SQLAlchemyError

from ..core.anthropic_keys import (
    USER_KEY_PREFIX,
    USER_KEY_WARNING,
    WORKSPACE_ID_VAR,
    WORKSPACE_KEY_PREFIX,
)
from ..core.config import configured_env_value
from ..core.logging import get_logger
from ..core.sqlite_schema_init import ensure_schema_created
from ..project.config import (
    BUDGET_ENV_NAMES,
    BUDGET_ENV_ONLY_VAR,
    BudgetOnExhausted,
    BudgetPeriod,
    budget_period_problem,
    load_project_config,
    resolve_budget_period,
    resolve_budget_section,
)
from .errors import GatewayError, ProviderConfigError
from .prices import ANTHROPIC_HOST, GEMINI_HOST, price_call, price_row

_log = get_logger(__name__)

METERED_PROVIDERS: frozenset[str] = frozenset({"anthropic", "gemini"})
"""Providers whose calls the guard prices, admits and sums."""

METERED_HOSTS: frozenset[str] = frozenset({ANTHROPIC_HOST})
"""API hosts whose spend the guard meters under any provider name (0.14, #340).

The Anthropic account is metered by host: a generic provider configured
with ``api.anthropic.com`` as its base URL under another name is reserved,
recorded and refused like ``anthropic/*``.
"""

CHARS_PER_TOKEN = Decimal("3.0")
"""Characters per prompt token the estimate assumes (calibrated 2026-12-06, amendment 0.14).

The ``cl100k_base`` count runs at 3.221 characters per token at the densest
of 1114 repository files of the shapes a review sends (minified-text
shapes such as base64 or CJK go lower and no character ratio covers them),
so 3.0 keeps the estimate an upper bound with a 7 % margin on that corpus.
"""

ESTIMATOR_NAME = "ceil(chars / 3.0)"
"""The name of the one prompt-token estimator of repoach (D2), computed by :func:`estimate_prompt_tokens`.

The guard needs an upper bound, so the rule is a character ratio calibrated
on 2026-12-06 against the vendor tokenizer (``cl100k_base``, the oracle of
:func:`~repoach.llm_proxy.core.anthropic.tokens.get_token_count`) over 1114
repository files plus the five fixture prompts; no ``count_tokens``
round-trip is made.
"""

DEFAULT_WARN_RATIO = 0.8

BUDGET_DB_PATH_VAR = "REPOACH_BUDGET_DB_PATH"
"""Pins the ``anthropic_spend`` database; both routes naming one file share one total (A2)."""

WORKSPACE_HEADER = "anthropic-workspace-id"

REFUSAL_BUDGET_EXHAUSTED = "budget_exhausted"
REFUSAL_UNPRICED_MODEL = "unpriced_model"
REFUSAL_LEDGER_UNWRITABLE = "budget_ledger_unwritable"

BUDGET_REFUSALS: tuple[str, ...] = (
    REFUSAL_BUDGET_EXHAUSTED,
    REFUSAL_UNPRICED_MODEL,
    REFUSAL_LEDGER_UNWRITABLE,
)
"""Every reason a metered call is refused before dispatch."""

UPPER_BOUND_NOTE = "upper bound, call incomplete"
"""The end of the ``price_source`` of a row recorded at its upper bound (D11, :func:`record_upper_bound`)."""

SUBSCRIPTION_SUFFIX = "reviewed on the subscription"
NOT_TAKEN_SUFFIX = "next hop not taken"

_CENT = Decimal("0.01")

KeyKind = Literal["workspace", "user", "unknown"]

_metadata = MetaData()

anthropic_spend = Table(
    "anthropic_spend",
    _metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("host", String, nullable=False),
    Column("model", String, nullable=False),
    Column("input", Integer, nullable=False),
    Column("output", Integer, nullable=False),
    Column("cache_read", Integer, nullable=False),
    Column("cache_write", Integer, nullable=False),
    Column("cost_usd", Float, nullable=False),
    Column("price_source", String, nullable=False),
    Column("day", Date, nullable=False),
    Column("run_id", String, nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Index("ix_anthropic_spend_day", "day"),
)
"""``db:table:anthropic_spend``: one row per metered call that ran."""


class BudgetConfig(BaseModel):
    """The budget one process admits metered calls against.

    Attributes:
        budget_usd: The budget in USD; 0 refuses every metered call.
        period: The spend window (D9): ``monthly``, the calendar month of
            the call's UTC day, or ``since``, every day from ``since``.
            Unset, it is ``since`` when ``since`` is given, else ``monthly``.
        since: The first day counted under ``since``; None under ``monthly``.
        warn_ratio: The share of the budget past which lines say ``WARN``.
        on_exhausted: ``next_hop`` (a refused hop falls to the next one,
            named) or ``refuse`` (the chain ends there).
        db_path: The database holding ``anthropic_spend``.
    """

    model_config = ConfigDict(frozen=True)

    budget_usd: Decimal = Decimal(0)
    period: BudgetPeriod
    since: date | None = None
    warn_ratio: float = DEFAULT_WARN_RATIO
    on_exhausted: BudgetOnExhausted = "next_hop"
    db_path: Path

    @model_validator(mode="before")
    @classmethod
    def _resolve_period(cls, data: Any) -> Any:
        """Resolve an unset period from ``since`` and refuse a pair D9 refuses.

        Raises:
            ValueError: ``monthly`` with a ``since``, or ``since`` without one.
        """
        if not isinstance(data, dict):
            return data
        since = data.get("since")
        since_text = since.isoformat() if isinstance(since, date) else since
        return {**data, "period": resolve_budget_period(data.get("period"), since_text)}


class SpendRow(BaseModel):
    """One metered call that ran, priced from its real ``usage``.

    Attributes:
        host: The API host the call reached.
        model: The model id as sent.
        input: Uncached prompt tokens.
        output: Completion tokens.
        cache_read: Prompt-cache hits.
        cache_write: Prompt-cache writes.
        cost_usd: The priced cost.
        price_source: The price row used (:attr:`~repoach.providers.prices.PriceRow.source`).
        day: The day of the call.
        run_id: The run or dispatch the call belonged to, None when unknown.
    """

    model_config = ConfigDict(frozen=True)

    host: str
    model: str
    input: int
    output: int
    cache_read: int
    cache_write: int
    cost_usd: Decimal
    price_source: str
    day: date
    run_id: str | None = None


class BudgetState(BaseModel):
    """The running total against the budget.

    Attributes:
        spent_usd: Sum of ``anthropic_spend.cost_usd`` over the window.
        budget_usd: The budget.
        since: The window's first day.
        ratio: ``spent / budget``; 1.0 when the budget is 0.
        period: The window's period (D9).
        until: The window's last day under ``monthly``; None under ``since``.
    """

    model_config = ConfigDict(frozen=True)

    spent_usd: Decimal
    budget_usd: Decimal
    since: date
    ratio: float
    period: BudgetPeriod = "since"
    until: date | None = None


class BudgetRefusedError(GatewayError):
    """A metered call refused before dispatch; ``reason`` is one of :data:`BUDGET_REFUSALS`.

    ``retryable = False``: the same call is refused the same way, so no
    retry loop repeats it.  ``state`` is the running total when known.
    """

    retryable = False
    reason: str = REFUSAL_BUDGET_EXHAUSTED

    def __init__(self, message: str, *, state: BudgetState | None = None) -> None:
        super().__init__(message)
        self.state = state


class BudgetExhaustedError(BudgetRefusedError):
    """The call's estimate would take the total past the budget (``budget_exhausted``)."""

    reason = REFUSAL_BUDGET_EXHAUSTED


class UnpricedModelError(BudgetRefusedError):
    """A metered model with no price row on the day of the call (``unpriced_model``)."""

    reason = REFUSAL_UNPRICED_MODEL


class BudgetLedgerUnwritableError(BudgetRefusedError):
    """The spend table cannot be read or written (``budget_ledger_unwritable``)."""

    reason = REFUSAL_LEDGER_UNWRITABLE


REFUSAL_ERRORS: dict[str, type[BudgetRefusedError]] = {
    REFUSAL_BUDGET_EXHAUSTED: BudgetExhaustedError,
    REFUSAL_UNPRICED_MODEL: UnpricedModelError,
    REFUSAL_LEDGER_UNWRITABLE: BudgetLedgerUnwritableError,
}
"""The error each refusal reason is raised as, on the client side of the gateway too."""

_SCHEMA_READY: set[Path] = set()
_SCHEMA_LOCK = threading.Lock()
_WARNED = threading.Event()


def is_metered_provider(name: str, host: str) -> bool:
    """True when the guard meters this provider (D2, 0.14).

    A provider named in :data:`METERED_PROVIDERS` is metered whatever its
    host; any other provider is metered when its resolved ``host`` is in
    :data:`METERED_HOSTS`. An empty host never meters by itself, so a
    subscription or local provider whose transport names no base URL stays
    unmetered.
    """
    return name in METERED_PROVIDERS or host in METERED_HOSTS


def reset_budget_process_state() -> None:
    """Forget the cached configuration, the held estimates and the once-per-process warning (tests only)."""
    load_budget_config.cache_clear()
    _WARNED.clear()
    with _PENDING_LOCK:
        _PENDING.clear()
    with _SCHEMA_LOCK:
        _SCHEMA_READY.clear()


def _usd(value: Decimal) -> str:
    """Two decimals, half up: the figure every line prints."""
    return str(value.quantize(_CENT, rounding=ROUND_HALF_UP))


def _engine(db_path: Path) -> Any:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(
        f"sqlite:///{db_path}",
        future=True,
        connect_args={"timeout": 30, "check_same_thread": False},
    )
    with _SCHEMA_LOCK:
        if db_path not in _SCHEMA_READY:
            ensure_schema_created(engine, _metadata)
            _SCHEMA_READY.add(db_path)
    return engine


def budget_window(config: BudgetConfig, on: date) -> tuple[date, date | None]:
    """Return the first and last day of the window holding ``on`` (D9).

    Args:
        config: The budget.
        on: The UTC day of the call or the read.

    Returns:
        ``(1st, last day)`` of ``on``'s calendar month under ``monthly``;
        ``(since, None)`` under ``since``.
    """
    if config.period == "monthly":
        last = calendar.monthrange(on.year, on.month)[1]
        return on.replace(day=1), on.replace(day=last)
    if config.since is None:
        raise ProviderConfigError(str(budget_period_problem("since", None)))
    return config.since, None


def window_label(state: BudgetState) -> str:
    """``window 2026-12-01..2026-12-31 (monthly)``, or ``since 2026-11-15`` under ``since`` (D7)."""
    if state.period == "monthly" and state.until is not None:
        return f"window {state.since.isoformat()}..{state.until.isoformat()} (monthly)"
    return f"since {state.since.isoformat()}"


@lru_cache(maxsize=8)
def load_budget_config(root: Path, default_db_path: Path) -> BudgetConfig:
    """Read the budget once per process: environment, then ``[budget]``, then the defaults.

    Under ``REPOACH_BUDGET_ENV_ONLY=1`` (:data:`~repoach.project.config.BUDGET_ENV_ONLY_VAR`,
    set by ``repoach ci review`` in every child) ``repoach.toml`` is not
    read: in CI ``root`` is the pull request's checkout (D10).

    Args:
        root: The project root whose ``repoach.toml`` and env layers are read.
        default_db_path: The table's database when ``REPOACH_BUDGET_DB_PATH``
            is unset (the gateway's state database, or the review ledger).

    Returns:
        The configuration; its period resolved as D9 says (``since`` when
        a first day is set and no period is, else ``monthly``).

    Raises:
        ProviderConfigError: ``repoach.toml`` or a ``REPOACH_BUDGET_*``
            value is invalid, or the period and ``since`` conflict
            (:func:`~repoach.project.config.budget_period_problem`).
    """
    env = {
        name: value
        for name in BUDGET_ENV_NAMES.values()
        if (value := configured_env_value((name,), root)) is not None
    }
    env_only = os.environ.get(BUDGET_ENV_ONLY_VAR, "").strip() == "1"
    try:
        file_section = None if env_only else load_project_config(root).budget
        section = resolve_budget_section(env, file_section)
        period = resolve_budget_period(section.period, section.since)
    except ValueError as exc:
        raise ProviderConfigError(f"budget configuration invalid: {exc}") from exc
    pinned = configured_env_value((BUDGET_DB_PATH_VAR,), root)
    if env_only and pinned is None:
        raise ProviderConfigError(
            f"budget ledger path missing: {BUDGET_DB_PATH_VAR} is required when "
            f"{BUDGET_ENV_ONLY_VAR}=1 (CI); the pull request cannot choose it"
        )
    db_path = Path(pinned).expanduser() if pinned else default_db_path
    return BudgetConfig(
        budget_usd=Decimal(section.usd),
        period=period,
        since=date.fromisoformat(section.since) if section.since is not None else None,
        warn_ratio=float(section.warn_ratio),
        on_exhausted=section.on_exhausted,
        db_path=db_path,
    )


def estimate_prompt_tokens(text_length: int) -> int:
    """Return the prompt count :data:`ESTIMATOR_NAME` gives for ``text_length`` characters (0 when negative)."""
    return math.ceil(Decimal(max(text_length, 0)) / CHARS_PER_TOKEN)


def request_prompt_tokens(request: Any) -> int:
    """Estimate a request's prompt over the JSON of its ``system``, ``messages`` and ``tools`` (D2).

    Duck-typed: any object carrying those attributes (a gateway
    ``MessagesRequest``, the direct route's translated request) is
    counted, an absent part as ``null``; pydantic parts are dumped first.
    """
    parts: list[Any] = [
        getattr(request, "system", None),
        getattr(request, "messages", None),
        getattr(request, "tools", None),
    ]
    text = json.dumps(
        [part.model_dump() if hasattr(part, "model_dump") else _dump(part) for part in parts],
        default=str,
        ensure_ascii=False,
    )
    return estimate_prompt_tokens(len(text))


def _dump(value: Any) -> Any:
    """A list's pydantic items dumped to plain data; anything else unchanged."""
    if isinstance(value, list):
        return [item.model_dump() if hasattr(item, "model_dump") else item for item in value]
    return value


def request_max_tokens(request: Any, *, default: int) -> int:
    """Return the request's ``max_tokens``, else ``default`` when it is unset or absent."""
    return int(getattr(request, "max_tokens", None) or default)


def estimate_call_usd(
    *, host: str, model: str, prompt_tokens: int, max_tokens: int, on: date
) -> Decimal:
    """Price the worst case of one call: the whole prompt uncached, ``max_tokens`` produced.

    Args:
        host: The API host the call will reach.
        model: The model id as sent.
        prompt_tokens: The prompt's token count (or its estimate).
        max_tokens: The request's output cap.
        on: The day of the call.

    Returns:
        The estimate in USD.

    Raises:
        UnpricedModelError: ``model`` has no price row at ``host`` on ``on``.
    """
    row = price_row(host, model, on=on)
    if row is None:
        raise UnpricedModelError(
            f"unpriced model: no price row for {model} at {host} on {on.isoformat()}; "
            "a guard cannot sum what it cannot price"
        )
    return (
        Decimal(prompt_tokens) * row.input_per_mtok + Decimal(max_tokens) * row.output_per_mtok
    ) / Decimal(1_000_000)


def budget_state(config: BudgetConfig, *, on: date | None = None) -> BudgetState:
    """Return the running total over the window holding ``on`` (:func:`budget_window`).

    A database that does not exist yet holds no spend; it is not created
    by a read, so ``repoach doctor`` and ``/health`` leave no file behind.

    Args:
        config: The budget.
        on: The UTC day whose window is summed; today (UTC) when None.

    Raises:
        BudgetLedgerUnwritableError: The table cannot be read.
    """
    first, last = budget_window(config, on or datetime.now(UTC).date())
    if not config.db_path.exists():
        spent: object = 0
    else:
        spent = _sum_window(config, first, last)
    spent_usd = Decimal(str(spent or 0))
    budget = config.budget_usd
    ratio = float(spent_usd / budget) if budget > 0 else 1.0
    return BudgetState(
        spent_usd=spent_usd,
        budget_usd=budget,
        since=first,
        ratio=ratio,
        period=config.period,
        until=last,
    )


def _in_window(first: date, last: date | None) -> Any:
    """The ``anthropic_spend.day`` clause of a window."""
    clause = anthropic_spend.c.day >= first
    return clause if last is None else clause & (anthropic_spend.c.day <= last)


def _require_writable(config: BudgetConfig) -> None:
    """Create the spend table before a call is admitted, so a call that cannot be counted never goes.

    Raises:
        BudgetLedgerUnwritableError: The database cannot be created or opened.
    """
    try:
        _engine(config.db_path)
    except (OSError, SQLAlchemyError) as exc:
        raise BudgetLedgerUnwritableError(
            f"budget ledger unwritable at {config.db_path}: {type(exc).__name__}; "
            "a guard that cannot count does not admit"
        ) from exc


def _sum_window(config: BudgetConfig, first: date, last: date | None) -> object:
    """Sum ``cost_usd`` over the days ``first`` to ``last`` (open when None) in an existing database.

    Raises:
        BudgetLedgerUnwritableError: The table cannot be read.
    """
    try:
        with _engine(config.db_path).connect() as conn:
            return conn.execute(
                select(func.coalesce(func.sum(anthropic_spend.c.cost_usd), 0)).where(
                    _in_window(first, last)
                )
            ).scalar()
    except (OSError, SQLAlchemyError) as exc:
        raise BudgetLedgerUnwritableError(
            f"budget ledger unreadable at {config.db_path}: {type(exc).__name__}; "
            "a guard that cannot count does not admit"
        ) from exc


def exhausted_sentence(state: BudgetState) -> str:
    """``budget exhausted: <spent> of <budget> USD since <date>`` (format:budget-refusal-line).

    Under ``monthly`` the window replaces ``since``: ``budget exhausted:
    <spent> of <budget> USD, window 2026-12-01..2026-12-31 (monthly)``.
    """
    head = f"budget exhausted: {_usd(state.spent_usd)} of {_usd(state.budget_usd)} USD"
    if state.period == "monthly":
        return f"{head}, {window_label(state)}"
    return f"{head} {window_label(state)}"


def refusal_head(error: BudgetRefusedError) -> str:
    """The first half of every refusal sentence: the figures, else the refusal itself."""
    if error.reason == REFUSAL_BUDGET_EXHAUSTED and error.state is not None:
        return exhausted_sentence(error.state)
    return str(error)


def fallback_sentence(head: str, served_by: str, *, subscription: bool = True) -> str:
    """The D3 sentence of a refused hop the chain's next hop served.

    ``<head>; reviewed on the subscription (claude_code/opus)`` when the
    hop that served bills a subscription, else ``<head>; served by the
    next hop (<ref>)``.
    """
    if subscription:
        return f"{head}; {SUBSCRIPTION_SUFFIX} ({served_by})"
    return f"{head}; served by the next hop ({served_by})"


def refused_sentence(head: str) -> str:
    """The D3 sentence of a refused hop under ``on_exhausted = refuse``."""
    return f"{head}; {NOT_TAKEN_SUFFIX}"


class Reservation:
    """An admitted call's estimate, held against the budget until its real cost is recorded.

    Calls run in parallel (four reviewers at once): without the hold, each
    would be judged against a total that does not yet count the others.
    The hold lives in this process only; :meth:`release` is idempotent.
    """

    def __init__(self, db_path: Path, amount: Decimal, state: BudgetState, *, held: bool) -> None:
        self._db_path = db_path
        self.amount = amount
        self.state = state
        self._released = not held

    def release(self) -> None:
        """Stop holding the estimate (the call was recorded, failed or was abandoned)."""
        with _PENDING_LOCK:
            if self._released:
                return
            self._released = True
            _PENDING[self._db_path] = _PENDING.get(self._db_path, Decimal(0)) - self.amount


_PENDING_LOCK = threading.Lock()
_PENDING: dict[Path, Decimal] = {}
"""Estimates of admitted calls not yet recorded, per spend table (this process only)."""


def _judge(
    config: BudgetConfig,
    *,
    host: str,
    model: str,
    prompt_tokens: int,
    max_tokens: int,
    on: date,
    hold: bool,
) -> Reservation:
    """Judge one call against the total and the held estimates, read under one lock.

    The total is read and the decision taken while :data:`_PENDING_LOCK`
    is held: a call recorded and released by another thread in between
    would otherwise drop out of both the total read before its row and
    the holds read after its release.  A release takes the same lock, and
    a call's row is written before its hold is released, so it is always
    counted at least once.
    """
    try:
        estimate = estimate_call_usd(
            host=host, model=model, prompt_tokens=prompt_tokens, max_tokens=max_tokens, on=on
        )
        _require_writable(config)
    except BudgetRefusedError as exc:
        _log.warning("budget_refused", reason=exc.reason, model=model, message=str(exc)[:300])
        raise
    with _PENDING_LOCK:
        try:
            state = budget_state(config, on=on)
        except BudgetRefusedError as exc:
            _log.warning("budget_refused", reason=exc.reason, model=model, message=str(exc)[:300])
            raise
        held = _PENDING.get(config.db_path, Decimal(0))
        if state.spent_usd + held + estimate > state.budget_usd:
            refused = True
        else:
            refused = False
            if hold:
                _PENDING[config.db_path] = held + estimate
    if refused:
        message = f"{exhausted_sentence(state)} (this call estimated at {_usd(estimate)} USD)"
        _log.warning(
            "budget_refused",
            reason=REFUSAL_BUDGET_EXHAUSTED,
            model=model,
            spent_usd=_usd(state.spent_usd),
            held_usd=_usd(held),
            budget_usd=_usd(state.budget_usd),
            window=window_label(state),
            estimate_usd=_usd(estimate),
        )
        raise BudgetExhaustedError(message, state=state)
    return Reservation(config.db_path, estimate, state, held=hold)


def admit(
    config: BudgetConfig,
    *,
    host: str,
    model: str,
    prompt_tokens: int,
    max_tokens: int,
    on: date,
) -> BudgetState:
    """Judge one metered call before it is sent, holding nothing.

    Args:
        config: The budget.
        host: The API host the call will reach.
        model: The model id as sent.
        prompt_tokens: The prompt's token count (or its estimate).
        max_tokens: The request's output cap.
        on: The UTC day of the call; it picks the window (D9).

    Returns:
        The running total before the call, when it is admitted.

    Raises:
        UnpricedModelError: The model has no price row on ``on``.
        BudgetLedgerUnwritableError: The table cannot be read.
        BudgetExhaustedError: ``spent + held + estimate > budget`` (``held``:
            the estimates of calls admitted by :func:`reserve` and not yet
            recorded); the message holds the total, the budget and the
            first day counted.
    """
    return _judge(
        config,
        host=host,
        model=model,
        prompt_tokens=prompt_tokens,
        max_tokens=max_tokens,
        on=on,
        hold=False,
    ).state


def reserve(
    config: BudgetConfig,
    *,
    host: str,
    model: str,
    prompt_tokens: int,
    max_tokens: int,
    on: date,
) -> Reservation:
    """Judge one metered call like :func:`admit` and hold its estimate until it is released.

    The caller releases the reservation once the call's real cost is
    recorded or the call failed.

    Raises:
        UnpricedModelError: The model has no price row on ``on``.
        BudgetLedgerUnwritableError: The table cannot be read.
        BudgetExhaustedError: The call would pass the budget.
    """
    return _judge(
        config,
        host=host,
        model=model,
        prompt_tokens=prompt_tokens,
        max_tokens=max_tokens,
        on=on,
        hold=True,
    )


def price_spend(
    *,
    host: str,
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int,
    on: date,
    run_id: str | None,
) -> SpendRow:
    """Price one call's real usage into the row :func:`record_spend` writes.

    Raises:
        UnpricedModelError: The model has no price row on ``on``.
    """
    provider = "gemini" if host == GEMINI_HOST else "anthropic"
    cost = price_call(
        provider,
        model,
        host=host,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read_tokens,
        cache_write_tokens=cache_write_tokens,
        on=on,
    )
    if cost.cost_usd is None or cost.price_source is None:
        raise UnpricedModelError(f"unpriced model: no price row for {model} at {host}")
    return SpendRow(
        host=host,
        model=model,
        input=input_tokens,
        output=output_tokens,
        cache_read=cache_read_tokens,
        cache_write=cache_write_tokens,
        cost_usd=cost.cost_usd,
        price_source=cost.price_source,
        day=on,
        run_id=run_id,
    )


def record_spend(config: BudgetConfig, row: SpendRow) -> BudgetState:
    """Write one metered call's row and return the new total.

    Logs ``budget_recorded``, and ``budget_warn`` the first time in the
    process the total reaches ``warn_ratio``.

    Raises:
        BudgetLedgerUnwritableError: The row could not be written.
    """
    try:
        with _engine(config.db_path).begin() as conn:
            conn.execute(
                insert(anthropic_spend).values(
                    **{**row.model_dump(), "cost_usd": float(row.cost_usd)},
                    created_at=datetime.now(UTC),
                )
            )
    except (OSError, SQLAlchemyError) as exc:
        _log.error(
            "budget_refused",
            reason=REFUSAL_LEDGER_UNWRITABLE,
            model=row.model,
            exc=type(exc).__name__,
        )
        raise BudgetLedgerUnwritableError(
            f"budget ledger unwritable at {config.db_path}: {type(exc).__name__}"
        ) from exc
    state = budget_state(config, on=row.day)
    _log.info(
        "budget_recorded",
        model=row.model,
        cost_usd=_usd(row.cost_usd),
        spent_usd=_usd(state.spent_usd),
        budget_usd=_usd(state.budget_usd),
    )
    if state.ratio >= config.warn_ratio and not _WARNED.is_set():
        _WARNED.set()
        _log.warning("budget_warn", line=render_budget_line(state, warn_ratio=config.warn_ratio))
    return state


def failed_call_is_billed(status: int | None, *, output_cap_exceeded: bool = False) -> bool:
    """Whether a sent call that failed is recorded at its upper bound (D11).

    Only an upstream 4xx answer means nothing was produced and nothing
    billed; no answer (``None``: a timeout, a dropped connection, a
    cancel), a 5xx or a reply past its cap may have produced tokens.  A
    caller that saw the stream report tokens records the call whatever
    this says.

    Args:
        status: The upstream HTTP status behind the failure, None when no
            answer came.
        output_cap_exceeded: The reply outgrew its cap (billed whatever
            its status).
    """
    return output_cap_exceeded or not (status is not None and 400 <= status < 500)


def record_upper_bound(
    config: BudgetConfig,
    *,
    host: str,
    model: str,
    prompt_tokens: int,
    max_tokens: int,
    on: date,
    run_id: str | None,
    reported_input: int = 0,
    reported_output: int = 0,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
) -> tuple[SpendRow, BudgetState]:
    """Record a sent call whose real usage is unknown at its upper bound (D11).

    The gateway walk, its budget retry and the direct route all record
    a call that ended incomplete here, so one row shape says so: the
    reported prompt count when the stream gave one (else the estimate),
    an output of ``max(reported_output, max_tokens)``, and a
    ``price_source`` ending :data:`UPPER_BOUND_NOTE`.  Logs
    ``budget_recorded_upper_bound`` once.

    Args:
        config: The budget whose table takes the row.
        host: The API host the call reached.
        model: The model id as sent.
        prompt_tokens: The prompt estimate the call was admitted on.
        max_tokens: The output cap the call was admitted on.
        on: The UTC day of the call.
        run_id: The run or dispatch id kept on the row.
        reported_input: The prompt count the stream reported, 0 when none.
        reported_output: The output count the stream reported, 0 when none.
        cache_read_tokens: The cache-read count the stream reported.
        cache_write_tokens: The cache-write count the stream reported.

    Returns:
        The row written and the new total.

    Raises:
        UnpricedModelError: The model has no price row on ``on``.
        BudgetLedgerUnwritableError: The row could not be written.
    """
    row = price_spend(
        host=host,
        model=model,
        input_tokens=reported_input or prompt_tokens,
        output_tokens=max(reported_output, max_tokens),
        cache_read_tokens=cache_read_tokens,
        cache_write_tokens=cache_write_tokens,
        on=on,
        run_id=run_id,
    )
    row = row.model_copy(update={"price_source": f"{row.price_source}; {UPPER_BOUND_NOTE}"})
    state = record_spend(config, row)
    _log.warning(
        "budget_recorded_upper_bound",
        model=model,
        cost_usd=_usd(row.cost_usd),
        run_id=run_id,
    )
    return row, state


def render_budget_line(state: BudgetState, *, warn_ratio: float = DEFAULT_WARN_RATIO) -> str:
    """``spent 41.20 / 108.00 USD, 38 %, since 2026-11-15``, prefixed ``WARN`` past ``warn_ratio``.

    Under ``monthly`` the window replaces ``since``: ``…, 38 %, window
    2026-12-01..2026-12-31 (monthly)`` (D7).
    """
    percent = int(Decimal(str(state.ratio * 100)).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    line = (
        f"spent {_usd(state.spent_usd)} / {_usd(state.budget_usd)} USD, {percent} %, "
        f"{window_label(state)}"
    )
    return f"WARN {line}" if state.ratio >= warn_ratio else line


def state_json(state: BudgetState) -> dict[str, object]:
    """The ``BudgetState`` as JSON: amounts as two-decimal strings, the dates in ISO form."""
    return {
        "spent_usd": _usd(state.spent_usd),
        "budget_usd": _usd(state.budget_usd),
        "since": state.since.isoformat(),
        "ratio": round(state.ratio, 4),
        "period": state.period,
        "until": state.until.isoformat() if state.until is not None else None,
    }


def state_from_json(data: dict[str, Any]) -> BudgetState:
    """Read back :func:`state_json` (the gateway sends it to the review process).

    A document without ``period`` (a gateway older than D9) reads as ``since``.
    """
    until = data.get("until")
    return BudgetState(
        spent_usd=Decimal(str(data["spent_usd"])),
        budget_usd=Decimal(str(data["budget_usd"])),
        since=date.fromisoformat(str(data["since"])),
        ratio=float(data["ratio"]),
        period=data.get("period") or "since",
        until=date.fromisoformat(str(until)) if until else None,
    )


def recent_spend(
    config: BudgetConfig, *, limit: int = 10, on: date | None = None
) -> list[SpendRow]:
    """Return the last ``limit`` metered calls of the window holding ``on``, newest first.

    Args:
        config: The budget.
        limit: The number of calls returned at most.
        on: The UTC day whose window is read; today (UTC) when None.

    Raises:
        BudgetLedgerUnwritableError: The table cannot be read.
    """
    if not config.db_path.exists():
        return []
    first, last = budget_window(config, on or datetime.now(UTC).date())
    try:
        with _engine(config.db_path).connect() as conn:
            rows = conn.execute(
                select(anthropic_spend)
                .where(_in_window(first, last))
                .order_by(anthropic_spend.c.id.desc())
                .limit(limit)
            ).mappings()
            found = [
                SpendRow.model_validate({**dict(row), "cost_usd": Decimal(str(row["cost_usd"]))})
                for row in rows
            ]
    except (OSError, SQLAlchemyError) as exc:
        raise BudgetLedgerUnwritableError(
            f"budget ledger unreadable at {config.db_path}: {type(exc).__name__}"
        ) from exc
    return found


def day_spend(config: BudgetConfig, day: date) -> Decimal:
    """Return the metered spend of one day.

    Raises:
        BudgetLedgerUnwritableError: The table cannot be read.
    """
    if not config.db_path.exists():
        return Decimal(0)
    try:
        with _engine(config.db_path).connect() as conn:
            spent = conn.execute(
                select(func.coalesce(func.sum(anthropic_spend.c.cost_usd), 0)).where(
                    anthropic_spend.c.day == day
                )
            ).scalar()
    except (OSError, SQLAlchemyError) as exc:
        raise BudgetLedgerUnwritableError(
            f"budget ledger unreadable at {config.db_path}: {type(exc).__name__}"
        ) from exc
    return Decimal(str(spent or 0))


def key_kind(key: str) -> KeyKind:
    """Classify an Anthropic key by its prefix without ever returning a character of it."""
    if key.startswith(USER_KEY_PREFIX):
        return "user"
    if key.startswith(WORKSPACE_KEY_PREFIX):
        return "workspace"
    return "unknown"


__all__ = [
    "BUDGET_REFUSALS",
    "ESTIMATOR_NAME",
    "METERED_HOSTS",
    "METERED_PROVIDERS",
    "REFUSAL_BUDGET_EXHAUSTED",
    "REFUSAL_ERRORS",
    "REFUSAL_LEDGER_UNWRITABLE",
    "REFUSAL_UNPRICED_MODEL",
    "UPPER_BOUND_NOTE",
    "USER_KEY_WARNING",
    "WORKSPACE_HEADER",
    "WORKSPACE_ID_VAR",
    "BudgetConfig",
    "BudgetExhaustedError",
    "BudgetLedgerUnwritableError",
    "BudgetRefusedError",
    "BudgetState",
    "Reservation",
    "SpendRow",
    "UnpricedModelError",
    "admit",
    "anthropic_spend",
    "budget_state",
    "day_spend",
    "estimate_call_usd",
    "estimate_prompt_tokens",
    "exhausted_sentence",
    "failed_call_is_billed",
    "fallback_sentence",
    "is_metered_provider",
    "key_kind",
    "load_budget_config",
    "price_spend",
    "recent_spend",
    "record_spend",
    "record_upper_bound",
    "refusal_head",
    "refused_sentence",
    "render_budget_line",
    "request_max_tokens",
    "request_prompt_tokens",
    "reserve",
    "reset_budget_process_state",
    "state_from_json",
    "state_json",
]
