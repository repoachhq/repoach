---
id: SP-STRIP-RESERVED-EVENTS
title: Reserved gateway event types are stripped from upstream streams at the walk boundary
version: 0.5
status: approved
author: agent
created: 2026-12-06
updated: 2026-12-07

owns:
  code: [src/repoach/llm_proxy/sse.py, src/repoach/llm_proxy/api/models/reserved.py, src/repoach/llm_proxy/api/reserved_filter.py, tests/unit/test_upstream_reserved_strip.py]
  resources: []

depends_on: [SP-BUDGET-RETRY-FIXES, SP-PROXY-FIRST-BYTE-DEADLINE, SP-AGENT-THINKING-CONTROL, SP-ANTHROPIC-BUDGET-GUARD, SP-PROVIDER-INIT-DEDUP, SP-METERING-EVENT-HOME]
provides_to: []

constraints: {}
---

# Reserved gateway event types are stripped from upstream streams at the walk boundary

## Changelog

- v0.5 (2026-12-07): PR #385 review round 7. One helper opens every filtered provider stream, drop warnings are capped per stream, JSON payloads that overflow the decoder fail closed; see "Amendments (v0.5)". AC19-AC23.
- v0.4 (2026-12-07): PR #385 review round 6. Status `approved`: the owner approved this spec on 2026-12-06 18:20, before the implementation; the frontmatter had not been updated. `owns.code` names the three modules this spec creates (`llm_proxy/sse.py`, `api/models/reserved.py`, `api/reserved_filter.py`). Behaviour and layout changes are in "Amendments (v0.4)".
- v0.3 (2026-12-07): one SSE parser for the filter and the dispatcher; see "Amendments (v0.3)".
- v0.2 (2026-12-07): fail-closed classifier, incremental scan, stream close, first-byte deadline contract; see "Amendments (v0.2)".
- v0.1 (2026-12-06): initial spec.

## Intent

An upstream provider can forge `repoach_metering` SSE events and `error` events with budget-refusal types (`budget_exhausted`, `unpriced_model`, `budget_ledger_unwritable`). These are gateway-internal event types that only the budget guard and the walk should emit. When they arrive from an upstream stream they are forged and must not reach clients — not the `/v1/messages` SSE response, not the `/v1/agent` dispatcher that aggregates the stream into `AgentResponse.metering` and `AgentResponse.error`.

## Context

- The chain walk (`ClaudeProxyService._walk_chain` in `src/repoach/llm_proxy/api/services.py`) relays upstream chunks from `provider.stream_response()` to the client. Two code paths yield upstream bytes:
  - Primary success: buffered peek chunks then `async for chunk in stream:` (lines 1273–1278).
  - Budget retry: `retry_peek.buffered` then aggregated metering events (lines 1320–1324).
- The raw-relay Anthropic transport (`src/repoach/llm_proxy/providers/anthropic_messages.py:189–208`) passes upstream lines through unchanged; other transports build events with `SSEBuilder`. A forged upstream event can therefore reach the walk boundary.
- The dispatcher (`src/repoach/llm_proxy/api/agent_dispatcher.py:364–371`) merges any `repoach_metering` event from the stream into `AgentResponse.metering` and treats an `error` event whose `error.type` is in `BUDGET_ERROR_CODES` as a terminal refusal. A forged event falsifies the report (sets `refusal`, `served_by`, `note`, adds to `cost_usd`) or fakes a refusal.
- The gateway's own `repoach_metering` event is emitted by `metering_event()` in `src/repoach/llm_proxy/routing/budget_gate.py:578–581` and yielded by the walk *after* the served stream (lines 1280–1283). The gateway's own terminal `error` events are produced by `format_error_event()` in `src/repoach/llm_proxy/core/anthropic/sse.py:39`.
- The peek helper (`src/repoach/llm_proxy/api/_failover.py`) classifies an `error` event as a terminal failure only when it carries an `event:` line **and** parseable JSON (`_parse_event` returns the event type). A data-only forged `error` event (no `event:` line) bypasses the peek but is seen by the dispatcher (`_parse_sse_data` reads only `data:` lines). This is the gap the hardening closes.

