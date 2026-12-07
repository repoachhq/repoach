---
id: SP-SUBSCRIPTION-HOLD-FOLLOWUPS
title: "Subscription-hold follow-ups from #347: presentation beside the breaker, a typed held-chain error, narration out of the walk, TTL paired to its error"
version: 0.2
status: approved
author: agent
created: 2026-12-06
updated: 2026-12-07

owns:
  code: []
  resources: []

depends_on: [SP-SUBSCRIPTION-LIMIT-IS-NAMED, SP-PROXY-STATE-PERSIST, SP-BUDGET-RETRY-FIXES, SP-AGENT-THINKING-CONTROL]
provides_to: []

constraints: {}
---

# Subscription-hold follow-ups from #347

## Amendment (0.2, 2026-12-06): approved

Approved by the owner on 2026-12-06. The implementation ships in #387.

## Intent

PR #347 introduced the `subscription_exhausted` failover reason and its provider-scoped hold. The review deferred five structural follow-ups to keep that PR to one concern (issue #349). This spec records and drives those follow-ups:

1. Health presentation (`hold_statuses`, `status_line`) lives in the provider module but is generic breaker output; move it next to the breaker in `routing/breaker.py`.
2. The dispatcher parses an `HTTPException` detail dict to detect a subscription hold; raise a typed `ChainHeldError` from the service and catch that instead.
3. `_walk_chain` recomputes the configured tail, queries the breaker and formats the exhaustion sentence; extract that into `_exhaustion_cause(chain, request)`.
4. `_trip_breaker` takes `hold_s` as a caller-supplied parameter; it should derive the TTL from the `SubscriptionLimitError` itself, or fail when a subscription reason arrives without one, instead of silently using the default TTL.
5. Add dispatcher tests covering the subscription branch (`test_dispatcher_maps_subscription_detail_to_agent_error`), the `failure.type` branch, and a non-matching `HTTPException` being re-raised.

## Context

Measured 2026-12-06 on `origin/develop` `f5779d2`.

| # | Fact | Where |
|---|---|---|
| F1 | `hold_statuses` and `status_line` are defined in `providers/claude_code/usage_limit.py` (lines 352–410) and imported by `api/routes.py` line 13 to build `/health` holds. | `src/repoach/llm_proxy/providers/claude_code/usage_limit.py:352-410`, `src/repoach/llm_proxy/api/routes.py:13,261` |
| F2 | The pre-flight 502 in `services.py` raises `HTTPException(status_code=502, detail={"error": SUBSCRIPTION_EXHAUSTED, "message": ...})`; the dispatcher catches `HTTPException` and parses `detail` (lines 120–125). | `src/repoach/llm_proxy/api/services.py:481`, `src/repoach/llm_proxy/api/agent_dispatcher.py:120-125` |
| F3 | `_walk_chain` ends with inline tail narration (lines 1396–1399): it calls `configured_tail`, compares against the last chain ref, and formats the sentence via `_subscription_hold_sentence`. | `src/repoach/llm_proxy/api/services.py:1396-1399` |
| F4 | `_trip_breaker` takes `hold_s: float | None = None` (line 615) and passes it to `ttl_for_reason(subscription_ttl_s=hold_s)` (line 660). The only call site passing a value is the generic exception handler (lines 1239–1250) where `hold_s = exc.ttl_s` is extracted from a `SubscriptionLimitError`. | `src/repoach/llm_proxy/api/services.py:615,660,1239-1250` |
| F5 | The dispatcher tests (`test_capability_gateway_dispatcher.py`) exercise the success paths but do not cover the subscription detail branch, the SSE `failure.type` branch, or a non-matching `HTTPException` re-raise. | `tests/unit/test_capability_gateway_dispatcher.py` |
| F6 | The wall clock (`wall_now`, `wall_clock`) lives in `routing/breaker.py` (lines 87–98). | `src/repoach/llm_proxy/routing/breaker.py:87-98` |

## Goals

- G1: `hold_statuses` and `status_line` live in `routing/breaker.py` next to `wall_clock`; `routes.py` imports them from the routing package; `usage_limit.py` keeps only CLI answer parsing.
- G2: A typed `ChainHeldError(HTTPException)` carries the hold sentence in a `hold_message` attribute; the service raises it on pre-flight exhaustion; the dispatcher catches it by type.
- G3: `_exhaustion_cause(chain, request) -> str | None` is a dedicated helper; `_walk_chain` calls it.
- G4: `_trip_breaker(..., exc: BaseException | None = None)` derives the hold TTL from `exc.ttl_s` when `reason in SUBSCRIPTION_REASONS`, or raises `ValueError` if `exc` is not a `SubscriptionLimitError`.
- G5: each of the three dispatcher branches has its own passing test, `test_dispatcher_maps_subscription_detail_to_agent_error` being the `ChainHeldError` one.

