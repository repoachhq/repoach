---
id: SP-WALK-ACCUMULATOR
title: Per-walk accumulator owns the metering events and the first refusal of one chain walk
version: 0.2
status: approved
author: agent
created: 2026-12-06
updated: 2026-12-06

owns:
  code: [tests/unit/test_walk_accumulator.py]
  resources: []

depends_on: [SP-BUDGET-RETRY-FIXES]
provides_to: []

constraints: {}

---

# Per-walk accumulator owns the metering events and the first refusal of one chain walk

## Amendment (0.2, 2026-12-06): approved

Approved by the owner on 2026-12-06 (draft, then reviewed, then approved).
The implementation shipped in #384.

## Intent

`ClaudeProxyService._walk_chain` (`src/repoach/llm_proxy/api/services.py`) threads three pieces of hand-managed state through its 400+ line body: a list of `metering_events` (`list[str]`), a parallel list of `retry_events` for the budget-retry path, and a single `first_refusal: GuardRefusal | None`. The module-level helper `_keep_event(events, event)` appends to whichever list is in scope. This refactor replaces the two lists and the free function with one small per-walk object (`_WalkAccumulator`) that owns the events, the first refusal, and the iteration protocol. No behavior change — the same metering events and the same refusal fallback are yielded in the same order.

## Context

- The dispatch specs (`SP-BUDGET-RETRY-FIXES`, `SP-CHAIN-REQUEST-BUDGET`, `SP-ANTHROPIC-BUDGET-GUARD`, `SP-FAILOVER-SKIPS-BLOCKED-PROVIDER`) collectively own the walk logic in `services.py`; `SP-BUDGET-RETRY-FIXES` lists `services.py` in `owns.code`.
- `_walk_chain` is an async generator whose outer caller is `_stream_with_failover`. The walk is entered once per `/v1/messages` request.
- Every billed attempt of the walk is settled into a `repoach_metering` SSE event; all events are yielded before the walk ends (after the served stream, or before the terminal error) so the client's turn cost sums every one (SP-ANTHROPIC-BUDGET-GUARD D2).
- A guard refusal that does NOT end the chain (`refuse=False`) is remembered as the first refusal; when a later hop serves, the walk yields that refusal's `fallback_event` naming the serving hop (SP-ANTHROPIC-BUDGET-GUARD D3). A refusal with `refuse=True` ends the walk immediately and yields its `stop_message`.

## Goals

- G1: introduce `_WalkAccumulator` in `services.py` (near `_MeteredSlot`) with `keep(event: str | None)`, `note_refusal(refusal: GuardRefusal)`, and `__iter__` yielding kept events in settlement order.
- G2: replace the local `metering_events: list[str]`, `retry_events: list[str]`, `first_refusal: GuardRefusal | None` and the `_keep_event` free function with a single `acc = _WalkAccumulator()` in `_walk_chain`.
- G3: change `_retry_with_more_budget` to take an optional `acc: _WalkAccumulator | None = None` instead of `metering_events: list[str] | None = None`, and call `acc.keep(event)` internally — eliminating the local `retry_events` list and the post-retry `metering_events.extend(retry_events)` merge.
- G4: the walk's event yields (`for event in metering_events:`, `for event in (*metering_events, *retry_events):`) become `for event in acc:` — the iteration order is unchanged because the retry event is kept into the same accumulator after the primary events.
- G5: the first-refusal access (`if first_refusal is not None:`) becomes `if acc.first_refusal is not None:`; assignment (`if first_refusal is None: first_refusal = refusal`) becomes `acc.note_refusal(refusal)`.

## Non-Goals

- NG1: no behavior change — the same SSE events are yielded in the same order, the same refusal semantics apply, the same hop-breakdown logging and breaker strikes occur.
- NG2: no change to `_MeteredSlot`, `GuardRefusal`, `MeteredCall`, `_settle_peek`, `_fail_metered`, or the budget guard's `BudgetRefusal.fallback_event`.
- NG3: no new public API, no new settings, no new log event names.
- NG4: no change to the three acceptance test files (`test_budget_gate_dispatch.py`, `test_proxy_budget_retry.py`, `test_proxy_dispatch_total_budget.py`) — they must pass unchanged.