## Goals

- G1: introduce a per-stream filter at the walk boundary that reassembles complete SSE events from arbitrary chunk boundaries, drops reserved event types, and logs each drop.
- G2: reserved event types are:
  - any event whose `data.type == "repoach_metering"` or `event: repoach_metering`.
  - any `error` event (by `event: error` or `data.type == "error"`) whose `error.type` is one of the gateway's budget refusal types (`budget_exhausted`, `unpriced_model`, `budget_ledger_unwritable`).
- G3: the gateway's own metering and error events are emitted *after* the filtered stream (by the walk itself) and therefore pass through unfiltered.
- G4: a log line names every dropped event: `UPSTREAM_RESERVED_EVENT_DROPPED dispatch_id=... candidate=... dropped=repoach_metering|budget_exhausted|... bytes=...`. Since v0.5 the first five drops of a stream get this line each and the rest one summary line (see "Amendments (v0.5)").

## Non-Goals

- NG1: no change to the gateway's own event emission (metering events, terminal errors). They are emitted by the walk, not by the upstream provider.
- NG2: other gateway-emitted terminal error types (`subscription_exhausted`, `output_cap_exceeded`, `chain_exhausted`) are not stripped by this spec — the issue scope is metering + budget error types only.
- NG3: no behavior change for legitimate upstream streams; kept events are yielded byte-for-byte identical to the original.

## Assumptions

- A1: an event ends at a blank line, i.e. two or more consecutive SSE line terminators in any mix of CRLF, LF and CR (`SSE_EVENT_SEPARATOR` in `src/repoach/llm_proxy/sse.py`, `(?>(?:\r\n|\r|\n)){2,}`; a CRLF counts as one terminator; the agent dispatcher splits blocks with the same pattern since v0.3). `SSEBuilder` and the native Anthropic transport produce `\n\n`; `\r\n\r\n` and mixed forms such as `\n\r\n` are legal SSE and are matched too.
- A2: the filter runs on every upstream `stream_response` call — both the primary attempt and the budget retry.
- A3: the classifier works on a complete SSE block (event name + all data lines). Chunks may split a block; the filter buffers until a separator is found.

## Interface

New helpers in `src/repoach/llm_proxy/api/reserved_filter.py` (in `_failover.py` until v0.4), imported by `services.py` and the tests (see Amendments v0.2 for the fail-closed rule, the stream close and the first-byte deadline contract, v0.4 for the module):

```python
def reserved_event_reason(block: str) -> str | None:
    """Classify one complete SSE block against the reserved gateway event types.

    Args:
        block: One complete SSE event including its trailing blank-line separator.

    Returns:
        "repoach_metering", "budget_exhausted", "unpriced_model" or
        "budget_ledger_unwritable" when the block is reserved, else None.
    """

async def strip_reserved_events(
    stream: AsyncIterator[str],
    *,
    dispatch_id: str,
    candidate: str,
) -> AsyncIterator[str]:
    """Reassemble SSE events from ``stream``, drop reserved ones, log each drop.

    Args:
        stream: Raw upstream chunks; a chunk boundary may fall anywhere,
            including inside an event or its blank-line separator.
        dispatch_id: Dispatch identifier recorded on every drop log line.
        candidate: Provider model ref of the filtered hop, recorded on
            every drop log line.

    Yields:
        The non-reserved events, byte-for-byte identical to the upstream
        bytes, separator included. A trailing block left when the stream
        ends without a separator is classified too and flushed (or
        dropped) at stream end.

    Raises:
        SseReassemblyOverflowError: The stream sent no event separator
            within :data:`_MAX_REASSEMBLY_BUFFER_CHARS`; the candidate is
            failed instead of buffered without bound.
    """
```

