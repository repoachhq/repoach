"""Structured measurement of agy turn failures (SP-AGY-FAILURE-MEASUREMENT, issue #359).

D2 of SP-PROVIDER-ANTIGRAVITY-CLI maps quota/auth failures to a plain
ProviderError until their text is measured (#359). This module captures,
on a non-zero exit, a missing result event or a non-``SUCCESS`` status (G3),
the failure output — exit code, result status, error text (redacted, capped
at 8000 chars), stderr/stdout tails — as one log line
(ANTIGRAVITY_FAILURE_MEASURE) and as the raw_error of the raised
ProviderError, so a real-account run records what agy actually prints and a
follow-up spec can map it to named errors (NG5). A timeout, spawn, tool-step,
line-limit or version failure is not measured.

Invariant (G6): no string derived from ``agy`` output or from the result
payload reaches a log line, ``raw_error``, an exception message or the SSE
without passing :func:`redact_agy_text` before any cut.
:func:`clip_agy_text` is the one redact-then-cap function, and
:meth:`AgyFailureMeasurement.as_dict` redacts the whole record again.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any

from loguru import logger

from repoach.core.redaction import redact_error

AGY_MEASURE_LOG_TAG = "ANTIGRAVITY_FAILURE_MEASURE"
"""Log tag of the one structured line an agy turn emits on the failures of G3.

Those are a non-zero exit, a missing result event and a non-``SUCCESS``
status.
"""

AGY_MEASURE_ERROR_MAX_CHARS = 8000
"""Maximum characters of the result error text kept in the measurement."""

AGY_MEASURE_STDERR_TAIL_CHARS = 4000
"""Maximum characters of stderr tail kept in the measurement."""

AGY_MEASURE_STDOUT_TAIL_CHARS = 4000
"""Maximum characters of the non-event stdout tail kept (only when no result event)."""


AGY_MEASURE_STDOUT_TAIL_LINES = 20
"""Maximum non-event stdout lines kept in the tail."""

AGY_MEASURE_STATUS_MAX_CHARS = 200
"""Maximum characters of the result status kept in the measurement."""

_URL_QUERY = re.compile(r"(\bhttps?://[^\s?#'\"]+[?#])[^\s'\"]+")
"""The query or fragment of a URL, where a login link carries its OAuth code."""

_AGY_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (_URL_QUERY, r"\1***"),
    (re.compile(r"ya29\.[\w.-]+"), "***"),
    (re.compile(r"(?<![\w/])1//[\w-]{20,}"), "***"),
    (re.compile(r"AIza[\w-]{30,}"), "***"),
    (re.compile(r"(?<![\w/])4/0[\w-]{10,}"), "***"),
    (re.compile(r"(?i)(\bbearer\s+)[\w.~+/=-]{8,}"), r"\1***"),
)
"""The ``agy`` rows of the spec's closed pattern table, with their replacements.

