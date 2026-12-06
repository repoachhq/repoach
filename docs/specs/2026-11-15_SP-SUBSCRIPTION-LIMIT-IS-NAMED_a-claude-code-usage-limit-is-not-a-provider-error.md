---
id: SP-SUBSCRIPTION-LIMIT-IS-NAMED
title: A Claude Code usage limit is classified as subscription_exhausted, scoped to the provider, held until the window resets, and named in the review
version: 0.5
status: approved
author: agent
created: 2026-11-15
updated: 2026-12-06

owns:
  code: [src/repoach/llm_proxy/providers/claude_code/usage_limit.py, tests/unit/test_claude_code_usage_limit.py, tests/fixtures/claude_code/usage_limit.json]
  resources: []

depends_on: [SP-CLAUDE-CODE-FIRST-CLASS, SP-BREAKER-PROVIDER-SCOPE, SP-CHAIN-DEAD-HOP-QUARANTINE, SP-FAILOVER-SKIPS-BLOCKED-PROVIDER, SP-REVIEW-TRANSPORT-ERROR-VERDICT, SP-REVIEW-SURVIVES-TRANSPORT-FAILURES, SP-CHAIN-STATUS-DIGEST, SP-PROXY-STATE-PERSIST, SP-BUDGET-RETRY-FIXES, SP-UNIVERSAL-PROVIDERS, SP-RETRY-BACKOFF-DEDUP, SP-PROXY-FIRST-BYTE-DEADLINE, SP-PROVIDER-INIT-DEDUP, SP-UNIVERSAL-PROJECT-CONFIG, SP-UNIVERSAL-INSTALL]
provides_to: []

constraints:
  subscription_ttl_default_s: 1800
  subscription_ttl_max_s: 18000
---

# A Claude Code usage limit is `subscription_exhausted`, not `provider_error`

## Intent

When the owner's Claude Max five-hour window ran out, the `claude` CLI
answered every request with a usage-limit result. The gateway read it
as a generic `provider_error`, struck the ref three times, quarantined
`claude_code/*` for six hours and left the review gate red, hours after
the window had reset. After this spec that answer is its own reason,
`subscription_exhausted`, it holds the whole `claude_code` provider for
the time the CLI says is left (or a short default), and the review that
loses its last hop says so in words a person can act on.

## Context

Measured 2026-11-15 on `origin/develop` `5354767`.

| # | Fact | Where |
|---|---|---|
| F1 | A non-zero CLI exit whose JSON carries `is_error` becomes `cli_result_error`, which returns `OutputCapExceededError` for `api_error == max_output_tokens` and a plain `ProviderError` for everything else, the usage-limit text included | `src/repoach/llm_proxy/providers/claude_code/client.py:86-133` |
| F2 | The failover reason of a `ProviderError` that is not an `UpstreamStatusError` is `provider_error`; a real HTTP 429 would be `rate_limited` | `src/repoach/llm_proxy/api/services.py:85-120` |
| F3 | `provider_error` is neither terminal nor quarantine-class; three consecutive strikes escalate the TTL to `breaker_ttl_quarantine_s`, 21 600 s | `src/repoach/llm_proxy/routing/breaker.py:38-75`, `:122-147`; `src/repoach/llm_proxy/config/settings.py:339-348` |
| F4 | Account-class reasons (`provider_402` …) apply to every ref of the provider at once; `provider_error` is per ref, so `claude_code/opus`, `/sonnet` and `/haiku` each pay their own three strikes | `src/repoach/llm_proxy/routing/breaker.py:66-75`; SP-BREAKER-PROVIDER-SCOPE |
| F5 | The reviewers' chains end with `claude_code/<tier>` and, while OpenRouter sits at 402 and NIM hops are tripped, it is the only hop that answers; a quarantined `claude_code` means `GatewayChainExhausted` and a review `ERROR` | `chains.env:88,98,107`; SP-REVIEW-TRANSPORT-ERROR-VERDICT |
| F6 | No fixture of the usage-limit answer exists; `tests/fixtures/claude_code/` holds `max_output_tokens.json` only | `tests/fixtures/claude_code/` |
| F7 | The transport window of SP-REVIEW-SURVIVES-TRANSPORT-FAILURES retries a short outage once at the same head; a quota that resets in two hours is not a short outage | SP-REVIEW-SURVIVES-TRANSPORT-FAILURES D6 |

