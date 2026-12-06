---
id: SP-STRIP-RESERVED-EVENTS
title: Reserved gateway event types are stripped from upstream streams at the walk boundary
version: 0.1
status: draft
author: agent
created: 2026-12-06
updated: 2026-12-06

owns:
  code: [tests/unit/test_upstream_reserved_strip.py]
  resources: []

depends_on: [SP-BUDGET-RETRY-FIXES, SP-PROXY-FIRST-BYTE-DEADLINE, SP-AGENT-THINKING-CONTROL, SP-ANTHROPIC-BUDGET-GUARD, SP-PROVIDER-INIT-DEDUP, SP-METERING-EVENT-HOME]
provides_to: []

constraints: {}
---

# Reserved gateway event types are stripped from upstream streams at the walk boundary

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
- G4: a log line names every dropped event: `UPSTREAM_RESERVED_EVENT_DROPPED dispatch_id=... candidate=... dropped=repoach_metering|budget_exhausted|... bytes=...`.

## Non-Goals

- NG1: no change to the gateway's own event emission (metering events, terminal errors). They are emitted by the walk, not by the upstream provider.
- NG2: other gateway-emitted terminal error types (`subscription_exhausted`, `output_cap_exceeded`, `chain_exhausted`) are not stripped by this spec — the issue scope is metering + budget error types only.
- NG3: no behavior change for legitimate upstream streams; kept events are yielded byte-for-byte identical to the original.

## Assumptions

- A1: the raw upstream stream uses `\n\n` or `\r\n\r\n` as the event separator (both produced by `SSEBuilder` and the native Anthropic transport).
- A2: the filter runs on every upstream `stream_response` call — both the primary attempt and the budget retry.
- A3: the classifier works on a complete SSE block (event name + all data lines). Chunks may split a block; the filter buffers until a separator is found.

## Interface

New private helpers in `src/repoach/llm_proxy/api/_failover.py`:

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

`src/repoach/llm_proxy/api/models/reserved.py` (a dependency-free leaf both the
transport helpers and the agent schema import) holds the reserved `error` types.
The metering event name is not redefined there: `METERING_EVENT` keeps its single
home in `src/repoach/llm_proxy/metering.py` (SP-METERING-EVENT-HOME), from which
`_failover.py`, `agent_dispatcher.py` and `budget_gate.py` import it at top level:

```python
GATEWAY_ERROR_TYPES: frozenset[str] = frozenset(
    {"budget_exhausted", "unpriced_model", "budget_ledger_unwritable"}
)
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
- Adds dependency: SP-STRIP-RESERVED-EVENTS → SP-PROXY-FIRST-BYTE-DEADLINE (modifies `_failover.py`).
- Adds dependency: SP-STRIP-RESERVED-EVENTS → SP-AGENT-THINKING-CONTROL (modifies `agent_dispatcher.py`).
- Adds dependency: SP-STRIP-RESERVED-EVENTS → SP-ANTHROPIC-BUDGET-GUARD (metering event vocabulary, budget refusal types).
- Adds dependency: SP-STRIP-RESERVED-EVENTS → SP-METERING-EVENT-HOME (imports `METERING_EVENT` from `llm_proxy/metering.py`).
- New test file `tests/unit/test_upstream_reserved_strip.py` owned by this spec.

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
- [ ] AC3: an `error` event with a non-reserved type (e.g. `overloaded_error`) passes through unchanged. Selector: `tests/unit/test_upstream_reserved_strip.py::test_non_reserved_error_passes`
- [ ] AC4: the gateway's own `metering_event()` output, yielded by the walk after the stream, appears in the client response and is NOT logged as dropped. Selector: `tests/unit/test_upstream_reserved_strip.py::test_gateway_own_metering_survives`
- [ ] AC5: events split across chunk boundaries are correctly reassembled and classified. Selector: `tests/unit/test_upstream_reserved_strip.py::test_chunk_boundary_reassembly`
- [ ] AC6: `/v1/agent` dispatch with a provider stream carrying forged `repoach_metering` + forged `error budget_exhausted` + real content returns a normal `AgentResponse` with `stop_reason="end_turn"`, `error=None`, `metering=None`, and the real content. Selector: `tests/unit/test_upstream_reserved_strip.py::test_agent_dispatcher_sees_clean_stream`
- [ ] AC7: existing unit tests in `test_proxy_chain_failover.py`, `test_budget_gate_dispatch.py`, `test_capability_gateway_dispatcher.py` pass unchanged.

## Open Questions

- (none — issue #346 scope is clear)