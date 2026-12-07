"""Structured measurement of agy turn failures (SP-AGY-FAILURE-MEASUREMENT, issue #359).

D2 of SP-PROVIDER-ANTIGRAVITY-CLI maps quota/auth failures to a plain
ProviderError until their text is measured (#359). This module captures,
on every failed turn, the failure output — exit code, result status, error
text (redacted, capped at 8000 chars), stderr/stdout tails — as one log line
(ANTIGRAVITY_FAILURE_MEASURE) and as the raw_error of the raised
ProviderError, so a real-account run records what agy actually prints and a
follow-up spec can map it to named errors (NG5). Every free-text field goes
through :func:`redact_agy_text` before it is capped, logged or attached.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from loguru import logger

from repoach.core.redaction import redact_error

AGY_MEASURE_LOG_TAG = "ANTIGRAVITY_FAILURE_MEASURE"
"""Log tag of the one structured line every failed agy turn emits."""

AGY_MEASURE_ERROR_MAX_CHARS = 8000
"""Maximum characters of the result error text kept in the measurement."""

AGY_MEASURE_STDERR_TAIL_CHARS = 4000
"""Maximum characters of stderr tail kept in the measurement."""

AGY_MEASURE_STDOUT_TAIL_CHARS = 4000
"""Maximum characters of the non-event stdout tail kept (only when no result event)."""


AGY_MEASURE_STDOUT_TAIL_LINES = 20
"""Maximum non-event stdout lines kept in the tail."""

_URL_QUERY = re.compile(r"(\bhttps?://[^\s?#'\"]+[?#])[^\s'\"]+")
"""The query or fragment of a URL, where a login link carries its OAuth code."""

_GOOGLE_SECRET = re.compile(r"ya29\.[\w.-]+|(?<![\w/])1//[\w-]{20,}|AIza[\w-]{30,}")
"""Google OAuth access tokens, refresh tokens and API keys."""

_BEARER = re.compile(r"(?i)(\bbearer\s+)[\w.~+/=-]{8,}")
"""The credential of an ``Authorization: Bearer`` echo."""


def redact_agy_text(text: str) -> str:
    """Return *text* with the secrets ``agy`` auth output can carry replaced by ``***``.

    :func:`~repoach.core.redaction.redact_error` (URL userinfo, forge
    tokens, mailboxes) plus URL queries and fragments, Google tokens and
    keys, and bearer credentials. Callers redact before they truncate, so
    a cap never cuts a secret into an unrecognisable remainder.

    Args:
        text: Text ``agy`` printed.

    Returns:
        The text with every recognised secret replaced.
    """
    cleaned = _URL_QUERY.sub(r"\1***", redact_error(text))
    cleaned = _GOOGLE_SECRET.sub("***", cleaned)
    return _BEARER.sub(r"\1***", cleaned)


def _redact_leaves(value: object) -> object:
    """Return the decoded JSON *value* with every string in it, keys included, redacted."""
    if isinstance(value, str):
        return redact_agy_text(value)
    if isinstance(value, dict):
        return {redact_agy_text(str(key)): _redact_leaves(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_leaves(item) for item in value]
    return value


def redact_agy_error(value: object) -> str | None:
    """Return the ``error`` of an ``agy`` result as redacted text, or None when empty.

    A string is redacted as it is. Any other value is written as JSON, its
    strings redacted before they are encoded: encoding turns a newline into
    a backslash and an ``n``, which would glue a letter onto a token and
    hide its shape.

    Args:
        value: The ``error`` field of the ``result`` payload.

    Returns:
        The redacted, untruncated text, or None for a missing or empty value.
    """
    if not value:
        return None
    if isinstance(value, str):
        return redact_agy_text(value)
    return json.dumps(_redact_leaves(value), ensure_ascii=False)


@dataclass(frozen=True)
class AgyFailureMeasurement:
    """What a failed agy turn actually printed (issue #359 measurement record)."""

    returncode: int | None
    status: str | None
    error: str | None
    stderr_tail: str
    stdout_tail: str
    stdout_lines: int

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable dict for logging and raw_error attachment."""
        return {
            "returncode": self.returncode,
            "status": self.status,
            "error": self.error,
            "stderr_tail": self.stderr_tail,
            "stdout_tail": self.stdout_tail,
            "stdout_lines": self.stdout_lines,
        }


def non_event_text(stdout: str) -> str:
    """Return the last non-event lines of *stdout*.

    A line opening with ``{`` is a stream event, whole or cut short by a
    killed ``agy``: either may carry model output or a prompt echo, so both
    are dropped (G5/A2), as are blank lines. At most
    :data:`AGY_MEASURE_STDOUT_TAIL_LINES` remaining lines are kept.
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
        status = result_payload.get("status")
        shown = redact_agy_error(result_payload.get("error"))
        if shown is not None:
            error = shown[:AGY_MEASURE_ERROR_MAX_CHARS]

    stdout_tail = ""
    if result_payload is None:
        stdout_tail = redact_agy_text(non_event_text(stdout))[-AGY_MEASURE_STDOUT_TAIL_CHARS:]

    measurement = AgyFailureMeasurement(
        returncode=returncode,
        status=status,
        error=error,
        stderr_tail=redact_agy_text(stderr)[-AGY_MEASURE_STDERR_TAIL_CHARS:],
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