## Decisions (2026-11-15)

- D1. The CLI's usage-limit answer is recognised by its `api_error`
  field when the CLI sets one, else by the result text, both pinned by
  a recorded fixture (`tests/fixtures/claude_code/usage_limit.json`,
  captured by the owner at the next limit, redacted of ids). Until the
  fixture exists the module ships with the text patterns the CLI prints
  today and the test is marked as awaiting the fixture by name, red
  on the fixture's absence past 2026-11-30 (a named condition, not a
  skip).
- D2. New failover reason `subscription_exhausted`, in
  `ACCOUNT_FAULT_REASONS` (provider-scoped: one strike holds every
  `claude_code/*` ref) and in a new `SUBSCRIPTION_REASONS` set with its
  own TTL: the reset time parsed from the answer when it carries one
  (`resets at 15:00`, `try again in 2h`), else
  `breaker_ttl_subscription_s` = 1800 s, capped at 18 000 s (the window
  is five hours). Never the six-hour quarantine, never three strikes.
- D3. The direct in-process `claude_code` provider classifies the same
  answer as `ProviderAuthError`'s sibling `SubscriptionExhaustedError`
  (`retryable = False`) with the same text, so SP-REVIEW-SURVIVES-
  TRANSPORT-FAILURES does not retry it (F7).
- D4. The review that loses its last hop to this reason ends `ERROR`
  with `subscription exhausted on claude_code until 15:00 CET (the
  CLI's own answer); no metered hop configured` and the archive comment
  carries the sentence; `chain-status` and `/health` show
  `claude_code: subscription_exhausted until 15:00`.

## End state

The owner reads `review:gate` red and sees, in the job log and on the
merge request, that his subscription window is the cause and when it
ends; the gateway lets the first request through at that time, not six
hours later; and once SP-REVIEW-CHAINS-ANTHROPIC-FIRST lands, the
metered hop runs ahead of the subscription so the case stops occurring
in the gate at all.

## Easy solution rejected

Lower `breaker_quarantine_threshold` or shorten `breaker_ttl_quarantine_s`.
Rejected: both change every provider's behaviour to fix one answer that
has its own meaning and its own reset time; the quarantine thresholds
exist for dead NIM functions and bad model ids, which do heal in six
hours or never.

## Hard part

The CLI's answer is text, not a status code, and its wording has
changed across CLI releases (#288 was the same lesson for the output
cap). The classifier must be pinned to a recorded fixture, with the
patterns kept in one module and a test that fails loudly when a fixture
is missing instead of passing on an invented string.

## Goals

- G1: the usage-limit answer produces reason `subscription_exhausted`, holds every `claude_code/*` ref at once, for the parsed reset time else 1800 s, never longer than 18 000 s.
- G2: it never counts toward the three-strike quarantine escalation.
- G3: the review verdict, the archive comment, `chain-status` and `/health` name it with the time.
- G4: the in-process `claude_code` provider raises `SubscriptionExhaustedError`, not retried.

## Non-Goals

- NG1: no change to the chains (SP-REVIEW-CHAINS-ANTHROPIC-FIRST).
- NG2: no polling of the subscription's remaining quota; the CLI's answer is the only source.
- NG3: no change to how a real HTTP 429 (`rate_limited`) is treated.

## Assumptions

- A1: the CLI keeps answering the limit as a JSON result with `is_error` and a sentence that names a reset time or a wait; the fixture pins the current form.

## Interface

