---
id: SP-AGY-FAILURE-MEASUREMENT
title: Structured measurement of agy quota and auth failure output
version: 0.4.2
status: approved
author: agent
created: 2026-12-06
updated: 2026-12-09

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
  status_max_chars: 200
---

# Structured measurement of agy quota and auth failure output

## Changelog

- v0.4.2 (2026-12-09, #404): AC14 covers the request id on the measurement line. No behavior change.
- v0.4.1 (2026-12-07, PR #388 review): every test this spec's change added is listed in an AC. AC9 covers a `stdout` of event lines only, AC11 the `--version` `stderr`, AC13 the five unmeasured kinds of G3. Intent and G2 say on which paths the line is emitted. No behavior change.
- v0.4 (2026-12-07, PR #388 review, owner decision): G6 becomes one invariant over every string that leaves a failed turn, with a threat model, a closed pattern table and its stop rule; the bare `4/0` OAuth code enters the table, other shapes are a non-goal (#403). `status` is redacted and capped (G2). Behavior covers a non-zero exit with a `SUCCESS` result. `clip_agy_text` replaces `redact_agy_error`. AC11 to AC13.
- v0.3.1 (2026-12-07, PR #388 review): no stream event reaches an exit or missing-result error message: their stdout fallback is the non-event lines (G6, AC9). A non-string non-empty `error` is recorded as redacted, capped JSON instead of None (G2, AC10). `agy_exit_error` takes an `AgyTurnOutput`, whose payload is derived from its stdout.
- v0.3 (2026-12-07, PR #388 review): Q1 settled: the text `agy` printed on a failed turn is redacted before it is capped, logged, attached or put in an error message (G6, AC7; NG4, A3 rewritten). `stdout_tail` also drops cut event lines and blank lines and keeps at most 20 lines (G2, A2, AC8). Status `approved`.

## Intent

Instrument an `agy` turn that ends in a non-zero exit, a missing result event or a non-`SUCCESS` status (G3) so the CLI's actual failure output (exit code, result `status`, full `error` text, `stderr`/`stdout` tails) is recorded once as a structured log line and attached to the raised `ProviderError`. This satisfies the measurement half of issue #359: a real-account run by the owner with an exhausted quota and an unauthenticated headless turn will automatically capture what `agy` prints, enabling a follow-up spec to map them to named, provider-scoped errors (SP-PROVIDER-ANTIGRAVITY-CLI NG5).

## Context

SP-PROVIDER-ANTIGRAVITY-CLI D2 maps quota and auth failures to a plain `ProviderError` (the safe default) until their text is measured (#359). The owner measures manually on a test account (issue comment 2026-12-05); this spec provides the in-code capture. `client.py` (owned by SP-PROVIDER-ANTIGRAVITY-CLI) is edited as a shared edit — it imports `measure.py`, so `SP-PROVIDER-ANTIGRAVITY-CLI.depends_on` gains this spec (one-directional edge). The measurement does not change D2's mapping; the error classes emitted (`ProviderError` for quota/auth, `OutputCapExceededError` for output cap) stay unchanged.

## Goals

- G1: New leaf module `measure.py` owning `AgyFailureMeasurement`, `measure_agy_failure`, `redact_agy_text`, `clip_agy_text`, `non_event_text` and constants; imports only stdlib, `loguru` and the unowned `repoach.core.redaction`.
- G2: One structured log line per non-zero exit, missing result event or non-`SUCCESS` status (the paths of G3) at `WARNING` level under tag `ANTIGRAVITY_FAILURE_MEASURE`, JSON payload with `returncode`, `status` (redacted, first 200 chars; a non-string value as JSON with its strings redacted; a missing one as null), `error` (up to 8000 chars from the start; a non-string non-empty value such as `{"code":429}` as JSON with its strings redacted; a missing or empty one as null), `stderr_tail` (4000 chars), `stdout_tail` (only when no result event parsed; blank lines and lines opening with `{` are dropped, last 20 lines, 4000 chars), `stdout_lines`.
- G3: Measurement attached as `raw_error` of the raised `ProviderError` on the three terminal failure paths: non-zero exit, missing result event, non-`SUCCESS` status. The error classes are unchanged (D2 mapping untouched); message and SSE text differ only by G6 redaction. No other failure (timeout, spawn, tool step, line limit, version) gets a measurement.
- G4: Successful turns emit no measurement.
- G5: Caps bound log size; no prompt/response text logged (when a result event exists, `stdout` contributes only line count).
- G6: Invariant: no string derived from `agy` output or from the result payload reaches a log line, `raw_error`, an exception message or the SSE without passing `redact_agy_text` before any cut. This covers every field of the measurement, the exit, result and missing-result messages, the tool name of a discarded turn and the `--version` text the transport quotes. `clip_agy_text` is the one redact-then-cap function; the strings of a non-string value, keys included, are redacted before JSON encoding. `AgyFailureMeasurement.as_dict()`, which feeds the log line and every `raw_error`, redacts the whole record again, so a field added later is covered. Where an exit message (empty `stderr`) or a missing-result message falls back to `stdout`, it uses the `stdout_tail` line filter (blank lines and lines opening with `{` dropped, last 20 lines), so no stream event reaches the exception or the SSE; the message keeps the start of that text.

## Non-Goals

- NG1: No mapping to named errors (`SubscriptionLimitError`, `AuthenticationError`) — that is the follow-up spec after real-account measurement (SP-PROVIDER-ANTIGRAVITY-CLI NG5, #359).
- NG2: No change to failover/breaker behavior.
- NG3: Version probe failures are not measured (not a turn).
- NG4: No change to `repoach.core.redaction`; the `agy`-specific shapes live in `measure.py`. Redaction is by recognised shape, not a proof that no secret remains. Not masked: `GOCSPX-` client secrets, JWTs, cookies, hexadecimal session ids and `key=value` pairs outside a URL. Nothing shows that `agy` prints them; generic opaque-token masking is follow-up issue #403.

## Threat model

Assets: Google OAuth access and refresh tokens, authorization codes, API keys, bearer credentials, credentials in URLs, forge tokens, account addresses, and prompt or response text.

Sinks: the local proxy log (`WARNING` and `ERROR` lines), the server-side `raw_error`, the exception message and the SSE error event sent to the local client, and the excerpt the owner reads and then pastes into public issue #359.

Prompt and response text is protected by dropping stream events (G5, A2), not by the pattern table.

Out of scope:

- the reply of a successful turn, which is the answer itself;
- an `agy` binary that is hostile on purpose;
- a secret shape that is not in the table below (NG4);
- `agy_result_error` called without a measurement, which no caller in the transport does: its `OutputCapExceededError` keeps `raw_error=dict(payload)`;
- the preflight in `providers/select.py`, whose `--version failed` message quotes a probe run with no credential variables.

### Pattern table

The table is closed. The first three rows come from `repoach.core.redaction.redact_error`; the others are one tuple in `measure.py`.

| Shape | Sample (masked) | Benign lookalike (kept) | Source |
| --- | --- | --- | --- |
| URL userinfo | `http://user:hunter2pass@proxy.example.com` | `http://proxy.example.com:8080/path` | `redact_error` |
| Forge token | `ghp_` and 36 alphanumerics | `ghp_short` | `redact_error` |
| Account address | `someone@example.com` | `user@localhost` | `redact_error` |
| URL query or fragment | `https://login.example.com/cb#access_token=opaqueValue123` | `https://login.example.com/docs` | v0.3 |
| Access token | `ya29.a0AfB_accessToken` | `ya29 retries` | v0.3 |
| Refresh token | `1//0gRefreshTokenValue_abcdefghij` | `1//abc`, `file:///a1//` and a long segment | v0.3 |
| API key | `AIza` and 35 characters | `AIzaShort` | v0.3 |
| Authorization code | `4/0AbCdEfOauthCode` | `4/0 retries`, `24/0123456789012` | v0.4, owner decision on PR #388 |
| Bearer credential | `Bearer bearerCredential123` | `bearer is missing` | v0.3 |

Stop rule: a shape enters the table only if Google documents it as an OAuth credential format of the flows `agy` runs, or if a real #359 measurement shows it. A request for any other shape is answered by NG4 and #403, not by code.

## Assumptions

- A1: `agy` failure output fits the caps (error texts are short in practice).
- A2: No prompt/response text is logged: when a result event exists, `stdout` contributes only its line count; otherwise `stdout_tail` drops every line opening with `{`, so whole and cut message/tool events are dropped. Known limit: `agy` text printed as plain lines outside the event framing cannot be told from a failure banner and is kept, bounded by 20 lines and 4000 chars.
- A3: `stderr`/`error` text may contain login URLs, tokens or account addresses; G6 masks the shapes of the pattern table and keeps the surrounding wording, which is what #359 needs to measure.

## Interface

```python
# src/repoach/llm_proxy/providers/antigravity/measure.py

AGY_MEASURE_LOG_TAG: str = "ANTIGRAVITY_FAILURE_MEASURE"
AGY_MEASURE_ERROR_MAX_CHARS: int = 8000
AGY_MEASURE_STDERR_TAIL_CHARS: int = 4000
AGY_MEASURE_STDOUT_TAIL_CHARS: int = 4000
AGY_MEASURE_STDOUT_TAIL_LINES: int = 20
AGY_MEASURE_STATUS_MAX_CHARS: int = 200

def redact_agy_text(text: str) -> str: ...
def clip_agy_text(value: object, cap: int, *, keep_end: bool = False) -> str: ...
def non_event_text(stdout: str) -> str: ...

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

### Failure: non-zero exit with a non-`SUCCESS` result
`agy_exit_error` delegates to `agy_result_error`. One measurement line is logged with `returncode`, `status`, `error`, `stderr_tail`, `stdout_lines`; `stdout_tail` is empty. The `ProviderError` carries `raw_error=measurement.as_dict()`.

### Failure: non-zero exit with a `SUCCESS` result
The result is not an error text: the message is `stderr`, else the non-event `stdout` lines, and the reply is never surfaced. One measurement line is logged with `returncode`, `status="SUCCESS"`, `error` (null when the payload carries none), `stderr_tail`, `stdout_lines`; `stdout_tail` is empty. The `ProviderError` carries `raw_error=measurement.as_dict()`.

### Failure: non-zero exit without a result event
`agy_exit_error` falls back to `stderr`, else the non-event `stdout` lines. One measurement line logged with `status=None`, `error=None`, both `stderr_tail` and `stdout_tail` filled (`stdout_tail` holds the non-event lines only). `ProviderError` carries `raw_error`.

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
- `probe.py` also imports `measure.py` (`clip_agy_text` on the `--version` text), the same edge.
- Shared edit of `client.py` and `probe.py` (owned by `SP-PROVIDER-ANTIGRAVITY-CLI`) — precedent `SP-DIRECT-ANTIGRAVITY-ROUTE` v0.4.11.

## Acceptance Criteria

- [x] AC1: Non-zero exit with `status="ERROR"` → one `ANTIGRAVITY_FAILURE_MEASURE` line with JSON `{"returncode":1,"status":"ERROR","error":"...","stderr_tail":"...","stdout_tail":"","stdout_lines":N}`; `exc.raw_error == measurement dict`; error text longer than `CLI_ERROR_TEXT_MAX_CHARS` (2000) kept whole in `raw_error.error` while `str(exc)` is truncated. `pytest -q tests/unit/test_antigravity_cli_provider.py::test_antigravity_failure_measure_logs_result_error_on_nonzero_exit`
- [x] AC2: Non-zero exit without result event → measurement with `status=None`, `error=None`, both `stderr_tail` and `stdout_tail` filled (`stdout_tail` = non-JSON-event lines only, so streamed events never leak), `stdout_lines` > 0; a zero exit without a result event attaches the same record. `pytest -q tests/unit/test_antigravity_cli_provider.py::test_antigravity_failure_measure_captures_stderr_and_stdout_without_result_event` `pytest -q tests/unit/test_antigravity_cli_provider.py::test_antigravity_failure_measure_attached_on_zero_exit_without_result_event`
- [x] AC3: Zero exit with non-`SUCCESS` status (e.g., `WAITING`) → measurement with `returncode=0`, `status="WAITING"`, `error` is None when the payload carries none (as for `WAITING`) else the payload's `error` text, no `stdout_tail`. `pytest -q tests/unit/test_antigravity_cli_provider.py::test_antigravity_failure_measure_logs_non_success_status_on_zero_exit`
- [x] AC4: Successful turn (`SUCCESS`, exit 0) → no `ANTIGRAVITY_FAILURE_MEASURE` line emitted. `pytest -q tests/unit/test_antigravity_cli_provider.py::test_antigravity_success_turn_emits_no_failure_measure`
- [x] AC5: Caps enforced — `error` capped at 8000, `stderr_tail`/`stdout_tail` at 4000; empty output, an unknown exit status and non-ASCII text survive the log line. `pytest -q tests/unit/test_antigravity_cli_provider.py::test_measure_agy_failure_caps_error_and_tails` `pytest -q tests/unit/test_antigravity_cli_provider.py::test_measure_agy_failure_keeps_error_head_and_stream_tails` `pytest -q tests/unit/test_antigravity_cli_provider.py::test_measure_agy_failure_handles_empty_and_unicode_output`
- [x] AC6: Error classes unchanged — quota-style and auth-style texts raise plain `ProviderError` (not `SubscriptionLimitError`) with `raw_error` attached; `max_output_tokens` raises `OutputCapExceededError` with `raw_error`; without a measurement the output cap carries the payload and a plain error nothing. `pytest -q tests/unit/test_antigravity_cli_provider.py::test_antigravity_failure_measure_keeps_error_classes_unchanged` `pytest -q tests/unit/test_antigravity_cli_provider.py::test_agy_result_error_without_measurement_keeps_payload_raw_error`
- [x] AC7: Redaction precedes every cap, and an opaque URL fragment is masked. `pytest -q tests/unit/test_antigravity_cli_provider.py::test_measure_agy_failure_redacts_before_capping` `pytest -q tests/unit/test_antigravity_cli_provider.py::test_measure_agy_failure_redacts_before_capping_every_field` `pytest -q tests/unit/test_antigravity_cli_provider.py::test_agy_error_message_redacts_before_truncating` `pytest -q tests/unit/test_antigravity_cli_provider.py::test_redact_agy_text_masks_url_fragment`
- [x] AC8: No event line, whole or cut, reaches `stdout_tail`, which holds at most 20 lines and is empty when a result event exists. `pytest -q tests/unit/test_antigravity_cli_provider.py::test_measure_agy_failure_drops_a_cut_event_line` `pytest -q tests/unit/test_antigravity_cli_provider.py::test_measure_agy_failure_caps_stdout_tail_line_count` `pytest -q tests/unit/test_antigravity_cli_provider.py::test_measure_agy_failure_stdout_tail_skips_json_event_lines`
- [x] AC9: An exit message with empty `stderr` and a missing-result message carry the redacted non-event lines and no stream event; with event lines only, both messages end at their prefix and `stdout_tail` is empty. `pytest -q tests/unit/test_antigravity_cli_provider.py::test_agy_error_message_never_carries_stream_events` `pytest -q tests/unit/test_antigravity_cli_provider.py::test_agy_error_message_with_only_event_lines_has_empty_detail`
- [x] AC10: A non-string non-empty `error` is recorded as redacted, capped JSON; an empty one as None. `pytest -q tests/unit/test_antigravity_cli_provider.py::test_measure_agy_failure_with_non_string_error` `pytest -q tests/unit/test_antigravity_cli_provider.py::test_measure_agy_failure_caps_a_non_string_error`
- [x] AC11: A canary of every pattern-table shape, planted in every inlet (`stderr`, plain `stdout` line, event line, `error` string, dict key and value, `status` string and dict, unknown payload key), reaches no log line, `raw_error`, exception message or SSE on any of the five failure paths; `status` is a string of at most 200 characters; the record of a non-zero exit with a `SUCCESS` result has `status="SUCCESS"` and an empty `stdout_tail`. `as_dict()` redacts a field its builder did not, and so do the tool-step message and the version messages, for the `--version` `stdout` and for the `stderr` of a failing probe. `pytest -q tests/unit/test_antigravity_cli_provider.py::test_agy_failure_canary_never_reaches_any_sink` `pytest -q tests/unit/test_antigravity_cli_provider.py::test_agy_measurement_as_dict_redacts_every_field` `pytest -q tests/unit/test_antigravity_cli_provider.py::test_agy_tool_name_and_version_text_are_redacted`
- [x] AC12: Each row of the pattern table masks its sample and keeps its lookalike. `pytest -q tests/unit/test_antigravity_cli_provider.py::test_redact_agy_text_table_masks_samples_and_keeps_lookalikes`
- [x] AC13: A timeout, a spawn failure, a tool step, an over-long `stdout` line and a version failure log no measurement and carry no `raw_error` (G3). `pytest -q tests/unit/test_antigravity_cli_provider.py::test_antigravity_non_terminal_failures_emit_no_measure`
- [x] AC14: When a request id is supplied, the `ANTIGRAVITY_FAILURE_MEASURE` line includes `request_id=<id>` before the JSON payload on a non-zero exit, a missing result or a non-`SUCCESS` status. `pytest -q tests/unit/test_antigravity_cli_provider.py::test_measure_log_line_carries_request_id`

## Open Questions

None.
