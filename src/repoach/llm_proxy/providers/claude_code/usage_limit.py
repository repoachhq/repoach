"""The ``claude`` CLI's usage-limit answer, recognised and timed (SP-SUBSCRIPTION-LIMIT-IS-NAMED).

When a plan limit of the Claude subscription behind the CLI is reached,
``claude -p`` ends the turn on an API error whose ``api_error`` is
``usage_limit_reached`` and whose text names the limit and its reset,
``You've hit your 5-hour limit · resets 1:50pm (Europe/Paris)``. The
gateway read it as a generic ``provider_error``, struck each
``claude_code`` ref three times and quarantined them for six hours
(2026-11-15). This module is the one place that knows the answer's
shape: :func:`parse_usage_limit` turns it into a :class:`UsageLimit`
whose ``ttl_s`` is the time the CLI says is left, the configured default
hold when it names none, never more than :data:`MAX_HOLD_S`.

Measured in the CLI 2.1.321 binary and in its transcripts of the
gateway's own runs (``tests/fixtures/claude_code/usage_limit.json``): the
error class ``rate_limit`` is shared with temporary throttles, capacity
switch-offs, organisation policies and 429s on an API key, so only
``api_error == "usage_limit_reached"`` names the subscription's limit.
It carries ``api_error_params.rate_limit_info.resetsAt`` (epoch seconds)
on the assistant message; the result object ``--output-format json``
prints carries ``api_error`` and ``api_error_status`` but no params, so
there the reset comes from the text.
"""

from __future__ import annotations

import calendar
import re
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone, tzinfo
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from loguru import logger
from pydantic import BaseModel

from repoach.core.paths import project_root
from repoach.llm_proxy.routing import breaker
from repoach.llm_proxy.routing.breaker import SUBSCRIPTION_EXHAUSTED, wall_clock
from repoach.project.config import (
    SUBSCRIPTION_HOLD_DEFAULT_S,
    SUBSCRIPTION_HOLD_MAX_S,
    load_project_config,
)

DEFAULT_HOLD_S = float(SUBSCRIPTION_HOLD_DEFAULT_S)
"""Seconds a provider is held when the CLI names no usable reset time (owner decision Q1, 2026-11-15).

``[provider].subscription_hold_s`` of ``repoach.toml`` replaces it
(:func:`configured_default_hold_s`)."""

MAX_HOLD_S = float(SUBSCRIPTION_HOLD_MAX_S)
"""The longest hold: the shortest plan window is five hours, so no hold is longer."""

RESET_SKEW_S = 900.0
"""How far past ``now`` a named clock time may lie and still be read as today's.

The CLI names a reset that is ahead of it when it answers; a clock time
behind the reader by no more than this is clock skew or the minute the
CLI rounded to, and earns the default hold. Further behind, the time is
tomorrow's (``resets 5am`` read at 6am)."""

USAGE_LIMIT_API_ERROR = "usage_limit_reached"
"""The ``api_error`` of the CLI's usage-limit answer (CLI 2.1.302 to 2.1.321, measured)."""

PLAN_LIMIT_NAMES: tuple[str, ...] = ("5-hour", "weekly", "Opus", "Sonnet", "Fable")
"""The plan limits the CLI names in the answer's first words (its ``rateLimitType`` labels)."""

_LIMIT_TEXT = re.compile(
    r"\AYou(?:'|’)ve (?:hit|reached) your (?:"
    + "|".join(re.escape(name) for name in PLAN_LIMIT_NAMES)
    + r") limit\b",
    re.IGNORECASE,
)
_RESETS = re.compile(
    r"\bresets\s+(?P<when>[^·∙•\n()|]*?\d[^·∙•\n()|]*?)"
    r"\s*(?:\((?P<tz>[A-Za-z_]+(?:/[A-Za-z0-9_+\-]+)*)\))?\s*(?:[.·∙•]|$)",
    re.IGNORECASE,
)
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_DATE = re.compile(
    r"\b(?P<mon>jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(?P<day>\d{1,2})\b",
    re.IGNORECASE,
)
_CLOCK = re.compile(
    r"\b(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>[ap])\.?m\b\.?"
    r"|\b(?P<h24>\d{1,2}):(?P<m24>\d{2})\b",
    re.IGNORECASE,
)
_ABBREVIATION = re.compile(r"\A\s*(?P<abbr>[A-Z]{3,4})\b")
ZONE_ABBREVIATIONS: dict[str, int] = {
    "UTC": 0,
    "GMT": 0,
    "WET": 0,
    "WEST": 1,
    "CET": 1,
    "CEST": 2,
    "EET": 2,
    "EEST": 3,
    "EST": -5,
    "EDT": -4,
    "CST": -6,
    "CDT": -5,
    "MST": -7,
    "MDT": -6,
    "PST": -8,
    "PDT": -7,
}
"""Hour offsets of the zone abbreviations a clock time may carry (``15:00 CET``, as :func:`~repoach.llm_proxy.routing.breaker.wall_clock` writes it)."""