URL queries and fragments, Google access tokens, refresh tokens, API keys
and authorization codes, and bearer credentials. A shape is added only
under the stop rule of SP-AGY-FAILURE-MEASUREMENT.
"""


def redact_agy_text(text: str) -> str:
    """Return *text* with the secrets ``agy`` auth output can carry replaced by ``***``.

    :func:`~repoach.core.redaction.redact_error` (URL userinfo, forge
    tokens, mailboxes) plus :data:`_AGY_SECRET_PATTERNS`. Callers redact
    before they truncate, so a cap never cuts a secret into an
    unrecognisable remainder.

    Args:
        text: Text ``agy`` printed.

    Returns:
        The text with every recognised secret replaced.
    """
    cleaned = redact_error(text)
    for pattern, replacement in _AGY_SECRET_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned


def _redact_leaves(value: object) -> object:
    """Return the decoded JSON *value* with every string in it, keys included, redacted."""
    if isinstance(value, str):
        return redact_agy_text(value)
    if isinstance(value, dict):
        return {redact_agy_text(str(key)): _redact_leaves(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_leaves(item) for item in value]
    return value


def clip_agy_text(value: object, cap: int, *, keep_end: bool = False) -> str:
    """Redact a value ``agy`` produced, then cut it to *cap* characters.

    A string is redacted as it is. Any other value is written as JSON, its
    strings redacted before they are encoded: encoding turns a newline into
    a backslash and an ``n``, which would glue a letter onto a token and
    hide its shape.

    Args:
        value: Text ``agy`` printed, or any value of the ``result`` payload.
        cap: Maximum characters returned.
        keep_end: Keep the end of the text instead of its start.

    Returns:
        The redacted text, cut to *cap* characters.
    """
    if isinstance(value, str):
        text = redact_agy_text(value)
    else:
        text = json.dumps(_redact_leaves(value), ensure_ascii=False)
    return text[-cap:] if keep_end else text[:cap]


@dataclass(frozen=True)
class AgyFailureMeasurement:
    """What a failed agy turn actually printed (issue #359 measurement record).

    Attributes:
        returncode: The CLI's exit status, or None when unknown.
        status: The result status, redacted and head-capped, JSON when it is
            not a string; None without one.
        error: The result error, redacted and head-capped, JSON when it is
            not a string; None when missing or empty.
        stderr_tail: The redacted end of stderr.
        stdout_tail: The redacted end of the non-event stdout lines; empty
            when the turn emitted a result event.
        stdout_lines: The number of all stdout lines, events included.
    """

    returncode: int | None
    status: str | None
    error: str | None
    stderr_tail: str
    stdout_tail: str
    stdout_lines: int

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable dict for logging and raw_error attachment.

        Every field is redacted here again, so one added without
        :func:`clip_agy_text` still cannot leave unredacted.
        """
        return {name: _redact_leaves(value) for name, value in asdict(self).items()}


def non_event_text(stdout: str) -> str:
    """Return the last non-event lines of *stdout*.

    A line opening with ``{`` is a stream event, whole or cut short by a
    killed ``agy``: either may carry model output or a prompt echo, so both
    are dropped (G5/A2), as are blank lines. At most
    :data:`AGY_MEASURE_STDOUT_TAIL_LINES` remaining lines are kept.

    Args:
        stdout: Everything the turn printed on stdout.

    Returns:
        The kept lines joined by newlines, not redacted; empty when no line
        is kept.
    """
    kept = [
        line for line in stdout.splitlines() if line.strip() and not line.lstrip().startswith("{")
    ]
    return "\n".join(kept[-AGY_MEASURE_STDOUT_TAIL_LINES:])


def measure_agy_failure(
    *,
    returncode: int | None,
    stdout: str,
    stderr: str,
    result_payload: Mapping[str, Any] | None,
    req_tag: str,
) -> AgyFailureMeasurement:
    """Capture the failure output, log it, and return the measurement.

    The log line is emitted at WARNING level with the
    ANTIGRAVITY_FAILURE_MEASURE tag so it can be grepped from proxy logs.

    Args:
        returncode: The CLI's exit status, or None when unknown.
        stdout: Everything the turn printed on stdout.
        stderr: Everything the turn printed on stderr.
        result_payload: The parsed ``result`` event, or None when the turn
            emitted none.
        req_tag: The ``request_id=`` log suffix, or empty.

    Returns:
        The :class:`AgyFailureMeasurement`, its text fields redacted then
        capped. ``stdout_tail`` holds the tail of the non-event stdout
        lines, and only when *result_payload* is None: once a result event
        exists, its error/status already capture the failure and no
        response text is logged.
    """
    status: str | None = None
    error: str | None = None
    if result_payload is not None:
        raw_status = result_payload.get("status")
        if raw_status is not None:
            status = clip_agy_text(raw_status, AGY_MEASURE_STATUS_MAX_CHARS)
        raw_message = result_payload.get("error")
        if raw_message:
            error = clip_agy_text(raw_message, AGY_MEASURE_ERROR_MAX_CHARS)

    stdout_tail = ""
    if result_payload is None:
        stdout_tail = clip_agy_text(
            non_event_text(stdout), AGY_MEASURE_STDOUT_TAIL_CHARS, keep_end=True
        )

    measurement = AgyFailureMeasurement(
        returncode=returncode,
        status=status,
        error=error,
        stderr_tail=clip_agy_text(stderr, AGY_MEASURE_STDERR_TAIL_CHARS, keep_end=True),
        stdout_tail=stdout_tail,
        stdout_lines=len(stdout.splitlines()),
    )

    logger.warning(
        "{}:{} {}",
        AGY_MEASURE_LOG_TAG,
        req_tag,
        json.dumps(measurement.as_dict(), ensure_ascii=False),
    )

    return measurement