```python
# src/repoach/llm_proxy/providers/claude_code/usage_limit.py
USAGE_LIMIT_API_ERROR = "usage_limit_reached"

class UsageLimit(BaseModel):
    reason: Literal["subscription_exhausted"]
    resets_at: datetime | None   # the time the answer named, even when already past
    ttl_s: float                 # to resets_at, else the default hold, capped
    until: datetime              # now + ttl_s
    defaulted: bool              # no usable time: none, or one already past
    capped: bool
    message: str

def parse_usage_limit(payload: Mapping[str, Any], *, now: datetime | None = None,
                      default_hold_s: float | None = None) -> UsageLimit | None: ...
def until_phrase(limit: UsageLimit) -> str: ...        # "until 13:50 UTC (the CLI's own answer)"
def configured_default_hold_s(root: Path | None = None) -> float: ...   # [provider].subscription_hold_s

# client.py (changed): cli_result_error returns SubscriptionLimitError(message, limit=..., until=until_phrase(limit))
# exceptions.py (changed): SubscriptionLimitError(ProviderError): limit, until, resets_at, ttl_s; sentence(provider=, tail=)
# breaker.py (changed): SUBSCRIPTION_EXHAUSTED, SUBSCRIPTION_REASONS; ACCOUNT_FAULT_REASONS gains it;
#   ttl_for_reason(subscription_ttl_s=); BreakerState.hold / reason_of; wall_now() / wall_clock()
# project/config.py (changed): [provider].subscription_hold_s, 1..18000, default 1800
# providers/errors.py (changed): class SubscriptionExhaustedError(GatewayError): retryable = False; resets_at
```

Outputs: failover reason `subscription_exhausted`; log event `claude_code_subscription_exhausted` with `resets_at`; health and status lines of D4.

## Behavior

### Nominal
The CLI answers the limit at 12:00 UTC with `You've hit your 5-hour limit
· resets 1:50pm (UTC)`: the breaker holds `claude_code/*` until 13:50;
a request at 13:49 is skipped before dispatch with the reason; at 13:50
the first request is dispatched.

### Edge cases
- the answer names no time → TTL `[provider].subscription_hold_s` (1800 s by default); the review line says `until about 12:30 UTC (default; the CLI named no time)`.
- the answer names a clock time at most 900 s behind `now` (`resets 1pm` read at 13:02, clock skew, the minute the CLI rounded to) or a past `resetsAt` → the default hold; the line says `(default; the CLI named 13:00 UTC, already past)`. A clock time further behind is tomorrow's (`resets 5am` read at 6am).
- a parsed time more than five hours away → capped at 18 000 s, the cap named in the log and the line.
- `rate_limit` without `usage_limit_reached` (a temporary throttle, a capacity switch-off, an API-key 429, the 1M-context credits refusal) → not this reason; the existing classification applies.
- a metered hop exists ahead in the chain → the chain was served by it and this answer is never seen; nothing changes.

### Failure scenarios
- the CLI renames `usage_limit_reached` → the answer falls back to its first words (`You've hit your 5-hour limit`, `… weekly …`, `… Opus …`, `… Sonnet …`, `You've reached your Fable limit`); a wording outside them is `provider_error` again, and the optional re-capture below records the new form.
- `repoach.toml` is invalid → `ConfigError` names the file, as every repoach command does.

## Tests

All in `tests/unit/test_claude_code_usage_limit.py`; the breaker's wall clock is pinned in every test.

