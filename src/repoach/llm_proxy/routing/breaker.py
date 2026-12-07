"""In-process health breaker for the failover chain.

Closes the open health loop: a provider/model that fails at dispatch
(transport error, 410, timeout, empty completion) is tripped here, and
the router filters it out of subsequent chains until a short TTL lapses.
A dead or cold model therefore stops being re-tried at the chain head on
every request — the original diagnosis of the routing redesign — while a
recovered one re-enters automatically once its cool-down expires.

The breaker is a process-level singleton (:func:`get_breaker`) so its
state survives across requests; ``time.monotonic`` timestamps are passed
in by the caller, keeping the state itself clock-free and testable.

SP-BREAKER-SLOW-STRIKE extends this module's judgment of what counts as
a fault: chronic slowness on a content-bearing completion is ALSO a
strike here, and that is a deliberate divergence from the offline-probe
doctrine ("slowness is not a fault",
``src/repoach/llm_proxy/providers/attribution.py``). An offline probe
assesses a model's capability in isolation — a slow-but-content-bearing
response there is still healthy evidence, because nobody is waiting on
the wire. Live dispatch through this breaker protects a caller who IS
waiting: a completion that is both past the latency gate and thin in
tokens-per-second (:func:`repoach.llm_proxy.routing.slow_policy.
is_slow_completion`) is a caller-facing failure mode, not capability
evidence, so :meth:`BreakerState.record_success` folds it into a
dedicated k-of-n slow-success window and :meth:`BreakerState.trip_slow`
can bench the ref for ``breaker_slow_ttl_s`` — bypassing the hard-failure
escalation path entirely, since a slow success is not the same fault
class as a transport error, a 5xx, or an empty completion.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

from repoach.llm_proxy.routing.refs import ModelRef

TERMINAL_REASONS: frozenset[str] = frozenset({"provider_410"})
"""Failover reasons that signal a permanent upstream death, not a flap.

Kept deliberately tight: only HTTP ``410 Gone`` — the NIM end-of-life
signal (a retired model id, as ``meta/llama-3.1-405b`` was) — earns the
long cool-down. A timeout, a 5xx, a rate-limit or an empty completion are
all recoverable and must keep the short transient TTL so a momentarily
cold model is re-probed soon.
"""

QUARANTINE_REASONS: frozenset[str] = frozenset(
    {
        "auth_failed",
        "provider_401",
        "provider_402",
        "provider_403",
        "provider_404",
    }
)
"""Failover reasons that signal a permanent config/account fault.

An auth failure, a 401 (bad key), a 402 (no credits), a 403 (forbidden),
or a 404 (bad model id) will not self-heal — the operator must fund the
account, rotate the key, or fix the model id.  These earn the quarantine
TTL on the first occurrence so dispatch stops paying the round-trip every
transient window.
"""

SUBSCRIPTION_EXHAUSTED = "subscription_exhausted"
"""The failover reason of the ``claude`` CLI's usage-limit answer (SP-SUBSCRIPTION-LIMIT-IS-NAMED).

Also the ``AgentError`` code and the SSE error type a chain lost to it
ends with; :mod:`repoach.llm_proxy.providers.claude_code.usage_limit`
recognises the answer.
"""

SUBSCRIPTION_REASONS: frozenset[str] = frozenset({SUBSCRIPTION_EXHAUSTED})
"""Failover reasons that hold a provider until a time its own answer named.

