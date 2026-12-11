---
id: SP-METERING-EVENT-HOME
title: The metering SSE event name lives in a module below both api and routing
version: 0.1
status: approved
author: agent
created: 2026-12-06
updated: 2026-12-06

owns:
  code: [src/repoach/llm_proxy/metering.py, tests/unit/test_metering_event_home.py]
  resources: [format:metering-sse-event]

depends_on: []
provides_to: []

constraints: {}
---

# The metering SSE event name lives in a module below both api and routing

## Intent

`METERING_EVENT` (the `repoach_metering` SSE event name) is shared by the
routing budget guard, which emits it, and the api dispatcher, which reads
it back. It lives in `src/repoach/llm_proxy/metering.py`, below both the
`llm_proxy.api` and `llm_proxy.routing` packages, so neither layer imports
the other to reach the constant (#344).

## Context

Before this spec the constant was defined in
`llm_proxy/api/models/agent_v1.py:169` and imported back by
`llm_proxy/routing/budget_gate.py:42` — a routing → api upward edge,
introduced in PR #339 (SP-ANTHROPIC-BUDGET-GUARD). Every existing neutral
home belonged to another spec (`llm_proxy/core/anthropic/sse.py` is listed
by SP-USAGE-REASONING-SPLIT and SP-PROXY-LOG-CONTENT-GUARD), so the constant
gets its own module and its own spec instead of a `depends_on` edge onto an
unrelated spec. Precedent for a lazy api import from routing:
`routing/refs.py` keeps its `ResolvedModel` import local.

## Goals

- G1: `METERING_EVENT` is defined exactly once, in `llm_proxy/metering.py`,
  and both `llm_proxy.routing.budget_gate` and `llm_proxy.api.agent_dispatcher`
  import it from there.
- G2: no module under `llm_proxy/routing/` imports `llm_proxy.api` at module
  level; `repoach arch check` stays `edge-honesty: ok`.
- G3: the emitted SSE framing is unchanged (`event: repoach_metering` +
  `data:` JSON payload).

## Non-Goals

- NG1: moving the `Metering` payload model out of `api/models/agent_v1.py` —
  the api layer owns the wire schema; only the event *name* constant moves.
- NG2: refusal code names and reserved-event names (#344's other half,
  #346) — they stay deferred in SP-ANTHROPIC-BUDGET-GUARD.

## Assumptions

- A1: no consumer outside `budget_gate.py` and `agent_dispatcher.py`
  imported `METERING_EVENT` from `agent_v1` (verified by
  `grep -rn METERING_EVENT src tests`).
- A2: tests assert the wire name as the literal `repoach_metering`, so they
  need no update.

## Interface

Module `repoach.llm_proxy.metering`:

- `METERING_EVENT: str` — the SSE event name, `"repoach_metering"`.

## Behavior

- `budget_gate.metering_event(**fields)` frames `event: <METERING_EVENT>`
  plus a `data:` JSON line, dropping `None` fields — unchanged.
- `agent_dispatcher` matches the incoming SSE `event:` line against
  `METERING_EVENT` and folds the payload into the response's `metering`
  field — unchanged.

## Architecture Impact

- Adds dependency: SP-ANTHROPIC-BUDGET-GUARD -> SP-METERING-EVENT-HOME
  (`routing/budget_gate.py` imports the constant).
- Adds dependency: SP-AGENT-THINKING-CONTROL -> SP-METERING-EVENT-HOME
  (`api/agent_dispatcher.py` imports the constant).
- Removes the runtime coupling routing -> api on this constant; the only
  remaining routing -> api imports are the lazy ones in `routing/refs.py`.

## Acceptance Criteria

- [x] AC1: `pytest -q tests/unit/test_metering_event_home.py::test_the_event_name_lives_in_the_metering_module` — the constant is `"repoach_metering"` and lives in `repoach.llm_proxy.metering`.
- [x] AC2: `pytest -q tests/unit/test_metering_event_home.py::test_both_layers_import_the_same_constant_from_the_metering_module` — `budget_gate.METERING_EVENT` and `agent_dispatcher.METERING_EVENT` are the same object as `metering.METERING_EVENT`.
- [x] AC3: `pytest -q tests/unit/test_metering_event_home.py::test_routing_does_not_import_the_api_layer_at_module_level` — no module-level `repoach.llm_proxy.api` import remains in `routing/budget_gate.py`.
- [x] AC4: `pytest -q tests/unit/test_metering_event_home.py::test_the_sse_framing_still_uses_the_shared_constant` — `metering_event()` still frames `event: repoach_metering` with the JSON payload.
- [x] AC5: `repoach arch check --base origin/develop` → `edge-honesty: ok`.

## Open Questions

None.
