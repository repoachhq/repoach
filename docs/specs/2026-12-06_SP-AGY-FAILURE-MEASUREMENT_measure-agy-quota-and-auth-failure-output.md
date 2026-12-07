---
id: SP-AGY-FAILURE-MEASUREMENT
title: Structured measurement of agy quota and auth failure output
version: 0.3
status: approved
author: agent
created: 2026-12-06
updated: 2026-12-07

owns:
  code: [src/repoach/llm_proxy/providers/antigravity/measure.py]
  resources: []

depends_on: []
provides_to: []

constraints:
  measure_log_tag: "ANTIGRAVITY_FAILURE_MEASURE"
  error_max_chars: 8000
  stderr_tail_chars: 4000
  stdout_tail_chars: 4000
  stdout_tail_lines: 20
---

# Structured measurement of agy quota and auth failure output

## Changelog

- v0.3 (2026-12-07, PR #388 review): Q1 settled: the text `agy` printed on a failed turn is redacted before it is capped, logged, attached or put in an error message (G6, AC7; NG4, A3 rewritten). `stdout_tail` also drops cut event lines and blank lines and keeps at most 20 lines (G2, A2, AC8). Status `approved`.

## Intent

Instrument every failed `agy` turn so the CLI's actual failure output (exit code, result `status`, full `error` text, `stderr`/`stdout` tails) is recorded once as a structured log line and attached to the raised `ProviderError`. This satisfies the measurement half of issue #359: a real-account run by the owner with an exhausted quota and an unauthenticated headless turn will automatically capture what `agy` prints, enabling a follow-up spec to map them to named, provider-scoped errors (SP-PROVIDER-ANTIGRAVITY-CLI NG5).

## Context

SP-PROVIDER-ANTIGRAVITY-CLI D2 maps quota and auth failures to a plain `ProviderError` (the safe default) until their text is measured (#359). The owner measures manually on a test account (issue comment 2026-12-05); this spec provides the in-code capture. `client.py` (owned by SP-PROVIDER-ANTIGRAVITY-CLI) is edited as a shared edit — it imports `measure.py`, so `SP-PROVIDER-ANTIGRAVITY-CLI.depends_on` gains this spec (one-directional edge). The measurement does not change D2's mapping; the error classes emitted (`ProviderError` for quota/auth, `OutputCapExceededError` for output cap) stay unchanged.

## Goals

- G1: New leaf module `measure.py` owning `AgyFailureMeasurement`, `measure_agy_failure`, `redact_agy_text` and constants; imports only stdlib, `loguru` and the unowned `repoach.core.redaction`.
- G2: One structured log line per failed turn at `WARNING` level under tag `ANTIGRAVITY_FAILURE_MEASURE`, JSON payload with `returncode`, `status`, `error` (full, up to 8000 chars), `stderr_tail` (4000 chars), `stdout_tail` (only when no result event parsed; blank lines and lines opening with `{` are dropped, last 20 lines, 4000 chars), `stdout_lines`.
- G3: Measurement attached as `raw_error` of the raised `ProviderError` on the three terminal failure paths: non-zero exit, missing result event, non-`SUCCESS` status. The error classes are unchanged (D2 mapping untouched); message and SSE text differ only by G6 redaction. No other failure (timeout, spawn, tool step, line limit, version) gets a measurement.
- G4: Successful turns emit no measurement.
- G5: Caps bound log size; no prompt/response text logged (when a result event exists, `stdout` contributes only line count).
- G6: `redact_agy_text` (`redact_error`, URL queries and fragments, Google tokens and keys, bearer credentials) is applied before truncation to `error`, `stderr_tail`, `stdout_tail` and to the `agy` text in every exit, result and missing-result error message.

## Non-Goals

- NG1: No mapping to named errors (`SubscriptionLimitError`, `AuthenticationError`) — that is the follow-up spec after real-account measurement (SP-PROVIDER-ANTIGRAVITY-CLI NG5, #359).
- NG2: No change to failover/breaker behavior.
- NG3: Version probe failures are not measured (not a turn).
- NG4: No change to `repoach.core.redaction`; the `agy`-specific shapes live in `measure.py`. Redaction is by recognised shape, not a proof that no secret remains.

## Assumptions

- A1: `agy` failure output fits the caps (error texts are short in practice).
- A2: No prompt/response text is logged: when a result event exists, `stdout` contributes only its line count; otherwise `stdout_tail` drops every line opening with `{`, so whole and cut message/tool events are dropped. Known limit: `agy` text printed as plain lines outside the event framing cannot be told from a failure banner and is kept, bounded by 20 lines and 4000 chars.
- A3: `stderr`/`error` text may contain login URLs, tokens or account addresses; G6 masks the recognised shapes and keeps the surrounding wording, which is what #359 needs to measure.

## Interface

```python
# src/repoach/llm_proxy/providers/antigravity/measure.py

AGY_MEASURE_LOG_TAG: str = "ANTIGRAVITY_FAILURE_MEASURE"
AGY_MEASURE_ERROR_MAX_CHARS: int = 8000
AGY_MEASURE_STDERR_TAIL_CHARS: int = 4000
AGY_MEASURE_STDOUT_TAIL_CHARS: int = 4000
AGY_MEASURE_STDOUT_TAIL_LINES: int = 20

def redact_agy_text(text: str) -> str: ...

@dataclass(frozen=True)
class AgyFailureMeasurement:
    returncode: int | None
    status: str | None
    error: str | None
    stderr_tail: str
    stdout_tail: str
    stdout_lines: int

    def as_dict(self) -> dict[str, Any]: ...

def measure_agy_failure(
    *,
    returncode: int | None,
    stdout: str,
    stderr: str,
    result_payload: Mapping[str, Any] | None,
    req_tag: str,
) -> AgyFailureMeasurement:
    """Capture the failure output, log it, and return the measurement."""
```

## Behavior

### Nominal (successful turn)
No measurement is logged or attached.

### Failure: non-zero exit with a result event
`agy_exit_error` delegates to `agy_result_error`. One measurement line is logged with `returncode`, `status`, `error`, `stderr_tail`, `stdout_lines`; `stdout_tail` is empty. The `ProviderError` carries `raw_error=measurement.as_dict()`.

### Failure: non-zero exit without a result event
`agy_exit_error` falls back to `stderr`/`stdout` text. One measurement line logged with `status=None`, `error=None`, both `stderr_tail` and `stdout_tail` filled (`stdout_tail` holds the non-event lines only). `ProviderError` carries `raw_error`.

### Failure: zero exit without a result event
`ProviderError` raised directly with measurement carrying `status=None`, `error=None`, `stderr_tail`, `stdout_tail` (non-event lines only), `stdout_lines`.

### Failure: zero exit with non-`SUCCESS` status
`agy_result_error` raises `ProviderError` (or `OutputCapExceededError` if error text contains `max_output_tokens`). Measurement logged with `returncode=0`, `status`, `error`, `stderr_tail`, `stdout_lines`. `raw_error` attached.

### Edge: output cap
When the error text contains `max_output_tokens`, `OutputCapExceededError` is raised; its `raw_error` is the measurement (or the payload dict if `agy_result_error` is called without measurement; a plain `ProviderError` then carries None).

`raw_error` stays server-side: `ProviderError.to_anthropic_format()` does not include it.

## Architecture Impact

- Adds edge: `SP-PROVIDER-ANTIGRAVITY-CLI` -> `SP-AGY-FAILURE-MEASUREMENT` (`client.py` imports `measure.py`). Declared by amending `SP-PROVIDER-ANTIGRAVITY-CLI` frontmatter `depends_on` (v0.4.5, #359).
- No cycles: `SP-AGY-FAILURE-MEASUREMENT.depends_on` is empty (leaf module).
- Shared edit of `client.py` (owned by `SP-PROVIDER-ANTIGRAVITY-CLI`) — precedent `SP-DIRECT-ANTIGRAVITY-ROUTE` v0.4.11.

## Acceptance Criteria

- [x] AC1: Non-zero exit with `status="ERROR"` → one `ANTIGRAVITY_FAILURE_MEASURE` line with JSON `{"returncode":1,"status":"ERROR","error":"...","stderr_tail":"...","stdout_tail":"","stdout_lines":N}`; `exc.raw_error == measurement dict`; error text longer than `CLI_ERROR_TEXT_MAX_CHARS` (2000) kept whole in `raw_error.error` while `str(exc)` is truncated. `pytest -q tests/unit/test_antigravity_cli_provider.py::test_antigravity_failure_measure_logs_result_error_on_nonzero_exit`
- [x] AC2: Non-zero exit without result event → measurement with `status=None`, `error=None`, both `stderr_tail` and `stdout_tail` filled (`stdout_tail` = non-JSON-event lines only, so streamed events never leak), `stdout_lines` > 0. `pytest -q tests/unit/test_antigravity_cli_provider.py::test_antigravity_failure_measure_captures_stderr_and_stdout_without_result_event`
- [x] AC3: Zero exit with non-`SUCCESS` status (e.g., `WAITING`) → measurement with `returncode=0`, `status="WAITING"`, `error` is None when the payload carries none (as for `WAITING`) else the payload's `error` text, no `stdout_tail`. `pytest -q tests/unit/test_antigravity_cli_provider.py::test_antigravity_failure_measure_logs_non_success_status_on_zero_exit`
- [x] AC4: Successful turn (`SUCCESS`, exit 0) → no `ANTIGRAVITY_FAILURE_MEASURE` line emitted. `pytest -q tests/unit/test_antigravity_cli_provider.py::test_antigravity_success_turn_emits_no_failure_measure`
- [x] AC5: Caps enforced — `error` capped at 8000, `stderr_tail`/`stdout_tail` at 4000. `pytest -q tests/unit/test_antigravity_cli_provider.py::test_measure_agy_failure_caps_error_and_tails`
- [x] AC6: Error classes unchanged — quota-style and auth-style texts raise plain `ProviderError` (not `SubscriptionLimitError`) with `raw_error` attached; `max_output_tokens` raises `OutputCapExceededError` with `raw_error`. `pytest -q tests/unit/test_antigravity_cli_provider.py::test_antigravity_failure_measure_keeps_error_classes_unchanged`
- [x] AC7: No secret shape of G6 reaches the log lines, `raw_error`, the exception message or the SSE, on each failure path; redaction precedes the cap. `pytest -q tests/unit/test_antigravity_cli_provider.py::test_antigravity_failure_text_is_redacted_everywhere` `pytest -q tests/unit/test_antigravity_cli_provider.py::test_measure_agy_failure_redacts_before_capping`
- [x] AC8: A cut event line never reaches `stdout_tail`, which holds at most 20 lines. `pytest -q tests/unit/test_antigravity_cli_provider.py::test_measure_agy_failure_drops_a_cut_event_line` `pytest -q tests/unit/test_antigravity_cli_provider.py::test_measure_agy_failure_caps_stdout_tail_line_count`

## Open Questions

None.