``subscription_exhausted``: the ``claude`` CLI said the subscription's
usage window ran out (SP-SUBSCRIPTION-LIMIT-IS-NAMED). The hold lasts
until the reset the answer named (else a default), is never escalated to
the quarantine TTL and never counts as a strike: the window resets on
its own, at a known time.
"""


def wall_now() -> datetime:
    """Return the wall-clock time a subscription hold is named in, timezone-aware.

    The breaker itself counts in ``time.monotonic``; a hold's sentence and
    its ``/health`` line name a wall-clock time. Every reader of that time
    calls this module attribute, so a test pins it in one place.
    """
    return datetime.now().astimezone()


def wall_clock(moment: datetime) -> str:
    """Return ``moment`` as ``15:00 CET``, in its own zone, to the nearest minute.

    Rounded, not truncated: a hold read back from the breaker a few
    milliseconds after it was set still names the minute the answer did.
    """
    rounded = (moment + timedelta(seconds=30)).replace(second=0, microsecond=0)
    return rounded.strftime("%H:%M %Z").strip()


def status_line(provider: str, until: datetime) -> str:
    """Return the ``chain-status`` and ``/health`` line: ``claude_code: subscription_exhausted until 15:00 CET``."""
    return f"{provider}: {SUBSCRIPTION_EXHAUSTED} until {wall_clock(until)}"


def hold_statuses(
    entries: Iterable[tuple[str, str, float]], *, now: datetime | None = None
) -> list[dict[str, str]]:
    """Return one hold per provider held for :data:`SUBSCRIPTION_EXHAUSTED`, as ``/health`` lists it.

    Each hold is ``{"provider", "reason", "until", "line"}``: ``until`` is
    ISO 8601, ``line`` is :func:`status_line`.

    Args:
        entries: ``(ref, reason, ttl_remaining_s)`` of each tripped ref, as
            ``/health`` lists them.
        now: The current time, timezone-aware; the breaker's wall clock
            when omitted. A hold lifts at ``now`` plus the longest
            remaining hold of the provider's refs.
    """
    moment = now or wall_now()
    longest: dict[str, float] = {}
    for ref, reason, ttl_remaining_s in entries:
        if reason != SUBSCRIPTION_EXHAUSTED:
            continue
        provider = ref.split("/", 1)[0]
        longest[provider] = max(longest.get(provider, 0.0), float(ttl_remaining_s))
    holds: list[dict[str, str]] = []
    for provider, seconds in sorted(longest.items()):
        until = moment + timedelta(seconds=seconds)
        holds.append(
            {
                "provider": provider,
                "reason": SUBSCRIPTION_EXHAUSTED,
                "until": until.isoformat(),
                "line": status_line(provider, until),
            }
        )
    return holds


ACCOUNT_FAULT_REASONS: frozenset[str] = frozenset(
    {"auth_failed", "provider_401", "provider_402", "provider_403", *SUBSCRIPTION_REASONS}
)
"""Quarantine reasons that are account-class faults, not per-model.