| Test | What it pins | Mutation that must turn it red |
|---|---|---|
| `::test_a_hold_counts_no_strike_and_never_shortens` | `hold` counts no strike, never shortens | count a strike in `hold` |
| `::test_a_hold_keeps_the_reason_of_a_longer_trip` | a six-hour trip keeps its reason under a shorter hold | write `_down_reason` before the extension check |
| `::test_the_default_hold_is_a_repoach_toml_key`, `::test_a_default_hold_outside_one_second_to_five_hours_is_refused` | the config key, its range, no boolean | drop `le=` |
| `::test_the_fixture_is_redacted_and_tagged_with_the_cli_version` | the redaction rule | leave a `cwd` or a `Europe/` zone in the fixture |
| `::test_fixture_answer_is_subscription_exhausted_with_the_parsed_reset` | both recorded answers, as the result object (text) and the assistant message (`resetsAt`) → reason, `resets_at`, TTL, cap | classify on `error == "rate_limit"` |
| `::test_the_reset_comes_from_resets_at_when_the_answer_carries_it` | `rate_limit_info.resetsAt` read when the text names no time | ignore `api_error_params` |
| `::test_another_cli_error_is_not_a_usage_limit` | the D2 negatives, from the CLI binary's strings | search the text instead of anchoring it |
| `::test_an_answer_without_api_error_falls_back_to_its_first_words` | 5-hour, weekly, Opus, Sonnet, Fable | drop a name |
| `::test_rate_limit_alone_is_not_the_usage_limit` | `rate_limit` is shared | accept `rate_limit` |
| `::test_a_clock_time_just_past_earns_the_default_hold` | D3 | roll every past clock time to tomorrow |
| `::test_a_zone_abbreviation_is_read_not_the_machine_zone` | `15:00 CET` on a `TZ=UTC` host | ignore the abbreviation |
| `::test_an_unreadable_reset_time_earns_the_default_hold` | `resets 25:00`, `Feb 30`, an unknown IANA zone (`Mars/Base`) name no placeable time | guess a time (an unknown zone read in the machine's zone) |
| `::test_default_and_cap` | default hold and cap, their wording | drop the cap |
| `::test_the_configured_default_hold_replaces_1800_s` | the key is read | ignore `default_hold_s` |
| `::test_the_failover_reads_the_answer_as_subscription_exhausted`, `::test_the_failover_never_reads_another_answer_as_subscription_exhausted` | the failover reason, both ways | return `provider_error` |
| `::test_holds_every_claude_code_ref_at_once` | one answer on `/opus` holds `/sonnet` and `/haiku` | hold the answering ref only |
| `::test_never_escalates_to_the_six_hour_quarantine` | three answers → TTL still the parsed one | count it in `escalated_ttl` |
| `::test_a_chain_whose_held_tail_was_filtered_names_the_hold` | the held tail is named | drop `configured_tail` |
| `::test_direct_provider_raises_not_retryable` | D3 | `retryable = True` |
| `::test_review_error_line_and_status_line_name_the_time` | D4 wording, `/health` `holds`, `chain-status` | print `provider_error` |

## Success conditions

- C1: replaying the recorded fixture through the gateway's failover path yields reason `subscription_exhausted` and a breaker TTL equal to the fixture's reset time minus the pinned clock; oracle: `chain-status` output on the fake state matches `claude_code: subscription_exhausted until <time>`.
- C2: with the fixture answered three times in a row, no `claude_code` ref is held longer than the parsed time; oracle: the remaining TTL of the three refs equals the parsed time ± 1 s.
- C3: `pytest -q tests/unit/test_breaker_provider_scope.py tests/unit/test_proxy_failover_live_reasons.py tests/unit/test_health_breaker.py` stay green with the new reason set (v0.3: `test_chain_dead_hop_quarantine.py` does not exist; SP-CHAIN-DEAD-HOP-QUARANTINE is pinned by the last two).

## Architecture Impact
- Adds dependency: SP-SUBSCRIPTION-LIMIT-IS-NAMED -> SP-CLAUDE-CODE-FIRST-CLASS (the CLI client's error builders are changed)
- Adds dependency: SP-SUBSCRIPTION-LIMIT-IS-NAMED -> SP-BREAKER-PROVIDER-SCOPE, SP-CHAIN-DEAD-HOP-QUARANTINE, SP-FAILOVER-SKIPS-BLOCKED-PROVIDER (a new provider-scoped reason with its own TTL, skipped before dispatch)
- Adds dependency: SP-SUBSCRIPTION-LIMIT-IS-NAMED -> SP-REVIEW-TRANSPORT-ERROR-VERDICT, SP-REVIEW-SURVIVES-TRANSPORT-FAILURES (named `ERROR`, not retried)
- Adds dependency: SP-SUBSCRIPTION-LIMIT-IS-NAMED -> SP-CHAIN-STATUS-DIGEST (the status line)
- v0.3 adds: SP-SUBSCRIPTION-LIMIT-IS-NAMED -> SP-PROXY-STATE-PERSIST (`usage_limit.py` reads `SUBSCRIPTION_EXHAUSTED`, `wall_now` and `wall_clock` from `routing/breaker.py`), -> SP-UNIVERSAL-PROJECT-CONFIG and SP-UNIVERSAL-INSTALL (`usage_limit.py` reads `[provider].subscription_hold_s` at the project root), and -> SP-BUDGET-RETRY-FIXES, SP-UNIVERSAL-PROVIDERS, SP-RETRY-BACKOFF-DEDUP, SP-PROXY-FIRST-BYTE-DEADLINE, SP-PROVIDER-INIT-DEDUP (the test drives `services.py`, the agent loop, the reviewer, the settings and the provider base). No spec depends on this one, so no edge of it closes a cycle: `repoach arch graph --check` still counts 27.
- No table, no cycle.

## Diagram
```mermaid
flowchart LR
    A[CLI is_error result] --> B{api_error}
    B -->|usage_limit_reached| C[subscription_exhausted]
    B -->|absent| T{starts You've hit / reached your plan limit}
    T -->|yes| C
    T -->|no| F[existing classification]
    B -->|any other value| F
    C --> R[ttl = resetsAt, else text reset, else subscription_hold_s; capped 18000 s]
    R --> D[hold claude_code/* ; skip before dispatch]
    D --> E[review ERROR names the time; status line]
```

## Acceptance Criteria
- [x] AC1: `pytest -q tests/unit/test_claude_code_usage_limit.py` → green. Today (`5354767`): the file and the fixture do not exist; `grep -rn subscription_exhausted src/` → 0. Measured 2026-11-18 on the branch: 54 passed.
- [x] AC2: `repoach arch check --base origin/develop` → `edge-honesty: ok`. Measured 2026-11-18 on the branch.
- [x] AC3: `docs/merge_gate.md` names the reason and its TTL rule next to the transport-failure section. Measured 2026-11-18 on the branch.

## Amendments (v0.3, from the implementation and its verification)

- Two error types, not one. The CLI client raises
  `SubscriptionLimitError(ProviderError)`
  (`src/repoach/llm_proxy/providers/exceptions.py`, `limit`, `until`,
  `resets_at`, `ttl_s`), because the failover and the direct provider both
  read `ProviderError`s; the agent side raises
  `SubscriptionExhaustedError(GatewayError)` (`retryable = False`,
  `resets_at`) from `DirectProvider` and from `ProxyGatewayClient`, which
  reads the new `AgentError` code `subscription_exhausted`. The review
  retry keys on the error's type name, so `incomplete_cause` is `other`
  and the `retry` job never repeats it (F7).
- `UsageLimit` also carries `until` (now + `ttl_s`), `defaulted` and
  `capped`, which the D4 wording needs.
- D1, measured 2026-11-18 (replaces "captured by the owner at the next
  limit" and the dated fixture test). The answer already exists in the
  `claude` CLI's own transcripts of the gateway's runs
  (`~/.claude/projects/-tmp-repoach-claude-code-*/*.jsonl`): 55 assistant
  entries, CLI 2.1.302 to 2.1.321, all `error: "rate_limit"`,
  `apiError: "usage_limit_reached"`, `apiErrorStatus: 429`,
  `isApiErrorMessage: true`; 45 `rateLimitType: "five_hour"` (`You've hit
  your 5-hour limit · resets 1:50pm (Europe/Paris)`, the 2026-11-15
  answer among them) and 10 `"seven_day"` (`You've hit your weekly limit ·
  resets Oct 25, 5am (Europe/Paris)` / `resets 5am (Europe/Paris)`). The
  CLI 2.1.321 binary's schema says `usage_limit_reached` carries
  `api_error_params.rate_limit_info` (which limit, `resetsAt` in epoch
  seconds) and that `rate_limit` is shared with an organisation policy, a
  temporary throttle, a capacity switch-off, an entitlement refusal and
  a 429 on an API key or a third-party cloud; its result object
  (`--output-format json`, what the gateway reads) carries `api_error`,
  `api_error_status`, `api_error_code`, `api_error_origin` and the text
  as `result`, no `api_error_params`. So: the classifier keys on
  `api_error == "usage_limit_reached"` and never on `rate_limit`; any other
  `api_error` is another answer; only an answer without `api_error` falls
  back to its first words, anchored, for the limits the binary names
  (`5-hour`, `weekly`, `Opus`, `Sonnet`, `Fable`: `v_e` labels and
  `You've reached your Fable limit.`). The reset is `resetsAt` when the
  answer carries it, else the text's `resets <time> (<IANA zone>)` with
  an optional date or zone abbreviation. The v0.3 draft's `rate_limit`
  member, its `usage limit` substring and its `|<epoch>` and `try again
  in` forms had no measured source and are gone.
- Fixture redaction rule (`tests/fixtures/claude_code/usage_limit.json`):
  one five-hour answer (CLI 2.1.321) and one weekly answer (CLI 2.1.302),
  each under the CLI's SDK wire names (`error`, `api_error`,
  `api_error_status`, `is_api_error_message`, the assistant text as
  `text`, `api_error_params.rate_limit_info` with `status`,
  `rateLimitType`, `overageStatus`, `isUsingOverage`) and tagged with its
  `cli_version`. Dropped: `sessionId`, `uuid`, `parentUuid`, `cwd`,
  `gitBranch`, `requestId`, `timestamp`, the message envelope (ids,
  usage), `quotaLimits` and `overageDisabledReason` (account state).
  Replaced: `resetsAt` by a synthetic epoch (2026-01-01 13:50 UTC,
  2026-10-25 05:00 UTC) and the text's zone by `UTC`, the clock and the
  date kept. `test_the_fixture_is_redacted_and_tagged_with_the_cli_version`
  refuses any dropped key and any `Europe/` zone. No test depends on an
  account, a machine or a date: every test pins the breaker's wall clock
  (`routing/breaker.py` `wall_now`) before the synthetic reset.
- Optional re-capture, for a maintainer whose CLI changed its answer:
  read only the entries whose `apiError` is `usage_limit_reached` from
  that maintainer's `~/.claude/projects/<gateway workdir>/*.jsonl` (or the
  `result` object of `claude -p --output-format json` at a limit), apply
  the redaction rule above field by field, print nothing else (no ids,
  paths, request ids, account fields or prompt text), and add the answer
  to `answers` with its `cli_version`. Nobody needs a subscription at its
  limit to run the tests.
- D2: the default hold is the setting the decision names, as the
  `repoach.toml` key `[provider].subscription_hold_s` (1 to 18 000 s,
  default 1800, `src/repoach/project/config.py`, documented in
  `repoach.toml.template`), read by `usage_limit.configured_default_hold_s`
  at the project root. Not a gateway `Settings` field
  `breaker_ttl_subscription_s`: every `REPOACH_*` field of the gateway's
  `Settings` must have a `.env.example` line (`test_env_example_completeness`)
  and this change writes no `.env*` file. The 18 000 s cap stays the
  constant `MAX_HOLD_S` (the window is five hours). A clock time at most
  `RESET_SKEW_S` = 900 s behind `now`, or a past `resetsAt`, earns the
  default hold, never tomorrow's time (a `resets 1pm` read at 13:02 held
  five hours in the draft). `15:00 CET` is read in CET, not the machine's
  zone. The hold is `BreakerState.hold`, which counts no strike and never
  replaces the reason of a trip that already lasts longer; it covers
  every `claude_code` ref of every configured chain
  (`ModelRouter.configured_refs_of`): SP-BREAKER-PROVIDER-SCOPE propagates
  only to the refs of the resolved chain, which holds one `claude_code`
  tier, so the other tiers would each pay one more answer.
