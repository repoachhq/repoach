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
"""Maximum characters of stdout tail kept in the measurement (only when no result event)."""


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
    # the raw failure text. When a result event exists, its error/status
    # already capture the failure, and we avoid logging response text.
    stdout_tail = ""
    if result_payload is None:
        stdout_tail = stdout[-AGY_MEASURE_STDOUT_TAIL_CHARS:] if stdout else ""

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