class UsageLimit(BaseModel):
    """A recognised usage-limit answer and how long it holds the provider.

    Attributes:
        reason: Always :data:`SUBSCRIPTION_EXHAUSTED`.
        resets_at: The reset time the answer named, None when it named none.
        ttl_s: Seconds to hold the provider: until ``resets_at``, else the
            default hold, never more than :data:`MAX_HOLD_S`.
        until: ``now + ttl_s``, the moment the first request is let through.
        defaulted: True when the answer named no usable time: none, or
            one already past.
        capped: True when ``resets_at`` lay past :data:`MAX_HOLD_S`.
        message: The CLI's own sentence.
    """

    reason: Literal["subscription_exhausted"] = SUBSCRIPTION_EXHAUSTED
    resets_at: datetime | None
    ttl_s: float
    until: datetime
    defaulted: bool
    capped: bool
    message: str


def answer_text(payload: Mapping[str, Any]) -> str:
    """Return the CLI's sentence: ``result`` (the result object), else ``text``, else empty."""
    return str(payload.get("result") or payload.get("text") or "")


def is_usage_limit(payload: Mapping[str, Any]) -> bool:
    """Return True when ``payload`` is the CLI's usage-limit answer.

    ``api_error == "usage_limit_reached"`` decides when the CLI sets an
    ``api_error``; any other value is another answer, whatever its text
    says. Only an answer without ``api_error`` (a CLI older than the
    field) falls back to its first words, ``You've hit your 5-hour
    limit`` / ``You've reached your Fable limit`` (:data:`PLAN_LIMIT_NAMES`).

    Args:
        payload: The CLI's JSON result object, or an assistant message
            under its SDK wire names.
    """
    api_error = payload.get("api_error")
    if api_error is not None:
        return api_error == USAGE_LIMIT_API_ERROR
    return _LIMIT_TEXT.match(answer_text(payload).strip()) is not None


def _zone(name: str | None, now: datetime) -> tzinfo | None:
    """Return the IANA zone the CLI named, the zone of ``now`` when it named none, else None.

    None means the CLI named a zone this host does not know: a clock time
    in it cannot be placed, so it is not guessed in another zone.
    """
    if name:
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            logger.warning("usage_limit_zone_unknown", zone=name, error=str(exc))
            return None
    return now.tzinfo


def _abbreviated_zone(after_clock: str) -> tzinfo | None:
    """Return the fixed zone of an abbreviation right after the clock (``15:00 CET``), else None."""
    match = _ABBREVIATION.match(after_clock)
    if match is None or match.group("abbr") not in ZONE_ABBREVIATIONS:
        return None
    abbr = match.group("abbr")
    return timezone(timedelta(hours=ZONE_ABBREVIATIONS[abbr]), abbr)


def _absolute(when: str, zone_name: str | None, now: datetime) -> datetime | None:
    """Return the moment ``when`` (``3pm``, ``15:00 CET``, ``Oct 9, 5pm``) names, near ``now``.

    A clock time without a date that lies behind ``now`` by at most
    :data:`RESET_SKEW_S` is returned as it is, in the past, so the caller
    gives it the default hold; further behind, it is tomorrow's.
    """
    date_match = _DATE.search(when)
    rest = when[date_match.end() :] if date_match else when
    clock_match = _CLOCK.search(rest)
    if clock_match is None:
        return None
    if clock_match.group("h24") is not None:
        hour, minute = int(clock_match.group("h24")), int(clock_match.group("m24"))
    else:
        hour, minute = int(clock_match.group("h")) % 12, int(clock_match.group("m") or 0)
        if clock_match.group("ap").lower() == "p":
            hour += 12
    if hour > 23 or minute > 59:
        return None
    zone = _abbreviated_zone(rest[clock_match.end() :]) or _zone(zone_name, now)
    if zone is None:
        return None
    local_now = now.astimezone(zone)
    candidate = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if date_match is not None:
        month = _MONTHS.index(date_match.group("mon").lower()[:3]) + 1
        day = int(date_match.group("day"))
        if not 1 <= day <= calendar.monthrange(candidate.year, month)[1]:
            return None
        candidate = candidate.replace(month=month, day=day)
        if candidate <= local_now:
            if day > calendar.monthrange(candidate.year + 1, month)[1]:
                return None
            candidate = candidate.replace(year=candidate.year + 1)
    elif (local_now - candidate).total_seconds() > RESET_SKEW_S:
        candidate += timedelta(days=1)
    return candidate


def reset_time(payload: Mapping[str, Any], *, now: datetime) -> datetime | None:
    """Return the reset time ``payload`` names, None when it names none.

    ``api_error_params.rate_limit_info.resetsAt`` (epoch seconds) when the
    answer carries it, read in the zone the text names; else the text's
    ``resets <time> (<IANA zone>)``, with an optional date (``resets Oct
    25, 5am``) or a zone abbreviation (``resets 15:00 CET``). A clock time
    without a zone is read in the zone of ``now``.

    Args:
        payload: The CLI's answer.
        now: The current time, timezone-aware.
    """
    text = answer_text(payload)
    match = _RESETS.search(text)
    params = payload.get("api_error_params")
    info = params.get("rate_limit_info") if isinstance(params, Mapping) else None
    resets_at = info.get("resetsAt") if isinstance(info, Mapping) else None
    if isinstance(resets_at, (int, float)) and not isinstance(resets_at, bool):
        zone = _zone(match.group("tz") if match else None, now) or now.tzinfo
        return datetime.fromtimestamp(float(resets_at), tz=zone)
    if match is None:
        return None
    return _absolute(match.group("when"), match.group("tz"), now)