- D4 / G3, reconciled with the rule in force (owner ruling 2026-11-17:
  the rule in force wins). SP-REVIEW-TRANSPORT-ERROR-VERDICT v0.2
  (approved 2026-10-20), G3: "any `ERROR` reviewer makes `final_verdict =
  ERROR`; the forge sees no write (reviews, inline comments, refuted
  sentinels, archive)", pinned by its AC2 and AC6. So no archive comment
  carries the sentence: G3 of this spec is met by the review verdict's
  summary, `[parse_failed:TRANSPORT] provider refused, not retried —
  SubscriptionExhaustedError: subscription exhausted on claude_code until
  13:50 UTC (the CLI's own answer); …`, the `review pr` JSON and the job
  log, by `chain-status` and by `/health`. Its tail is `no metered hop
  configured` on the direct provider, which has no chain, and `every hop
  ahead of it in the chain failed or was skipped` from the gateway, where
  the chain may hold metered hops that failed. A hold set by an earlier
  answer reads `(held since the CLI's answer)`. Because `resolve_chain`
  drops a held ref, the gateway reads the configured chain's last ref
  (`ModelRouter.configured_tail`), both before dispatch (the 502 detail
  becomes `{"error": "subscription_exhausted", "message": …}`, which the
  agent dispatcher answers as that error) and after the walk.
- Edges. No module owned by a spec this one depends on imports
  `usage_limit.py`: each of them already reaches back to the owners of
  `services.py`, `breaker.py` and `chain_status.py`, so such an import
  would be a new cycle. The reason string, the wall clock and its
  `HH:MM zone` wording live in `routing/breaker.py`; the CLI client words
  `until` with `until_phrase` and stores it on `SubscriptionLimitError`,
  which composes the sentence and imports nothing of `usage_limit.py`;
  `services.py` words the held sentence with `wall_clock`; `/health`
  (`routes.py`) builds the `holds` with `hold_statuses` and
  `chain-status` prints their `line`.
- `/health` gains `holds`, one entry per held provider (`provider`,
  `reason`, `until`, `line`); `chain-status` prints the same line and no
  `quarantined` line for a held ref.

## Amendments (v0.4, 2026-12-02: merged with SP-ANTHROPIC-BUDGET-GUARD)

`develop` gained SP-ANTHROPIC-BUDGET-GUARD (PR #339) after v0.3. Both
behaviours are kept; where they overlap, the budget guard's names and
structure win. What changes in this spec's reading:

- Edge case "a metered hop exists ahead in the chain": true only while
  the guard admits it. A metered hop skipped for `budget_exhausted`,
  `unpriced_model` or `budget_ledger_unwritable` under the default
  `on_exhausted = next_hop` lets the walk reach the `claude_code` tail;
  if that tail answers its usage limit, the walk ends
  `subscription_exhausted` with the gateway tail `every hop ahead of it in
  the chain failed or was skipped`. Under `on_exhausted = refuse` the
  budget refusal ends the walk first and this answer is never seen.
- `AgentError.code` lists `budget_exhausted`, `unpriced_model`,
  `budget_ledger_unwritable` and `subscription_exhausted`.
  `ProxyGatewayClient` maps the budget codes through `REFUSAL_ERRORS`
  first, then `subscription_exhausted` to `SubscriptionExhaustedError`.
- `GatewayError` now carries the upstream `status` (budget guard D11).
  The direct provider's `SubscriptionExhaustedError` keeps the CLI's
  429, so `failed_call_is_billed` books no spend for it; pinned by
  `test_direct_provider_raises_not_retryable`.
- A failover that strikes (`reason not in NO_TRIP_REASONS`, which now
  also holds `invalid_request`) trips the breaker with `hold_s` from the
  error's `ttl_s`, so the hold of D2 is unchanged.
- `/health` carries both `budget` and `holds`; `chain-status` prints
  `proxy: reachable`, then the `budget:` line, then one hold line per
  held provider, then the breaker lines without the held refs.

## Amendments (v0.5, 2026-12-06: SP-SUBSCRIPTION-HOLD-FOLLOWUPS)

`hold_statuses` and `status_line` moved from `providers/claude_code/usage_limit.py`
to `routing/breaker.py` (next to `wall_clock`). `routes.py` now imports
them from the routing package. The edge `routes.py -> usage_limit.py` is
gone; `routes.py` already depended on the routing package. `usage_limit.py`
keeps only CLI answer parsing (`parse_usage_limit`, `UsageLimit`,
`until_phrase`, `hold_sentence`, config access). No behavior change.

## Open Questions
- None. Decided by the owner on 2026-11-15: Q1 (default hold when the CLI names no time) — 1800 s, capped at 18 000 s; Q2 (the fixture) — recorded, never invented. On 2026-11-17 the owner ruled that repoach serves everyone, so no test, fixture or oracle depends on the owner's account, machine or calendar: the fixture is taken from the CLI transcripts that already exist (D1 amendment), not from a capture at the next limit.