## Assumptions

- A1: `_keep_event` is called only from `_walk_chain` (verified: grep shows 5 call sites, all inside `_walk_chain`). Removing it is safe.
- A2: `_retry_with_more_budget` is called only from `_walk_chain` (verified: one call site inside the `budget_retry_enabled` block). Its signature can be changed.
- A3: The walk never runs concurrently with another walk in the same object — `_stream_with_failover` creates a fresh `_MeteredSlot` per call; the accumulator is per-walk, so no cross-walk sharing exists.

## Interface

`src/repoach/llm_proxy/api/services.py`, new private class on `ClaudeProxyService`'s module (not a method):

```python
class _WalkAccumulator:
    """Per-walk state of one chain walk: the metering events of every settled call and the first guard refusal.

    Replaces the hand-threaded `metering_events: list[str]`, `retry_events: list[str]`,
    `first_refusal: GuardRefusal | None`, and the `_keep_event` free function with a
    single object that owns the collection, the first-refusal semantics, and the
    iteration protocol.
    """

    def __init__(self) -> None: ...

    def keep(self, event: str | None) -> None:
        """Keep a settled call's metering event; `None` is ignored."""
        ...

    def note_refusal(self, refusal: GuardRefusal) -> None:
        """Remember the first refusal only; later refusals are already named in the hop breakdown."""
        ...

    def __iter__(self) -> Iterator[str]:
        """Iterate the kept metering events in settlement order."""
        ...
```

Signature change to `_retry_with_more_budget` (still private, still only called from `_walk_chain`):

```diff
-    async def _retry_with_more_budget(
-        self,
-        *,
-        candidate: ResolvedModel,
-        provider: BaseProvider,
-        attempt_request: MessagesRequest,
-        input_tokens: int,
-        dispatch_id: str,
-        attempt_index: int,
-        deadline: float,
-        metering_events: list[str] | None = None,
-    ) -> PeekResult | None:
+    async def _retry_with_more_budget(
+        self,
+        *,
+        candidate: ResolvedModel,
+        provider: BaseProvider,
+        attempt_request: MessagesRequest,
+        input_tokens: int,
+        dispatch_id: str,
+        attempt_index: int,
+        deadline: float,
+        acc: _WalkAccumulator | None = None,
+    ) -> PeekResult | None:
```

No other public or private signatures change.

## Behavior

### Nominal

- `_walk_chain` constructs `acc = _WalkAccumulator()` at entry.
- Every call to `slot.settle()`, `_fail_metered()`, `_settle_peek()` pipes its event through `acc.keep(...)` instead of `_keep_event(metering_events, ...)`.
- A non-refusing guard refusal (`refusal.refuse is False`) is passed to `acc.note_refusal(refusal)`. If `acc.first_refusal` was already set, the call is a no-op — the first refusal wins.
- A refusing guard refusal (`refusal.refuse is True`) yields all accumulated events (`for event in acc: yield event`) then yields the terminal error — unchanged order.
- On primary success: if `acc.first_refusal` is set, yield its `fallback_event`; then yield stream chunks; finally `acc.keep(slot.settle())` and `for event in acc: yield event`.
- On budget-starved peek with retry enabled: call `_retry_with_more_budget(..., acc=acc)`. The retry's event (if any) is kept into `acc` inside the helper. On retry success: if `acc.first_refusal` is set, yield its `fallback_event`; then yield retry chunks; finally `for event in acc: yield event` (primary events + retry event, same order as the old `(*metering_events, *retry_events)`).
- On walk exhaustion: `acc.keep(slot.settle())` then `for event in acc: yield event` — same final yield as before.

### Edge cases

- A retry that returns `None` (no enlargement possible, or deadline exceeded, or guard refusal): the retry helper keeps no event (returns `None` before any dispatch), so `acc` is unchanged — the loop continues to the next chain candidate exactly as before.
- A retry that raises: the helper's `except BaseException` re-raises after `metered.finish()` if needed; no event is kept because the call never reached settlement — the walk propagates the exception unchanged (the `finally` in `_stream_with_failover` settles the slot).