`src/repoach/llm_proxy/api/models/reserved.py` (a leaf that imports only the
stdlib-only `llm_proxy/budget_refusals.py`, and that the filter
`reserved_filter.py` and the agent dispatcher `agent_dispatcher.py` import at
top level) holds the reserved `error` types.
The metering event name is not redefined there: `METERING_EVENT` keeps its single
home in `src/repoach/llm_proxy/metering.py` (SP-METERING-EVENT-HOME), from which
`reserved_filter.py`, `agent_dispatcher.py` and `budget_gate.py` import it at top
level. Since v0.4 the budget refusal names (`BUDGET_REFUSALS` and its three
`REFUSAL_*` members) live in the stdlib-only leaf
`src/repoach/llm_proxy/budget_refusals.py`, owned by SP-ANTHROPIC-BUDGET-GUARD
(its v0.16), and both `providers/budget.py` and `reserved.py` read them from
it, so the set has one source:

```python
GATEWAY_ERROR_TYPES: frozenset[str] = frozenset(BUDGET_REFUSALS)
"""Reserved ``error`` types the gateway itself emits on a stream (a metered hop
refused under ``on_exhausted = refuse``). An upstream carrying them is forged:
the walk drops the event instead of relaying it (SP-STRIP-RESERVED-EVENTS)."""
```

`src/repoach/llm_proxy/api/agent_dispatcher.py` aliases it:

```python
from ..metering import METERING_EVENT
from .models.reserved import GATEWAY_ERROR_TYPES
BUDGET_ERROR_CODES: frozenset[str] = GATEWAY_ERROR_TYPES
```

## Architecture Impact

- Adds dependency: SP-STRIP-RESERVED-EVENTS → SP-BUDGET-RETRY-FIXES (modifies `services.py`).
- Adds dependency: SP-STRIP-RESERVED-EVENTS → SP-PROXY-FIRST-BYTE-DEADLINE (the filter wraps the stream before `peek_for_content` in `_failover.py`, which changes what `first_byte_deadline_s` measures; the filter itself lives in `reserved_filter.py` since v0.4).
- Adds dependency: SP-STRIP-RESERVED-EVENTS → SP-AGENT-THINKING-CONTROL (modifies `agent_dispatcher.py`).
- Adds dependency: SP-STRIP-RESERVED-EVENTS → SP-ANTHROPIC-BUDGET-GUARD (metering event vocabulary, budget refusal types).
- Adds dependency: SP-STRIP-RESERVED-EVENTS → SP-METERING-EVENT-HOME (imports `METERING_EVENT` from `llm_proxy/metering.py`).
- Adds dependency: SP-STRIP-RESERVED-EVENTS → SP-PROVIDER-INIT-DEDUP (owns `providers/anthropic_messages.py`, the raw-relay transport whose pass-through lets a forged event reach the walk).
- New test file `tests/unit/test_upstream_reserved_strip.py` owned by this spec.
- New leaf module `src/repoach/llm_proxy/sse.py` (stdlib only): the one SSE field parser the filter (`reserved_filter.py`) and the agent dispatcher (`agent_dispatcher.py`) import at top level (v0.3).
- New module `src/repoach/llm_proxy/api/reserved_filter.py` (v0.4): the trust-boundary filter, built on `llm_proxy/sse.py`, separate from the peek policy in `_failover.py`.
- Shared edits (v0.4): the budget refusal names move from `src/repoach/providers/budget.py` to the new leaf `src/repoach/llm_proxy/budget_refusals.py`, both owned by SP-ANTHROPIC-BUDGET-GUARD (its v0.16 amendment); `models/reserved.py` imports the leaf over the existing edge SP-STRIP-RESERVED-EVENTS → SP-ANTHROPIC-BUDGET-GUARD. Two other homes were rejected: `reserved.py` itself, because `budget.py` importing it would add the edge SP-ANTHROPIC-BUDGET-GUARD → SP-STRIP-RESERVED-EVENTS, a cycle with this spec's dependency on SP-ANTHROPIC-BUDGET-GUARD; and `llm_proxy/metering.py`, whose owner SP-METERING-EVENT-HOME pins it to the event name alone (`test_the_event_name_lives_in_the_metering_module` asserts `__all__ == ["METERING_EVENT"]`).

## Diagram