@lru_cache(maxsize=8)
def _hold_s_of(root: Path) -> float:
    """Return ``[provider].subscription_hold_s`` of ``<root>/repoach.toml``, read once per root."""
    return float(load_project_config(root).provider.subscription_hold_s)


def configured_default_hold_s(root: Path | None = None) -> float:
    """Return ``[provider].subscription_hold_s`` of ``repoach.toml``, the hold an answer without a time earns.

    :data:`DEFAULT_HOLD_S` when the file does not set it or does not exist.

    Args:
        root: The project root; the current one when omitted.

    Raises:
        ConfigError: ``repoach.toml`` is invalid.
    """
    return _hold_s_of((root or project_root()).resolve())


def parse_usage_limit(
    payload: Mapping[str, Any],
    *,
    now: datetime | None = None,
    default_hold_s: float | None = None,
) -> UsageLimit | None:
    """Return the usage limit ``payload`` carries, None when it is another answer.

    Args:
        payload: The CLI's answer.
        now: The current time, timezone-aware, the hold is counted from;
            the breaker's wall clock when omitted.
        default_hold_s: The hold of an answer without a usable time;
            :func:`configured_default_hold_s` when omitted.

    Returns:
        A :class:`UsageLimit` whose ``ttl_s`` runs to the named reset
        time; the default hold when the answer names none or one at or
        before ``now`` (a clock time up to :data:`RESET_SKEW_S` behind,
        or a past epoch), capped at :data:`MAX_HOLD_S`.
    """
    if not is_usage_limit(payload):
        return None
    if now is None:
        now = breaker.wall_now()
    if default_hold_s is None:
        default_hold_s = configured_default_hold_s()
    resets_at = reset_time(payload, now=now)
    remaining = (resets_at - now).total_seconds() if resets_at is not None else 0.0
    defaulted = remaining <= 0
    ttl_s = default_hold_s if defaulted else remaining
    capped = ttl_s > MAX_HOLD_S
    ttl_s = min(ttl_s, MAX_HOLD_S)
    return UsageLimit(
        resets_at=resets_at,
        ttl_s=ttl_s,
        until=now + timedelta(seconds=ttl_s),
        defaulted=defaulted,
        capped=capped,
        message=answer_text(payload),
    )


def until_phrase(limit: UsageLimit) -> str:
    """Return when ``limit``'s hold lifts, as the D4 sentence names it.

    ``until 15:00 CET (the CLI's own answer)``; ``until about 13:32 CET
    (default; the CLI named no time)`` when the answer named none; ``…
    (default; the CLI named 13:00 CET, already past)`` when it named a
    past time; the cap and the named time when the named time lay past it.
    """
    if limit.defaulted and limit.resets_at is None:
        return f"until about {wall_clock(limit.until)} (default; the CLI named no time)"
    if limit.defaulted and limit.resets_at is not None:
        return (
            f"until about {wall_clock(limit.until)} "
            f"(default; the CLI named {wall_clock(limit.resets_at)}, already past)"
        )
    if limit.capped and limit.resets_at is not None:
        return (
            f"until {wall_clock(limit.until)} (capped at {MAX_HOLD_S / 3600:.0f} h; "
            f"the CLI named {limit.resets_at.strftime('%Y-%m-%d')} {wall_clock(limit.resets_at)})"
        )
    return f"until {wall_clock(limit.until)} (the CLI's own answer)"


def hold_sentence(limit: UsageLimit, *, provider: str = "claude_code", tail: str) -> str:
    """Return the sentence a review that lost its last hop to ``limit`` ends with.

    ``subscription exhausted on claude_code until 15:00 CET (the CLI's own
    answer); <tail>`` (:func:`until_phrase`).

    Args:
        limit: The recognised usage limit.
        provider: The provider the limit holds.
        tail: What the reader can act on (``no metered hop configured``).
    """
    return f"subscription exhausted on {provider} {until_phrase(limit)}; {tail}"


__all__ = [
    "DEFAULT_HOLD_S",
    "MAX_HOLD_S",
    "PLAN_LIMIT_NAMES",
    "RESET_SKEW_S",
    "SUBSCRIPTION_EXHAUSTED",
    "USAGE_LIMIT_API_ERROR",
    "ZONE_ABBREVIATIONS",
    "UsageLimit",
    "answer_text",
    "configured_default_hold_s",
    "hold_sentence",
    "is_usage_limit",
    "parse_usage_limit",
    "reset_time",
    "until_phrase",
]