### Failure scenarios

- None new. All existing exception paths (`TimeoutError`, provider exceptions, `BaseException` in the retry) continue to settle the slot via the same helpers and yield the same final events.

## Architecture Impact

- `services.py` is owned by `SP-BUDGET-RETRY-FIXES` (`owns.code`); this spec's `depends_on: [SP-BUDGET-RETRY-FIXES]` authorizes editing it. No new cross-owner import is introduced: `Iterator` from `collections.abc` is already imported (`AsyncIterator`, `Callable` are present); `GuardRefusal` is already defined in the same file.
- New / changed coupling, cycles, or shared state: none — this is a pure in-function code motion. The accumulator is local to one `_walk_chain` call; it does not escape the generator.

## Diagram

```mermaid
flowchart TD
    A[_walk_chain entry] --> B[acc = _WalkAccumulator()]
    B --> C[loop over chain candidates]
    C --> D{guard refusal?}
    D -- refuse=True --> E[for event in acc: yield event]
    E --> F[yield terminal error]
    F --> G[return]
    D -- refuse=False --> H[acc.note_refusal(refusal)]
    H --> C
    C --> I[dispatch attempt]
    I --> J[peek or retry]
    J --> K[acc.keep(settled event)]
    K --> L{success?}
    L -- yes --> M[if acc.first_refusal: yield fallback]
    M --> N[yield stream chunks]
    N --> O[acc.keep(slot.settle())]
    O --> P[for event in acc: yield event]
    P --> G
    L -- budget-starved --> Q[_retry_with_more_budget(acc=acc)]
    Q --> K
    L -- no --> R[next candidate]
    R --> C
    C -- exhausted --> S[acc.keep(slot.settle())]
    S --> T[for event in acc: yield event]
    T --> G
```

## Acceptance Criteria

- [ ] AC1: unit — new file `tests/unit/test_walk_accumulator.py::test_keep_ignores_none_and_appends_strings`. Constructs `_WalkAccumulator()`, calls `keep(None)`, `keep("event-1")`, `keep("event-2")`, asserts `list(acc) == ["event-1", "event-2"]`. Fails today because the class does not exist.
- [ ] AC2: unit — same file `tests/unit/test_walk_accumulator.py::test_note_refusal_keeps_only_first`. Constructs `_WalkAccumulator()`, calls `note_refusal(r1)`, `note_refusal(r2)`, asserts `acc.first_refusal is r1`. Fails today (class absent).
- [ ] AC3: unit — same file `tests/unit/test_walk_accumulator.py::test_iteration_order_matches_settlement_order`. Calls `keep` in the order of three settlements (primary attempt, retry attempt, final slot.settle), iterates `acc`, asserts order equals call order. Fails today.
- [ ] AC4 (structural): unit — same file `tests/unit/test_walk_accumulator.py::test_walk_chain_keeps_no_hand_threaded_event_list`. Inspects the source of `ClaudeProxyService._walk_chain` (`inspect.getsource`) and asserts it declares neither `metering_events: list[str]` nor `first_refusal: GuardRefusal | None` and calls no `_keep_event`; also asserts `inspect.signature(ClaudeProxyService._retry_with_more_budget)` has an `acc` parameter and no `metering_events` parameter, and that the module no longer defines `_keep_event`. Fails today.
- [ ] AC5 (regression, unmodified): the full pre-existing `tests/unit/test_budget_gate_dispatch.py`, `tests/unit/test_proxy_budget_retry.py`, and `tests/unit/test_proxy_dispatch_total_budget.py` suites stay green with zero edits — proving the accumulator reproduces every observable event sequence byte-for-byte.
- [ ] AC6: `ruff check` + `ruff format --check` green; zero inline comments (SP-NO-INLINE-COMMENTS-GATE) and no `# noqa` anywhere in the diff; full `pytest tests/unit` green.

## Open Questions

None.