## Non-Goals

- NG1: no change to the wire format of the pre-flight 502 (`{"error": "subscription_exhausted", "message": ...}` with `Retry-After`).
- NG2: no change to `/health` holds shape or `chain-status` output.
- NG3: no new failover reason; TTL values (default 1800 s, cap 18000 s) unchanged.
- NG4: the nits from #347's digest not listed in #349 (malformed holds, `configured_refs_of` unit test, `reset_time` zone parametrization) remain out of scope.

## Assumptions

- A1: the only call site for `_trip_breaker` with a subscription reason is the generic exception handler in `_walk_chain`, which always has the `SubscriptionLimitError` available as `exc`.
- A2: `routes.py` already imports from `repoach.llm_proxy.routing` (`RoutingTable`, `Tier`, `get_breaker`); adding `hold_statuses` there introduces no new cross-owner edge.
- A3: `agent_dispatcher.py` already imports from `.services` (`ClaudeProxyService`); adding `ChainHeldError` to that import introduces no new edge.

## Interface

```python
# routing/breaker.py (additions)
def status_line(provider: str, until: datetime) -> str:
    """Return the chain-status and /health line: claude_code: subscription_exhausted until 15:00 CET."""

def hold_statuses(
    entries: Iterable[tuple[str, str, float]], *, now: datetime | None = None
) -> list[dict[str, str]]:
    """Return one hold per provider held for SUBSCRIPTION_EXHAUSTED, as /health lists it."""

# services.py (addition)
class ChainHeldError(HTTPException):
    """A chain exhausted before dispatch whose configured tail is held for a subscription limit.

    Carries the SP-SUBSCRIPTION-LIMIT-IS-NAMED D4 sentence in ``hold_message`` so the dispatcher maps it without
    parsing the HTTP detail dict; on the wire it is the same 502 with
    ``{"error": "subscription_exhausted", "message": ...}``.
    """
    def __init__(self, *, message: str, headers: dict[str, str] | None = None) -> None:
        ...

    hold_message: str

# services.py (changed signature)
def _trip_breaker(
    self,
    candidate: ResolvedModel,
    reason: str,
    *,
    chain: list[ResolvedModel] | None = None,
    exc: BaseException | None = None,
) -> None:
    ...

# services.py (new method)
def _exhaustion_cause(
    self, chain: list[ResolvedModel], original_request: MessagesRequest
) -> str | None:
    """Return the subscription-hold sentence an exhausted walk ends with, else None."""
    ...
```

## Behavior

### Nominal

1. A `claude` CLI usage-limit answer arrives. The failover classifies it as `subscription_exhausted`. The exception handler passes the exception through to `self._trip_breaker(candidate, SUBSCRIPTION_EXHAUSTED, chain=chain, exc=exc)`.
2. `_trip_breaker` sees `reason in SUBSCRIPTION_REASONS`, checks `isinstance(exc, SubscriptionLimitError)`; if not, logs the bound exc with the reason and raises `ValueError`; otherwise calls `self._hold_provider(ref, reason, exc.ttl_s)` and returns early.
3. On a later request whose pre-flight finds no dispatchable candidate and whose configured tail is held for a subscription limit, `create_message` builds the hold sentence via `_subscription_hold_sentence` and raises `ChainHeldError(message=subscription, headers=retry_after)`. FastAPI renders the same 502 body.
4. The agent dispatcher catches `ChainHeldError`, returns `_subscription_response(request, exc.hold_message, started_ms)` with `AgentError.code = subscription_exhausted`.
5. If the walk exhausts its chain (not on the dispatch budget) and no candidate in it answered a usage limit, `_walk_chain` calls `self._exhaustion_cause(chain, original_request)`. The helper returns a sentence only when the walked chain does not end on the configured tail (e.g. the tail was filtered out as held) and that tail is held for a subscription limit; `_walk_chain` yields it as an in-band SSE `error` event with `type = subscription_exhausted`. The dispatcher's `failure.type` branch maps it to the same `AgentError`.
6. `/health` calls `hold_statuses(breaker_entries)` from the routing package, which groups by provider and picks the longest remaining TTL, returning `{"provider", "reason", "until", "line"}` where `line` uses `status_line` (which uses `wall_clock`).

