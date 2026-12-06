"""Structured measurement of agy turn failures (SP-AGY-FAILURE-MEASUREMENT, issue #359).

D2 of SP-PROVIDER-ANTIGRAVITY-CLI maps quota/auth failures to a plain
ProviderError until their text is measured (#359). This module captures,
on every failed turn, the full failure output — exit code, result status,
untruncated error text, stderr/stdout tails — as one structured log line
(ANTIGRAVITY_FAILURE_MEASURE) and as the raw_error of the raised
ProviderError, so a real-account run records what agy actually prints and a
follow-up spec can map it to named errors (NG5).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from loguru import logger

AGY_MEASURE_LOG_TAG = "ANTIGRAVITY_FAILURE_MEASURE"
"""Log tag of the one structured line every failed agy turn emits."""

AGY_MEASURE_ERROR_MAX_CHARS = 8000
"""Maximum characters of the result error text kept in the measurement."""

AGY_MEASURE_STDERR_TAIL_CHARS = 4000
"""Maximum characters of stderr tail kept in the measurement."""

AGY_MEASURE_STDOUT_TAIL_CHARS = 4000
"""Maximum characters of the non-event stdout tail kept (only when no result event)."""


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


def _parse_json_object(line: str) -> dict[str, Any] | None:
    """Return *line* parsed as a JSON object, or None (same rule as the client's line parser)."""
    stripped = line.strip()
    if not stripped.startswith("{"):
        return None
    obj: dict[str, Any] | None = None
    try:
        obj = json.loads(stripped)
    except ValueError as exc:
        logger.debug("MEASURE_STDOUT_LINE_NOT_JSON: {}", exc)
    return obj if isinstance(obj, dict) else None


def _non_event_text(stdout: str) -> str:
    """Return *stdout* with every line that parses as a JSON event removed.

    Intermediate ``agy`` stream events (message/tool chunks) carry model
    output and prompt echoes; only free-form lines — the raw failure text —
    belong in ``stdout_tail`` (G5/A2: no prompt/response text logged).
    """
    return "\n".join(line for line in stdout.splitlines() if _parse_json_object(line) is None)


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
        The :class:`AgyFailureMeasurement`. ``stdout_tail`` holds the tail
        of the non-event stdout lines, and only when *result_payload* is
        None: once a result event exists, its error/status already capture
        the failure and no response text is logged.
    """
    stdout_lines = len(stdout.splitlines()) if stdout else 0

    # Extract status and full error from the result payload if present.
    status: str | None = None
    error: str | None = None
    if result_payload is not None:
        status = result_payload.get("status")
        err_val = result_payload.get("error")
        if isinstance(err_val, str) and err_val:
            error = err_val[:AGY_MEASURE_ERROR_MAX_CHARS]

    # stderr_tail: last N chars of stderr (always).
    stderr_tail = stderr[-AGY_MEASURE_STDERR_TAIL_CHARS:] if stderr else ""

    # stdout_tail: only when NO result event was parsed — stdout may contain
    # the raw failure text, but never streamed JSON events (model output,
    # prompt echoes); those lines are dropped by _non_event_text.
    stdout_tail = ""
    if result_payload is None:
        non_event = _non_event_text(stdout) if stdout else ""
        stdout_tail = non_event[-AGY_MEASURE_STDOUT_TAIL_CHARS:] if non_event else ""

    measurement = AgyFailureMeasurement(
        returncode=returncode,
        status=status,
        error=error,
        stderr_tail=stderr_tail,
        stdout_tail=stdout_tail,
        stdout_lines=stdout_lines,
    )

    # Emit one structured log line.
    logger.warning(
        "{}:{} {}",
        AGY_MEASURE_LOG_TAG,
        req_tag,
        json.dumps(measurement.as_dict(), ensure_ascii=False),
    )

    return measurement