When one ref of a provider earns an account-class reason (e.g. a 402
because the account has no credits), every other ref of the same
provider will fail the same way.  ``provider_404`` is deliberately
excluded — a missing model id is a per-model property, not an account
property, and must stay per-ref.  ``subscription_exhausted`` is an
account property too, held with its own TTL (:data:`SUBSCRIPTION_REASONS`).
"""


@dataclass(frozen=True, slots=True)
class BreakerEntry:
    """A read-only snapshot entry for a currently-down model ref."""

    ref: ModelRef
    reason: str
    ttl_remaining_s: float
    consecutive_failures: int


def ttl_for_reason(
    reason: str,
    *,
    default_ttl_s: float,
    terminal_ttl_s: float,
    quarantine_ttl_s: float | None = None,
    subscription_ttl_s: float | None = None,
) -> float:
    """Pick a breaker cool-down from the failover reason.

    Args:
        reason: The failover reason string emitted by
            ``_classify_failover_reason`` (e.g. ``provider_410``,
            ``timeout``, ``empty_completion``).
        default_ttl_s: Cool-down for a transient fault.
        terminal_ttl_s: Cool-down for a permanent (EOL) fault.
        quarantine_ttl_s: Cool-down for a permanent-config fault
            (auth, 401/402/403/404).  When ``None`` (backward-compatible
            default) quarantine-class reasons fall back to
            ``default_ttl_s`` so existing callers stay green.
        subscription_ttl_s: The hold a subscription-class reason
            (:data:`SUBSCRIPTION_REASONS`) earns: the ``ttl_s`` its error
            parsed. ``None`` falls back to ``default_ttl_s``.

    Returns:
        ``terminal_ttl_s`` when ``reason`` is a terminal death,
        ``quarantine_ttl_s`` when it is a quarantine-class reason
        (or ``default_ttl_s`` when ``quarantine_ttl_s`` is ``None``),
        otherwise ``default_ttl_s``. Pure and total — no clock, no I/O.
    """
    if reason in TERMINAL_REASONS:
        return terminal_ttl_s
    if reason in SUBSCRIPTION_REASONS:
        return subscription_ttl_s if subscription_ttl_s is not None else default_ttl_s
    if reason in QUARANTINE_REASONS:
        return quarantine_ttl_s if quarantine_ttl_s is not None else default_ttl_s
    return default_ttl_s


def escalated_ttl(
    consecutive_failures: int,
    *,
    base_ttl_s: float,
    quarantine_ttl_s: float,
    threshold: int,
) -> float:
    """Escalate to the quarantine TTL when consecutive failures reach the threshold.

    Pure policy — no clock, no I/O.  Returns the larger of ``base_ttl_s``
    and ``quarantine_ttl_s`` when ``consecutive_failures >= threshold``,
    otherwise ``base_ttl_s`` unchanged.

    Args:
        consecutive_failures: The ref's current consecutive-failure count
            (as returned by :meth:`BreakerState.trip`).
        base_ttl_s: The TTL that would apply without escalation.
        quarantine_ttl_s: The long quarantine cool-down.
        threshold: How many consecutive failures trigger escalation.

    Returns:
        The effective TTL after applying escalation policy.
    """
    if consecutive_failures >= threshold:
        return max(base_ttl_s, quarantine_ttl_s)
    return base_ttl_s


class BreakerState:
    """Tracks which model references are currently tripped (down)."""

    def __init__(self) -> None:
        self._down_until: dict[ModelRef, float] = {}
        self._down_reason: dict[ModelRef, str] = {}
        self._consecutive_failures: dict[ModelRef, int] = {}
        self._slow_history: dict[ModelRef, list[bool]] = {}

    def trip(self, ref: ModelRef, *, now: float, ttl_s: float, reason: str = "") -> int:
        """Mark ``ref`` down until ``now + ttl_s`` and record the reason.

        Extends an existing trip but never shortens it, so a repeated
        failure cannot accidentally bring a model back early.
        Increments and returns the ref's consecutive-failure count.

        Args:
            ref: The provider/model reference to trip.
            now: ``time.monotonic`` timestamp.
            ttl_s: Cool-down window in seconds.
            reason: The failover reason string (stored for snapshot).

        Returns:
            The ref's consecutive-failure count AFTER this trip.
        """
        until = now + ttl_s
        current = self._down_until.get(ref)
        if current is None or until > current:
            self._down_until[ref] = until
        self._down_reason[ref] = reason
        count = self._consecutive_failures.get(ref, 0) + 1
        self._consecutive_failures[ref] = count
        return count

    def trip_escalating(
        self,
        ref: ModelRef,
        *,
        now: float,
        base_ttl_s: float,
        quarantine_ttl_s: float,
        threshold: int,
        reason: str = "",
    ) -> int:
        """Atomically compute the escalated TTL and trip ``ref`` with it.

        Replaces the caller-side peek-then-trip pattern (audit 2026-07-13
        M21): a caller used to read ``_consecutive_failures`` directly,
        compute the escalated TTL via :func:`escalated_ttl`, and only
        then call :meth:`trip` — two separate breaker interactions with
        no way to guarantee nothing observes the ref between them. This
        method folds both steps into one call: the ref's current count
        and the trip that increments it happen inside a single,
        non-yielding method body, so no caller can read the
        intermediate (pre-trip) state, and the private
        ``_consecutive_failures`` mapping never has to leave the
        breaker.

        Args:
            ref: The provider/model reference to trip.
            now: ``time.monotonic`` timestamp.
            base_ttl_s: The TTL that would apply without escalation
                (typically :func:`ttl_for_reason`'s result).
            quarantine_ttl_s: The long quarantine cool-down applied once
                ``threshold`` consecutive failures is reached.
            threshold: How many consecutive failures trigger escalation.
            reason: The failover reason string (stored for snapshot).

        Returns:
            The ref's consecutive-failure count AFTER this trip.
        """
        would_be_count = self._consecutive_failures.get(ref, 0) + 1
        effective_ttl = escalated_ttl(
            would_be_count,
            base_ttl_s=base_ttl_s,
            quarantine_ttl_s=quarantine_ttl_s,
            threshold=threshold,
        )
        return self.trip(ref, now=now, ttl_s=effective_ttl, reason=reason)

    def trip_provider(
        self,
        provider_id: str,
        refs: Iterable[ModelRef],
        *,
        now: float,
        ttl_s: float,
        reason: str,
    ) -> None:
        """Bench every ref in ``refs`` whose provider matches ``provider_id``.

        Delegates to :meth:`trip` for each matching ref, reusing its
        extend-never-shorten semantics (idempotent on re-bench).  Non-
        matching refs are silently skipped so callers can pass the full
        set of resolved-chain refs without pre-filtering.

        Args:
            provider_id: The provider whose refs should all be benched
                (e.g. ``"open_router"``).
            refs: The set of refs to scan — typically every ref present
                in the resolved chains for the current call.
            now: ``time.monotonic`` timestamp.
            ttl_s: Cool-down window in seconds.
            reason: The failover reason string (stored for snapshot on
                every benched ref).
        """
        for ref in refs:
            if ref.provider_id == provider_id:
                self.trip(ref, now=now, ttl_s=ttl_s, reason=reason)

    def hold(self, ref: ModelRef, *, now: float, ttl_s: float, reason: str) -> None:
        """Hold ``ref`` until ``now + ttl_s`` without counting a strike.

        A subscription-class hold (:data:`SUBSCRIPTION_REASONS`) is not a
        fault of the ref: the consecutive-failure count is left as it is,
        so no number of holds escalates to the quarantine TTL. Extends an
        existing trip but never shortens it, like :meth:`trip`; a trip that
        already lasts longer keeps its own reason, so a ref quarantined
        for six hours is never shown as held until an earlier time.

        Args:
            ref: The provider/model reference to hold.
            now: ``time.monotonic`` timestamp.
            ttl_s: Seconds until the hold lifts.
            reason: The stored reason string.
        """
        until = now + ttl_s
        current = self._down_until.get(ref)
        if current is not None and current >= until:
            return
        self._down_until[ref] = until
        self._down_reason[ref] = reason

    def reason_of(self, ref: ModelRef, now: float) -> str | None:
        """Return the reason ``ref`` is down for at ``now``, None when it is not down."""
        if not self.is_down(ref, now):
            return None
        return self._down_reason.get(ref, "")

    def recover(self, ref: ModelRef) -> None:
        """Clear ``ref`` immediately — it just served real content.

        Resets the trip, the stored reason, the consecutive-failure
        counter, and the slow-success history so a subsequent failure
        starts a fresh count.
        """
        self._down_until.pop(ref, None)
        self._down_reason.pop(ref, None)
        self._consecutive_failures.pop(ref, None)
        self._slow_history.pop(ref, None)

    def is_down(self, ref: ModelRef, now: float) -> bool:
        """Return whether ``ref`` is tripped at ``now``."""
        until = self._down_until.get(ref)
        return until is not None and until > now

    def down_refs(self, now: float) -> frozenset[ModelRef]:
        """Return the currently-down refs, pruning any whose TTL lapsed.

        Prunes the trip window (``_down_until``) and the stored reason
        (``_down_reason``) for every lapsed ref, but deliberately
        preserves the consecutive-failure counter (``_consecutive_failures``)
        across TTL lapses.  Spec G2 requires the counter to survive
        TTL expiry and reset only on a successful completion
        (:meth:`recover`) or an explicit :meth:`clear` — otherwise a
        permanently-dead hop that fails once per TTL window would never
        accumulate enough strikes to trigger quarantine escalation.
        """
        live = {ref: until for ref, until in self._down_until.items() if until > now}
        expired = self._down_until.keys() - live.keys()
        self._down_until = live
        for ref in expired:
            self._down_reason.pop(ref, None)
        return frozenset(self._down_until)

    def record_success(self, ref: ModelRef, slow: bool, *, k: int, n: int) -> bool:
        """Record a slow/fast outcome for ``ref`` and evaluate k-of-n.

        Appends ``slow`` to the ref's rolling window, truncates to the
        last ``n`` entries, and returns ``True`` when at least ``k`` of
        the last ``n`` recorded successes are slow.

        Args:
            ref: The provider/model reference.
            slow: ``True`` when this completion was slow.
            k: How many slow outcomes among the last ``n`` trigger.
            n: The window size.

        Returns:
            ``True`` when the ref has ≥ ``k`` slow among its last ``n``
            recorded successes.
        """
        history = self._slow_history.setdefault(ref, [])
        history.append(slow)
        if len(history) > n:
            self._slow_history[ref] = history[-n:]
        window = self._slow_history[ref]
        return sum(1 for v in window if v) >= k

    def restore(
        self,
        ref: ModelRef,
        *,
        now: float,
        ttl_s: float,
        reason: str,
        consecutive_failures: int,
        slow_history: list[bool],
    ) -> None:
        """Rehydrate a persisted trip verbatim (SP-PROXY-STATE-PERSIST).

        Sets ``_down_until``, ``_down_reason``, ``_consecutive_failures``,
        and ``_slow_history`` for ``ref`` to the given values exactly —
        never incrementing the failure count and never appending to the
        slow-history window, unlike :meth:`trip`. ``_down_until`` still
        extends-never-shortens an already-live in-process trip exactly
        like :meth:`trip` does, so a rehydration racing a live request
        can never shorten a fresher trip.

        Args:
            ref: The provider/model reference being restored.
            now: ``time.monotonic`` timestamp the caller projected the
                persisted wall-clock expiry onto.
            ttl_s: The remaining cool-down window in seconds.
            reason: The stored reason string, set verbatim.
            consecutive_failures: The stored failure count, set verbatim.
            slow_history: The stored slow-success window, set verbatim.
        """
        until = now + ttl_s
        current = self._down_until.get(ref)
        if current is None or until > current:
            self._down_until[ref] = until
        self._down_reason[ref] = reason
        self._consecutive_failures[ref] = consecutive_failures
        self._slow_history[ref] = list(slow_history)

    def trip_slow(
        self,
        ref: ModelRef,
        *,
        now: float,
        ttl_s: float,
        reason: str = "slow_completion",
    ) -> None:
        """Trip ``ref`` for chronic slowness without touching hard-failure counters.

        Sets the trip window and reason for ``ref`` directly, bypassing
        the consecutive-failure escalation path so a slow strike does not
        count toward quarantine escalation.

        Args:
            ref: The provider/model reference to trip.
            now: ``time.monotonic`` timestamp.
            ttl_s: Cool-down window in seconds.
            reason: The stored reason string (default ``slow_completion``).
        """
        until = now + ttl_s
        current = self._down_until.get(ref)
        if current is None or until > current:
            self._down_until[ref] = until
        self._down_reason[ref] = reason

    def snapshot(self, now: float) -> list[BreakerEntry]:
        """Return a read-only list of entries for each currently-down ref.

        Args:
            now: ``time.monotonic`` timestamp for computing remaining TTL.

        Returns:
            A list of :class:`BreakerEntry` — one per ref whose TTL has
            not yet lapsed at ``now``.
        """
        entries: list[BreakerEntry] = []
        for ref, until in self._down_until.items():
            if until > now:
                entries.append(
                    BreakerEntry(
                        ref=ref,
                        reason=self._down_reason.get(ref, ""),
                        ttl_remaining_s=until - now,
                        consecutive_failures=self._consecutive_failures.get(ref, 0),
                    )
                )
        return entries

    def clear(self) -> None:
        """Drop all trips (used for test hermeticity)."""
        self._down_until.clear()
        self._down_reason.clear()
        self._consecutive_failures.clear()
        self._slow_history.clear()


_BREAKER = BreakerState()


def get_breaker() -> BreakerState:
    """Return the process-level breaker singleton."""
    return _BREAKER


def reset_breaker() -> None:
    """Clear the singleton's state — the unit suite resets per test."""
    _BREAKER.clear()