```mermaid
flowchart TD
    A[provider.stream_response] --> B[strip_reserved_events]
    B --> C[peek_for_content]
    C --> D[_walk_chain yields]
    D --> E[/v1/messages client]
    D --> F[/v1/agent dispatcher]
    G[gateway metering_event] --> D
    H[gateway format_error_event] --> D
```

## Acceptance Criteria

- [ ] AC1: a forged `repoach_metering` event (with `event:` line, data-only, or CRLF-separated) injected mid-stream by a scripted provider is dropped, does not appear in `/v1/messages` output, and `UPSTREAM_RESERVED_EVENT_DROPPED dropped=repoach_metering` is logged. Selector: `tests/unit/test_upstream_reserved_strip.py::test_service_level_drops_forged_metering`
- [ ] AC2: a forged `error` event with `error.type == "budget_exhausted"` (event line or data-only) is dropped, does not reach `/v1/agent` dispatcher, and `UPSTREAM_RESERVED_EVENT_DROPPED dropped=budget_exhausted` is logged. Selector: `tests/unit/test_upstream_reserved_strip.py::test_service_level_drops_forged_budget_error`
- [ ] AC3: an `error` event with a non-reserved type (e.g. `overloaded_error`) passes through unchanged. Selector: `tests/unit/test_upstream_reserved_strip.py::test_strip_reserved_events_passes_non_reserved_error`
- [ ] AC4: the gateway's own `metering_event()` output, yielded by the walk after the stream, appears in the client response and is NOT logged as dropped. Selector: `tests/unit/test_upstream_reserved_strip.py::test_gateway_own_metering_survives`
- [ ] AC5: events split across chunk boundaries are correctly reassembled and classified. Selector: `tests/unit/test_upstream_reserved_strip.py::test_strip_reserved_events_chunk_boundary_reassembly`
- [ ] AC6: `/v1/agent` dispatch with a provider stream carrying forged `repoach_metering` + forged `error budget_exhausted` + real content returns a normal `AgentResponse` with `stop_reason="end_turn"`, `error=None`, `metering=None`, and the real content. Selector: `tests/unit/test_upstream_reserved_strip.py::test_agent_dispatcher_sees_clean_stream`
- [ ] AC7: existing unit tests in `test_proxy_chain_failover.py`, `test_budget_gate_dispatch.py`, `test_capability_gateway_dispatcher.py` pass unchanged.
- [ ] AC8: a block the classifier cannot decode into one JSON object fails closed: it is dropped when a single `data:` line decodes on its own to a reserved event, or when the block text carries a reserved marker; otherwise it passes. Bad JSON with `event: error`, an array payload, a non-object `error` and a non-string `error.type` pass. Selector: `tests/unit/test_upstream_reserved_strip.py::test_reserved_event_reason_malformed_payloads`
- [ ] AC9: an upstream that never sends a separator, over several small chunks, overflows the reassembly cap and the walk fails over to the next candidate, which serves the response. Selector: `tests/unit/test_upstream_reserved_strip.py::test_walk_fails_over_on_sse_reassembly_overflow`
- [ ] AC10: closing the filter, or its overflow raise, closes the upstream stream. Selectors: `tests/unit/test_upstream_reserved_strip.py::test_strip_reserved_events_closes_upstream_stream_on_aclose`, `tests/unit/test_upstream_reserved_strip.py::test_strip_reserved_events_closes_upstream_stream_on_overflow`
- [ ] AC11: the filter and the dispatcher read SSE with one parser that follows the SSE spec (lines end at CRLF/LF/CR only, field name before the first colon, one leading space removed), and the dispatcher splits blocks at every separator form the filter cuts at. Selectors: `tests/unit/test_upstream_reserved_strip.py::test_parse_sse_fields_follows_sse_spec`, `tests/unit/test_upstream_reserved_strip.py::test_dispatcher_split_matches_filter_separator`
- [ ] AC12: a forged `repoach_metering` line behind a leading space, tab, form feed, vertical tab, U+2028 or NEL, or after a form feed / U+2028 inside an `event` or comment line, is not read as data by the dispatcher, and is dropped by the filter; conformant forged forms (no space, two spaces, tab after the colon, CR-only, CRLF) are read as metering by the dispatcher unfiltered and dropped by the filter; after the filter the dispatcher reads no metering and the real content survives. Selectors: `tests/unit/test_upstream_reserved_strip.py::test_dispatcher_ignores_non_conformant_data_lines`, `tests/unit/test_upstream_reserved_strip.py::test_dispatcher_reads_conformant_forgery_unfiltered`, `tests/unit/test_upstream_reserved_strip.py::test_filter_drops_forged_metering_before_dispatcher_parser`, `tests/unit/test_upstream_reserved_strip.py::test_agent_dispatch_never_accepts_forged_metering`
- [ ] AC13: a reserved marker inside a `data` value that decodes to a non-reserved object (model text naming `repoach_metering`) passes. Selector: `tests/unit/test_upstream_reserved_strip.py::test_reserved_event_reason_marker_inside_valid_data_passes`
- [ ] AC14: one upstream chunk carrying many tiny events and an unterminated tail just under the cap is filtered in linear time, every event kept byte-identical; one chunk whose unterminated remainder exceeds the cap yields the complete events it carries, then raises `SseReassemblyOverflowError`. Selectors: `tests/unit/test_upstream_reserved_strip.py::test_strip_reserved_events_many_tiny_events_in_one_chunk_scans_linearly`, `tests/unit/test_upstream_reserved_strip.py::test_strip_reserved_events_single_oversized_chunk_overflows`
- [ ] AC15: a JSON-escaped reserved marker (`repoach\u005fmetering`, `budget\u005fexhausted`, a fully escaped name) on a line that is not a `data` field (leading-space or leading-tab `data`, comment, `id`, unknown field), or in a `data` payload that is not a JSON object, is dropped; a JSON value with escapes but without a marker on such a line passes. Selectors: `tests/unit/test_upstream_reserved_strip.py::test_reserved_event_reason_escaped_marker_on_non_data_line`, `tests/unit/test_upstream_reserved_strip.py::test_reserved_event_reason_json_on_non_data_line_without_marker_passes`
- [ ] AC16: a candidate whose upstream sends only reserved events within `first_byte_deadline_s` is failed by the deadline (`first_byte_timeout`) and the walk serves the next candidate. Selector: `tests/unit/test_upstream_reserved_strip.py::test_first_byte_deadline_fails_over_when_only_reserved_events_arrive`
- [ ] AC17: the dispatcher's aggregator decodes an event whose JSON payload spans several `data` lines. Selector: `tests/unit/test_upstream_reserved_strip.py::test_aggregate_sse_stream_decodes_multi_line_data_payload`
- [ ] AC18: the budget refusal names have one source, `llm_proxy/budget_refusals.py`, and `GATEWAY_ERROR_TYPES` is built from it. Selectors: `tests/unit/test_upstream_reserved_strip.py::test_gateway_error_types_matches_budget_refusals`, `tests/unit/test_upstream_reserved_strip.py::test_budget_refusals_have_one_source`
- [ ] AC19: every `provider.stream_response` call in `services.py` sits inside `_open_filtered_stream`, and the primary attempt and the budget retry both open their stream through it. Selectors: `tests/unit/test_upstream_reserved_strip.py::test_services_opens_provider_streams_only_through_the_filter_helper`, `tests/unit/test_upstream_reserved_strip.py::test_primary_and_budget_retry_open_streams_through_the_filter_helper`
- [ ] AC20: a stream that drops more than 5 reserved blocks logs the first 5 drops at WARNING and one `UPSTREAM_RESERVED_EVENT_DROP_SUMMARY` line when it ends, whether it ends at stream end, by `aclose()`, by a cancel, by an overflow or by an upstream error; a stream with 5 drops or fewer logs no summary. Selectors: `tests/unit/test_upstream_reserved_strip.py::test_strip_reserved_events_caps_drop_warnings_per_stream`, `tests/unit/test_upstream_reserved_strip.py::test_strip_reserved_events_logs_drop_summary_when_stream_ends_early`, `tests/unit/test_upstream_reserved_strip.py::test_strip_reserved_events_logs_no_drop_summary_at_or_below_cap`
- [ ] AC21: a `data` payload the JSON decoder refuses with a `ValueError` other than a decode error (an integer over the interpreter's digit limit) or a `RecursionError` (deep nesting) raises nothing out of the classifier, the filter or the dispatcher: with a reserved marker it is dropped and logged, without one it is relayed byte-identical and the dispatcher skips it. Selectors: `tests/unit/test_upstream_reserved_strip.py::test_reserved_event_reason_unparseable_hostile_payload_with_marker_is_dropped`, `tests/unit/test_upstream_reserved_strip.py::test_reserved_event_reason_unparseable_hostile_payload_without_marker_is_relayed`
- [ ] AC22: a stream that ends right after a separator ending on CR (`\r\r`, `\r\n\r`) flushes the held final event at stream end: a kept event byte-identical, a forged one dropped, whole and byte by byte. Selector: `tests/unit/test_upstream_reserved_strip.py::test_strip_reserved_events_stream_ending_on_cr_separator`
- [ ] AC23: a cancel of the consumer closes the upstream stream; an upstream that raises mid-event propagates its error and the partial tail is not relayed. Selectors: `tests/unit/test_upstream_reserved_strip.py::test_strip_reserved_events_closes_upstream_on_cancel`, `tests/unit/test_upstream_reserved_strip.py::test_strip_reserved_events_propagates_upstream_error_without_flushing_partial_tail`

## Open Questions

- (none — issue #346 scope is clear)

## Amendments (v0.2, 2026-12-07: review round 3 on PR #385)

- **Fail closed on undecodable blocks.** v0.1 joined the `data:` lines with
  `\n` and treated a block whose JSON did not decode as non-reserved. A
  forged block `data: {"type":"message_start"}\ndata: {"type":"repoach_metering"}`
  does not decode as one value, so it was relayed, while a consumer that
  reads each `data:` line on its own would accept the forged event. Now:
  1. `event: repoach_metering` is reserved whatever the data says.
  2. The joined payload is classified as before when it decodes to an object.
  3. Each `data:` line is also decoded on its own; any line that decodes to
     a reserved event makes the block reserved.
  4. When the joined payload does not decode to an object and the block
     text contains a reserved marker (`repoach_metering` or one of
     `GATEWAY_ERROR_TYPES`), the block is reserved under that marker.
  A dropped block is logged by the G4 warning. Every block whose payload
  does not decode to an object also logs, at debug level,
  `UPSTREAM_SSE_MALFORMED_DATA dispatch_id=... candidate=... reserved=... error=...`
  (`reserved` is the reserved type the block is dropped under, or `None`), so a
  malformed forged event leaves an audit trace. `event: error` with bad JSON
  and no reserved marker still passes: it carries no reserved type.
- **Separator scan is incremental.** A buffer with no separator holds at most
  one trailing terminator (two characters), so after a chunk arrives the
  search resumes three characters before the old end of the buffer instead of
  at index 0. Tiny separator-free chunks up to the 1 MiB cap cost linear, not
  quadratic, scanning. A separator match that ends the buffer on a CR waits
  for the next chunk (or stream end) before the cut, since that CR may be the
  first half of a CRLF; cutting early would leave the LF at the head of the
  next event. `test_strip_reserved_events_mixed_ending_separator` runs every
  separator form whole and byte by byte and asserts the kept bytes exactly.
- **The filter closes the upstream stream.** `strip_reserved_events` awaits
  `aclose()` on the upstream stream in a `finally`, so closing the filter
  (as `peek_for_content` does on a terminal error), its overflow raise, or a
  cancel releases the provider generator at once instead of at GC.
- **The `bytes=` field of G4 counts UTF-8 bytes** (`len(evt.encode())`), not
  characters.
- **First-byte deadline contract.** The filter sits before
  `peek_for_content`, so `first_byte_deadline_s` measures the arrival of the
  first complete, kept SSE event, not the first raw upstream chunk. This is
  intended: the deadline exists to fail an upstream that produces no usable
  output; an upstream that trickles bytes without completing an event, or
  leads with a forged event, is exactly that. Legitimate transports emit
  whole events per chunk, so their timing is unchanged. Measuring the raw
  stream instead was rejected: moving the deadline out of `peek_for_content`
  changes its `stream_done` result on an empty stream (and so the
  budget-starved retry), which is outside this spec.

## Amendments (v0.3, 2026-12-07: independent verification of PR #385 at 120a590)

- **One SSE parser for the filter and the dispatcher.** The filter split
  lines on CR/LF/CRLF and required a line to start with `data:`, while the
  dispatcher stripped each block (`block.strip()`) and split lines with
  `str.splitlines`. A forged ` data: {"type":"repoach_metering",...}` (leading
  space, tab, form feed, U+2028, ...) was therefore relayed by the filter and
  read as metering by the dispatcher; the native transport keeps the leading
  space (`providers/anthropic_messages.py:197-208`). The v0.1 line-split
  decision ("the classifier and the downstream parser read the same lines")
  was true for the filter only. Now `src/repoach/llm_proxy/sse.py` holds
  `parse_sse_fields`, `decode_sse_data`, `split_sse_events` and
  `SSE_EVENT_SEPARATOR`, and both `_failover._classify_block` and
  `agent_dispatcher._parse_sse_data` / `aggregate_sse_stream` read blocks
  through them only. Parsing follows the SSE spec: lines end at CRLF, LF or
  CR only; the field name is what precedes the first `:`; one leading space
  is removed from the value; the event data is the `data` values joined by
  LF. The dispatcher now reads that joined payload (v0.2 and before: the
  first `data:` line, stripped) and no longer strips blocks or splits on
  `\n\n` only.
- **Fail closed on non-data lines.** A line that is not a `data` field
  (a comment, an `event` / `id` / `retry` field, or an unknown field name
  such as ` data`) is ignored by a conformant client but may be read as
  data by a lenient one (strip, `splitlines`). A block in which such a line
  contains a reserved marker is reserved under that marker. A marker inside
  a `data` value that decodes to a non-reserved object is model text and
  passes (NG3); the v0.2 rules are unchanged.

## Amendments (v0.4, 2026-12-07: review round 6 on PR #385 at d973faa)

- **The filter has its own module.** `strip_reserved_events`,
  `reserved_event_reason`, `SseReassemblyOverflowError`, the block
  classifier and their constants move from `api/_failover.py` to
  `api/reserved_filter.py`, built on `llm_proxy/sse.py`, so the peek
  policy and the trust-boundary filter change independently. A pure move:
  `services.py` and the tests import the new module; `_failover.py` keeps
  `peek_for_content` and `FirstByteTimeoutError` only.
- **One cut per chunk.** v0.2 cut each event off the front of the buffer
  (`buffer = buffer[match.end():]`), copying the rest of the buffer once per
  event: one large chunk packed with tiny events cost quadratic time on the
  proxy event loop. The filter now walks the chunk with an offset, yields
  each event as one slice, and keeps the unterminated remainder with a
  single slice per chunk. The cap keeps its v0.2 meaning (settled in the
  review of 598d354): it bounds the unterminated remainder, so a complete
  event, however large, passes. It is therefore checked once per chunk,
  right after that chunk's linear scan; checking the appended chunk's size
  before the scan would refuse complete events larger than the cap. The
  chunk itself is already in memory when it arrives (its size is bounded by
  the transport read), so the check before the scan would save no memory.
- **Escaped markers on non-data lines.** v0.3 matched markers on the raw
  text of a non-data line only, so ` data: {"type":"repoach\u005fmetering"}`
  (leading space plus a JSON escape) was relayed; a lenient client that
  strips the line and JSON-decodes it would read metering. Now every text
  the classifier searches for a marker (each non-data line, and the block
  text of the v0.2 rule 4 for a payload that is not a JSON object) is
  searched twice: raw, and with its JSON string escapes resolved (`\uXXXX`
  and the one-character escapes, left to right as a JSON decoder reads
  them). Resolving the escapes, rather than decoding the line as JSON,
  also catches an escaped marker in a value that is not valid JSON, and
  cannot fail. A legitimate upstream carries JSON only in `data` values,
  so no legitimate event is affected (NG3); a marker in a `data` value
  that decodes to a non-reserved object still passes (AC13).
- **One source for the budget refusal names.** `BUDGET_REFUSALS` and its
  three `REFUSAL_*` members move from `providers/budget.py` to the new
  `llm_proxy/budget_refusals.py`, a stdlib-only leaf below api, routing and
  providers, owned by SP-ANTHROPIC-BUDGET-GUARD; `budget.py` imports them
  (and still exports them), and `reserved.py` builds
  `GATEWAY_ERROR_TYPES = frozenset(BUDGET_REFUSALS)`. A new refusal type is
  filtered as soon as it is added. See "Architecture Impact" for why the
  leaf is neither `reserved.py` nor `metering.py`.
- **Log format.** The v0.2 debug line carries `reserved=...` between
  `candidate` and `error`, as the code has logged since v0.2.

## Amendments (v0.5, 2026-12-07: review round 7 on PR #385 at 125f4d7)

- **One helper opens every filtered provider stream.** The primary attempt
  of the walk and the budget retry each called `provider.stream_response`
  and wrapped the result in `strip_reserved_events` by hand, so a new
  dispatch path could open a provider stream and skip the trust boundary.
  `services.py` now has `_open_filtered_stream(provider, request, *,
  input_tokens, request_id, dispatch_id, candidate)`, which opens the
  stream and returns it wrapped; both sites call it, and a test reads the
  module's syntax tree and fails when a `stream_response` call sits
  anywhere else in `services.py`. No behaviour changes.
- **Drop warnings are capped per stream.** v0.1 logged one WARNING per
  dropped block, so an upstream sending many tiny forged blocks (a 21-byte
  `: repoach_metering` comment becomes a ~150-byte WARNING line) controlled
  the volume of WARNING logs. Each stream now logs its first
  `_LOGGED_DROPS_PER_STREAM = 5` drops with the G4 line
  `UPSTREAM_RESERVED_EVENT_DROPPED ...`, unchanged. Later drops log
  nothing on their own; when the stream ends, by stream end, `aclose()`,
  a cancel, the overflow raise or an upstream error, one WARNING line
  `UPSTREAM_RESERVED_EVENT_DROP_SUMMARY dispatch_id=... candidate=...
  dropped=<total> logged=5 suppressed=<total - 5> suppressed_bytes=...
  by_type=<type>:<count>,...` (all drops of the stream per reserved type,
  sorted by type name) records them. A stream with 5 drops or fewer logs
  no summary. Detection and the drop itself are unchanged; the
  `UPSTREAM_SSE_MALFORMED_DATA` debug line is unchanged too (debug level).
  Five keeps a whole forged sequence of the AC6 kind (metering plus
  refusal, a few events) fully logged while bounding a flood to six lines
  per stream.
- **Payloads that overflow the JSON decoder fail closed.**
  `sse.decode_json_object` caught `json.JSONDecodeError` only. A `data`
  payload with an integer over the interpreter's digit limit (4300 digits)
  makes `json.loads` raise a plain `ValueError`, and deep nesting makes it
  raise `RecursionError`. Both escaped the classifier, the filter and the
  dispatcher (measured at 125f4d7: the classifier, the filter and
  `decode_sse_data` all raised). The filter's raise reaches the walk, which
  fails the candidate before the peek and ends the relayed stream after
  it; the dispatcher's raise escapes `_parse_sse_data`. Now
  `decode_json_object` returns any `ValueError` or `RecursionError` as the
  decode error, like a `JSONDecodeError`, so the block takes the v0.2 rule
  4 path: with a reserved marker it is dropped and logged
  (`UPSTREAM_SSE_MALFORMED_DATA` names the error), without one it is
  relayed and the dispatcher skips it with its debug line. No exception
  bypasses the filter.
- **Tests only.** Separators ending the stream on CR (`\r\r`, `\r\n\r`),
  the cancel path of the stream close and an upstream error mid-event
  gain tests (AC22, AC23); the code already behaved as v0.2 states.