### Edge cases

- If `_trip_breaker` is called with a subscription reason but `exc` is `None` or not a `SubscriptionLimitError`, it raises `ValueError("subscription reason ... arrived without a SubscriptionLimitError")`. Raised mid-walk, it propagates out of the SSE generator and aborts the stream — a programming error, not a recoverable path.

### Failure scenarios

- A usage-limit answer whose reset time is already past (`defaulted=True`) still holds for the default TTL; `_hold_provider` receives the capped `ttl_s`.
- The breaker disabled (`breaker_enabled=false`): `_trip_breaker` returns early, no hold, no exception — pre-flight sees no tripped refs and dispatches normally.

## Architecture Impact

- Removes cross-owner edge: `api/routes.py` -> `providers/claude_code/usage_limit.py` (the `hold_statuses` import).
- `api/routes.py` already depends on `repoach.llm_proxy.routing`; importing `hold_statuses` from the same package introduces no new edge.
- `routing/breaker.py` (owned by SP-PROXY-STATE-PERSIST) gains two presentation functions; they use only `Iterable`, `datetime`, `timedelta`, and local symbols (`SUBSCRIPTION_EXHAUSTED`, `wall_clock`, `wall_now`).
- `agent_dispatcher.py` catches a typed exception from `.services` (already imported).
- No new cycle.

## Diagram

```mermaid
flowchart LR
    subgraph Routing [routing/breaker.py]
        WB[wall_now / wall_clock]
        HS[hold_statuses]
        SL[status_line]
    end
    API[api/routes.py] -->|import| HS
    HS -->|calls| SL
    API -.->|no longer imports| Usage[providers/claude_code/usage_limit.py]
    Svc[api/services.py] -->|raise| CH[ChainHeldError]
    Disp[api/agent_dispatcher.py] -->|catch| CH
    Svc -->|"_trip_breaker(exc=)"| Exc[SubscriptionLimitError.ttl_s]
    Walk[_walk_chain] -->|calls| EC[_exhaustion_cause]
```

## Acceptance Criteria

- [ ] AC1: `pytest -q tests/unit/test_health_breaker.py::test_hold_statuses_groups_by_provider_and_names_the_longest tests/unit/test_health_breaker.py::test_hold_statuses_is_empty_without_a_subscription_hold tests/unit/test_claude_code_usage_limit.py::test_review_error_line_and_status_line_name_the_time` → green; `grep -rn "hold_statuses\|status_line" src/repoach/llm_proxy/providers/` → 0 hits.
- [ ] AC2: `pytest -q tests/unit/test_capability_gateway_dispatcher.py::test_dispatcher_maps_subscription_detail_to_agent_error tests/unit/test_capability_gateway_dispatcher.py::test_dispatcher_maps_in_band_subscription_error_to_agent_error tests/unit/test_capability_gateway_dispatcher.py::test_dispatcher_reraises_non_matching_http_exception` → green (one test each: `ChainHeldError` branch, SSE `failure.type` branch, non-matching `HTTPException` re-raised).
- [ ] AC3: `pytest -q tests/unit/test_claude_code_usage_limit.py::test_a_chain_whose_held_tail_was_filtered_names_the_hold tests/unit/test_health_breaker.py::test_exhaustion_cause_returns_none_for_empty_chain_or_when_last_ref_is_tail tests/unit/test_health_breaker.py::test_exhaustion_cause_returns_none_when_the_lost_tail_is_not_held tests/unit/test_health_breaker.py::test_exhaustion_cause_returns_none_when_the_lost_tail_is_held_for_another_reason tests/unit/test_health_breaker.py::test_exhaustion_cause_names_the_held_tail_the_chain_lost` → green (exercises the extracted `_exhaustion_cause` helper).
- [ ] AC4: `pytest -q tests/unit/test_health_breaker.py::test_trip_breaker_derives_the_hold_from_the_subscription_error tests/unit/test_health_breaker.py::test_trip_breaker_fails_a_subscription_reason_without_its_error tests/unit/test_health_breaker.py::test_trip_breaker_disabled_ignores_subscription_reason_without_error` → green.
- [ ] AC5: `repoach arch check --base origin/develop` → `edge-honesty: ok`.

## Open Questions

- None. All follow-ups are structural and scoped by issue #349.