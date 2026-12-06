---
id: SP-ANTHROPIC-BUDGET-GUARD
title: Every metered Anthropic call is priced, summed against a configured budget, and refused by name when the budget is reached
version: 0.14
status: approved
author: agent
created: 2026-11-15
updated: 2026-12-06

owns:
  code: [src/repoach/providers/budget.py, src/repoach/providers/prices.py, src/repoach/llm_proxy/routing/budget_gate.py, src/repoach/cli/budget_cmds.py, tests/unit/test_budget_guard.py, tests/unit/test_budget_window.py, tests/unit/test_budget_gate_dispatch.py, tests/unit/test_budget_gemini.py, tests/unit/test_prices_current_models.py, tests/unit/test_anthropic_key_kind.py, tests/integration/test_budget_exhausted_names_the_refusal.py]
  resources: [db:table:anthropic_spend, format:budget-refusal-line]

depends_on: [SP-USAGE-LEDGER, SP-PROVIDER-DIRECT-ANTHROPIC, SP-UNIVERSAL-PROVIDERS, SP-BREAKER-PROVIDER-SCOPE, SP-FAILOVER-SKIPS-BLOCKED-PROVIDER, SP-CREDITS-CHECK, SP-CHAIN-STATUS-DIGEST, SP-REVIEW-TRANSPORT-ERROR-VERDICT, SP-PROXY-STATE-PERSIST, SP-UNIVERSAL-INSTALL, SP-DB-PATH-XDG, SP-PROVIDER-INIT-DEDUP, SP-PROXY-FIRST-BYTE-DEADLINE, SP-ORCH-DOCSTRING, SP-RETRY-BACKOFF-DEDUP, SP-BUDGET-RETRY-FIXES, SP-PROVIDER-TRANSPORT-SPI, SP-DIRECT-ANTIGRAVITY-ROUTE, SP-METERING-EVENT-HOME]
provides_to: []

constraints:
  budget_default_usd: 0
  budget_warn_ratio: 0.8
  prices_read_on: 2026-11-15
  prompt_estimator_chars_per_token: 3.0   # 0.14, calibrated 2026-12-06 (0.9 shipped 3.2)
---

# Every metered Anthropic call is priced, summed against a budget, and refused by name when the budget is reached

## Amendment (0.14, 2026-12-06): METERING_EVENT moves below api and routing

#344: `METERING_EVENT` now lives in `src/repoach/llm_proxy/metering.py`,
owned by SP-METERING-EVENT-HOME; `routing/budget_gate.py` imports it from
there instead of from `api/models/agent_v1.py`, so the routing layer no
longer imports upward. The emitted SSE framing is unchanged. This spec
declares the new `depends_on` edge.

## Amendment (0.14, 2026-12-06): the prompt estimator is calibrated on the vendor tokenizer

Closes #342, resolves NG6. Measured 2026-12-06 with the vendor tokenizer
`cl100k_base` (`ENCODER`, `src/repoach/llm_proxy/core/anthropic/tokens.py:8`,
the same oracle the gateway's `get_token_count` counts with) over 1114
repository files of the shapes a review sends (`prompts/review/*.md`,
`src/repoach/**/*.py`, `docs/specs/*.md`, `tests/**/*.py`,
`.github/workflows/*.yml`, `chains.env`, `README.md`, `pyproject.toml`,
`repoach.toml`):

- raw characters per `cl100k_base` token: min 3.221, median 3.926 — the 0.9
  rule of 3.2 left only a 0.7 % margin on the densest file;
- each file wrapped as one request (system = `prompts/review/architect_0.5.1.md`,
  one tool, one user message): `ceil(chars / 3.2)` over the gateway's
  overhead-inclusive `get_token_count` ran at min 1.076, median 1.306;
- adversarial shapes no character ratio covers: minified JSON 2.13, URL
  lists 2.39, hex 2.67, base64 1.40, CJK 1.00 characters per token — those
  stay bounded by the in-flight overshoot rule of 0.10, not by the estimate.

Real `usage.input_tokens` could not be measured on 2026-12-06: the metered
key answers 400 « Your credit balance is too low » (probed with
`max_tokens=8` through the direct route, spend table pinned aside), so
`anthropic_spend` holds zero rows on every ledger of the host
(`~/.local/share/repoach/github.com/repoachhq/repoach/repoach.db`,
`data/repoach.db`). The calibration therefore uses `cl100k_base` as the
oracle; the spend ledger's `input` column stays the real count to check
against once the key has credit.

Decision (D2 amended): `CHARS_PER_TOKEN` 3.2 → 3.0, `ESTIMATOR_NAME` →
`ceil(chars / 3.0)`. The rule stays one character ratio living in
`providers/budget.py` alone (G8): 3.0 keeps `ceil(chars / 3.0)` above the
`cl100k_base` count on all 1114 corpus files (7 % margin at the densest)
and above the overhead-inclusive gateway count on the wrapped requests
(min margin 14.8 %), while costing only 7 % more than 3.2 on ordinary
prose (median ratio 3.926). The five fixture prompts keep the upper bound
with a measured margin of at least 10.2 % (densest: `chains.env`, 7 352
characters, 2 224 tokens, estimate 2 451), pinned by
`test_estimate_keeps_the_calibrated_margin_over_the_vendor_count_on_the_fixture_prompts`.
The Tests table and AC13 carry the selectors; NG6 is resolved.

## Amendment (0.13, 2026-12-05): the guard also meters the Gemini gateway key

PR #369 extends `METERED_PROVIDERS` with `gemini` and maps the Gemini host
pricing. This spec now also owns `src/repoach/providers/prices.py` (moved
from SP-UNIVERSAL-PROVIDERS, which stays draft) and
`tests/unit/test_budget_gemini.py`. Closes #353.

## Amendment (0.14, 2026-12-06): metering follows the resolved host, not the provider name

Issue #340: the guard metered only candidates whose provider is named in
`METERED_PROVIDERS`, so a generic Anthropic-compatible provider (e.g.
`openai_compatible`) configured with `api.anthropic.com` as its base URL
under another name spent on the same account without being reserved,
recorded or refused. D2 now meters a candidate when its provider is named
in `METERED_PROVIDERS` **or** when the hostname of its transport's base
URL is in `METERED_HOSTS` (`api.anthropic.com`): one predicate,
`is_metered_provider(name, host)` in `providers/budget.py`, serves both
routes — the gateway's `is_metered(candidate, host)` over
`resolved_host(provider)`, and the direct route's `_admit` over its own
`base_url` host. The empty-base-URL fallback (`DEFAULT_HOST`, the price
lookup key of a named metered provider) never meters a candidate by
itself, so `claude_code` and every other subscription or local provider
whose transport names no base URL stays unmetered (NG4). A host-metered
candidate's rows land under the resolved host, so they use the
`api.anthropic.com` price rows and the same `anthropic_spend` total. The
Interface, the Tests table and AC12 carry it.

## Amendment (0.12, 2026-12-02): a boot error is scrubbed and stays in the log

Review of PR #348: D12 logged the factory message raw and joined it into
the client-facing `chain_exhausted` body, so a factory message quoting a
configuration value (a credentialed base URL, a token) would reach the
logs and any API-key holder, and the body told a client which provider
credential the gateway lacks. D12 now passes the message through the
existing scrubber (`core/redaction.py:redact_error`) before any log, and
the client body carries `<ref> skipped: provider_unbootable` only. D12,
the edge cases, the Tests table and AC11 carry it.

## Amendment (0.11, 2026-12-02): a provider that cannot boot is skipped, never fatal

CI review job of PR #347 (2026-12-02): every `POST /v1/agent` answered
503 `anthropic key is user-level: set REPOACH_ANTHROPIC_WORKSPACE_ID or
use a workspace key` (36 times) and the whole review failed, although
every chain lists `claude_code/*`, `nvidia_nim/*` and `open_router/*`
after `anthropic/*`. The gateway's provider getter turned the boot
refusal of D6 into an HTTP 503 (`llm_proxy/api/dependencies.py:60-63`),
and the response headers of D7 build every provider of the chain before
the walk (`llm_proxy/api/services.py:346-357`), so one provider that
could not boot took the request down before any hop was tried (F11).
The premise of D6 is also gone: on 2026-12-02 a fresh `sk-ant-usr…` key
sent without `anthropic-workspace-id` passed authentication on `POST
/v1/messages` (F12). Orchestrator decision 2026-12-02 (repoach is for
end users): one misconfigured provider never takes down a chain that
has other providers. D6 no longer refuses a user-level key without a
workspace id: the key is sent without the header and `repoach doctor`
warns. D12 adds the rule for any provider that fails to boot: it is
skipped in the chain with a named reason and the next ref serves; the
request fails only when no ref can serve, naming every skipped cause.
G6, the edge cases, the Interface, the Tests table, C3, AC2 and AC11
carry it. F2 stays as history.

## Amendment (0.10, 2026-12-01): the overshoot is bounded by the calls in flight

Review of PR #339, round 6 (orchestrator decision 2026-12-01: keep
parallel review, do not serialise metered calls). The four reviewers
run in a thread pool (`review/orchestrator.py:862`) and admission
compares `spent + held + estimate` with the budget
(`providers/budget.py:623-635`), so when real usage exceeds the
estimate every call admitted before the first row lands can cross the
budget together. The stated bound "at most one call" held only for
calls run one at a time: CI on Python 3.11 admitted all four reviewers
(fake usage ten times its estimate) and overshot by 0.61 USD against
0.40 for one call. The hard part and the edge cases now state the true
bound; no product behaviour changes. The integration test forces both
schedules, and the Tests table and AC10 add it with the five tests of
the round-6 tester threads. The 0.9 note below stays as history.

## Amendment (0.9, 2026-12-01): the shipped estimator, one billing rule for a failed call

Review of PR #339 (orchestrator decision 2026-12-01: amend to shipped
behaviour). D2 and G8 now describe the estimator that ships,
`request_prompt_tokens` over `ceil(chars / 3.2)` named by
`ESTIMATOR_NAME`, with no `count_tokens` round-trip and no `cl100k_base`
rule: the guard needs an upper bound and `cl100k_base` counts lower on
every fixture. D11 states one billing rule for a sent call that failed,
served by one predicate (`failed_call_is_billed`) and one recorder
(`record_upper_bound`) in `providers/budget.py` on both routes. It fixes
a measured defect: at `1081cd2` the gateway booked an upstream 400, 401,
429 or 500 reported in-band (`anthropic_messages.py:341-371` emits an
`error` event carrying `status_code` and never raises) at the full upper
bound, and the direct route billed an in-band 402, 409 or 413 because
the bare `GatewayError` it became carried no status. The hard part, NG6,
the Interface, the failure scenarios, the Tests table and AC9 carry it.
The 0.8 note below stays as history.

## Amendment (0.8, 2026-12-01): the Interface records the shipped signatures

Review of PR #339 (scribe, tester). The Interface block now matches the
code: `estimate_prompt_tokens` takes a length, `skip_for_budget` takes
`host=` and returns a pair, `render_budget_line` takes `warn_ratio=`,
`key_kind` lives in `providers/budget.py`, the direct route calls
`reserve`, and the configuration error is `ProviderConfigError`. The
Tests table and AC8 add three tests of shipped behaviour. No behaviour
changes. D2 and G8 still describe a `cl100k_base` count and an
`ESTIMATOR_NAME` that the code does not have (only `ceil(length / 3.2)`
ships); this amendment leaves both as written for the owner to decide.

## Amendment (0.7, 2026-12-01): in CI the budget comes from the environment only

Review of PR #339 (sentinel): in `anthropic` mode `repoach ci review`
read `[budget]` from the pull request's own checkout whenever
`REPOACH_BUDGET_USD` was unset, and so did the in-process provider of
the review it starts (`budget_root` is the checkout). A pull request
could then raise `usd`, change `period` or set `on_exhausted` and spend
the job's key past the owner's cap. D10 (orchestrator decision
2026-12-01) closes it; D4, the Interface, the Tests table and AC7 carry
it. Outside CI nothing changes.

## Amendment (0.6, 2026-12-01): two edge cases of the month rollover

The edge cases now state which window counts a call that straddles
00:00 UTC on the 1st, and that held estimates are not windowed. Spec
text only: no behaviour of 0.5 changes.

## Amendment (0.5, 2026-12-01): a monthly budget window

Owner decision 2026-12-01: the budget is 100 EUR per calendar month, so
a fixed first day (`REPOACH_BUDGET_SINCE`, reset by hand, Q3) no longer
fits. D9 adds the window period `monthly`; D4, D7, G9, the Interface,
the Tests table and AC6 carry it. The amount stays USD
(`REPOACH_BUDGET_USD`); currency conversion is out of scope (NG5).
Nothing else of 0.4 changes, and a configuration that sets
`REPOACH_BUDGET_SINCE` behaves as before.

## Amendment (0.4, 2026-11-16): claude-haiku-5-5 stays unpriced

The vendor page lists no cache price for `claude-haiku-5-5`, so D5, G4,
AC2 and the end state now price three current ids (`claude-opus-5-5`,
`claude-sonnet-5-5`, `claude-fable-5-1`) and keep `claude-haiku-5-5`
refused by name with `unpriced_model` until a row is written for it
(owner decision 2026-11-16). The prices test is renamed
`test_current_anthropic_ids_are_priced_and_dated`; nothing else of 0.3
changes.

## Amendment (0.3, 2026-11-16): the one prompt-token estimator

D2 now names `estimate_prompt_tokens` and `ESTIMATOR_NAME` in
`src/repoach/providers/budget.py` as repoach's only prompt-token
estimator: SP-REVIEW-TOKEN-ESTIMATE (its amendment 0.2) aggregates it per
role and the refuter's evidence sizing re-exports its name. G8 and the
Interface carry the rule; nothing else of 0.2 changes. Amendment 0.9
withdraws the import claim: SP-REVIEW-TOKEN-ESTIMATE is a draft and
`refuter_evidence` keeps its own rule until it lands.

## Intent

The owner is putting an Anthropic API key, backed by 100 € of credits,
behind the reviews so they stop draining his Claude Max five-hour quota.
A key with credits is a key that can be emptied in an afternoon by a
runaway review loop, and today nothing in repoach would notice: the
usage ledger prices a call after the fact and the gateway fails over
to the next hop in silence. After this spec every metered call is
priced before it is dispatched, the running total since the budget's
start is kept where the key lives, a call that would cross the budget
is refused with a reason that names the total and the budget, and the
review that loses its model ends `ERROR` with that reason, never
`APPROVE` and never a quiet switch to another provider.

## Context

Measured 2026-11-15 on `origin/develop` `5354767`, on the owner's
gateway `.env` and on the usage ledgers of the owner's machine.

| # | Fact | Where |
|---|---|---|
| F1 | The owner's gateway `.env` now carries `REPOACH_ANTHROPIC_API_KEY` (a workspace-scoped `sk-ant-api…` key; `GET /v1/models` answers 200) and the proxy was restarted. No chain names an `anthropic/…` hop yet: `MODEL_OPUS`, `MODEL_SONNET` and `MODEL_HAIKU` end with `claude_code/*`, so nothing is spent today | `chains.env:88,98,107`; coordinator, 2026-11-15 |
| F2 | An earlier user-level key (`sk-ant-usr…`) was refused by the API with 400 `must include the anthropic-workspace-id header`; nothing in repoach knows that header (`grep -rn workspace-id src/` → 0) | coordinator, 2026-11-15; `src/repoach/` |
| F3 | The settings field exists and is read from `REPOACH_ANTHROPIC_API_KEY`, else `ANTHROPIC_API_KEY` | `src/repoach/llm_proxy/config/settings.py:253`; `README.md:51` |
| F4 | The usage ledger writes one row per call with `cost_usd` from `price_call` after the call returned; a model with no price row is `unpriced` (cost None). It lives in the review database of the process that runs the review: for Yoob's `review:gate`, in the job's cached `.repoach/` directory, not on the gateway that holds the key | `src/repoach/providers/usage.py:1-20`, `:73`, `:349`; `src/repoach/providers/prices.py:165-215`; `yoob_2/ci/review-gate.sh:109` |
| F5 | The price table was read on 2026-10-21 and is not stale by its own 90-day rule, but it has no row for `claude-opus-5-5`, `claude-sonnet-5-5`, `claude-haiku-5-5` or `claude-fable-5-1`: a call to any of them is unpriced today | `src/repoach/providers/prices.py:33-36`, `:132-135` |
| F6 | List prices on the vendor page, as the `claude-api` skill's table caches them (2026-10-06), USD per million tokens — input / output / cache read / cache write: Sonnet 5.5 2 / 10 / 0.20 / 2.50; Opus 5.5 4 / 20 / 0.20 / 5.00; Fable 5.1 10 / 50 / 0.25 / 12.50; Haiku 5.5 0.10 / 0.50 (prompts up to 100 k) | `platform.claude.com/docs/en/about-claude/pricing`, re-read before the row is written |
| F7 | Measured review size, repoach's own ledger, 53 gateway runs 2026-10-21 → 11-09: 7 calls per review (4 lenses, about 3 refuter calls), 699 k prompt tokens per review (32 k uncached + 24 k cache read + 57 k cache write per call on the `claude_code` route), 6.7 k output tokens, maximum 1.57 M prompt tokens in one review. Yoob's local ledger, 6 runs: 8–14 calls, 290–600 k cache-write tokens | `~/.local/share/repoach/github.com/repoachhq/repoach/repoach.db`, `usage_ledger`; `yoob_2/.repoach/repoach.db` |
| F8 | The direct `anthropic` provider sets no `cache_control` (`grep -rn cache_control src/repoach/providers` → 0): on the API every prompt token is billed as uncached input until SP-REVIEW-DELTA-FIRST G5 lands | `src/repoach/providers/direct.py` |
| F9 | The gateway already skips a candidate before dispatch for a named reason (`rate_limited`, SP-FAILOVER-SKIPS-BLOCKED-PROVIDER) and reports a provider-scoped account fault (`provider_402`, SP-BREAKER-PROVIDER-SCOPE); a credits floor exists for OpenRouter only and is displayed, not enforced | `src/repoach/llm_proxy/routing/breaker.py:52-75`; `src/repoach/health/credits.py` |
| F10 | A review whose model cannot be reached is `ERROR`, never `APPROVE` | SP-REVIEW-TRANSPORT-ERROR-VERDICT |
| F11 (0.11) | CI review job of PR #347: 36 `POST /v1/agent` → 503 with the D6 sentence, the review failed with `claude_code/*` and the other providers untried. Path: `_create_anthropic` raises `AuthenticationError` (`llm_proxy/providers/registry.py:110-111`), the getter converts it to `HTTPException(503)` (`llm_proxy/api/dependencies.py:60-63`), `_guard_headers` catches `ProviderError` only (`llm_proxy/api/services.py:346-357`) and `create_message` re-raises (`:481-482`); the walk also calls the getter unguarded (`:916`) | CI job log of PR #347, 2026-12-02 |
| F12 (0.11) | 2026-12-02, orchestrator: a fresh `sk-ant-usr…` key sent with no `anthropic-workspace-id` header passed authentication on `POST /v1/messages`; the API answered 400 `credit balance is too low`, not a workspace error. F2 no longer holds for every user-level key | orchestrator, 2026-12-02 |

Cost of one review at F6 prices and F7 size, every prompt token uncached (F8):

| Tiering | Per review | Reviews per 100 € (≈ 108 USD) |
|---|---|---|
| all lenses and the refuter on Sonnet 5.5 | 1.40 + 0.07 = **1.47 USD** | 73 |
| all on Opus 5.5 | 2.80 + 0.13 = **2.93 USD** | 36 |
| Sentinel on Fable 5.1, the rest on Opus 5.5 | 1.05 + 3 × 0.42 + 3 × 0.42 = **3.57 USD** | 30 |
| Architect and Sentinel on Fable 5.1, Tester, Scribe and refuter on Opus 5.5 (SP-REVIEW-FABLE-TIER D1, round 1) | 2 × 1.05 + 2 × 0.42 + 3 × 0.42 = **4.20 USD** | 25 |
| all on Fable 5.1 | 6.99 + 0.34 = **7.33 USD** | 14 |

Per call: about 100 k prompt and 1 k output tokens; Sonnet 0.21, Opus
0.42, Fable 1.05 USD. The 1.57 M maximum review (F7) costs 2.25 × the
median. Yoob MR !366 ran 12 rounds: at 4.20 USD a round, 50 USD for one
merge request, two such merge requests per 100 €; at three rounds, the
target SP-REVIEW-CONVERGES sets, 12.6 USD and eight merge requests, before
delta review (SP-REVIEW-DELTA-FIRST) shrinks rounds 2 and later. The
EUR/USD rate is assumed at 1.08; Anthropic bills in USD and the guard is
configured in USD.

## Decisions (2026-11-15)

- D1. The running total lives where the key lives. The gateway keeps a
  table `anthropic_spend` in its state database (the one SP-PROXY-STATE-
  PERSIST writes): one row per metered call with the host, the model,
  the four token counts from the response `usage`, the priced cost and
  the day. The in-process direct provider (`REPOACH_PROVIDER=anthropic`,
  no gateway) keeps the same table beside its `usage_ledger`. One
  module, `providers/budget.py`, serves both; the two never add up to
  one total, because one key is used by one of them at a time (A2).
- D2. A call is judged before dispatch, not after. The estimate is the
  prompt's token count times the model's input price plus
  `max_tokens` times its output price, an upper bound. The prompt count
  is `request_prompt_tokens(request)` (amendment 0.9, amended 0.14): `ceil(chars /
  3.0)` over the JSON of the request's `system`, `messages` and `tools`,
  the rule named by `ESTIMATOR_NAME` and computed by
  `estimate_prompt_tokens`. One helper serves both routes; there is no
  `count_tokens` round-trip and no `cl100k_base` count, because the guard
  needs an upper bound and `cl100k_base` counts lower on every fixture
  (characters, `cl100k_base`, `ceil(chars / 3.0)`; amendment 0.9 shipped
  3.2, amendment 0.14 calibrated to 3.0): `providers/budget.py`
  31 319, 7 830, 10 440; `llm_proxy/api/services.py` 60 185, 12 030,
  20 062; `tests/provider_fakes.py` 12 643, 2 969, 4 215; `chains.env`
  7 352, 2 224, 2 451; `prompts/review/architect_0.5.1.md` 9 068, 2 227,
  3 023. `estimate_prompt_tokens` is **the one prompt-token estimator of
  repoach**; no other module defines a budget rule. When
  `spent_usd + estimate_usd > budget_usd` the call is refused with
  reason `budget_exhausted`; the gateway's pre-dispatch check skips
  every `anthropic/*` candidate for that reason (F9's mechanism), and
  the direct provider raises `BudgetExhaustedError` (not retryable).
- D3. Never a silent fallback. A chain whose `anthropic/*` hop is
  skipped for `budget_exhausted` continues to its `claude_code` tail,
  the owner's Max plan (owner decision 2026-11-15: « de toute façon on a
  le plan en fallback »), and says so everywhere the review can be read:
  one log line `budget_exhausted_fallback` with the figures, the review
  JSON (`provider.refusal = budget_exhausted`, `provider.served_by =
  claude_code/opus`), the stderr line and the archive comment, all
  carrying `budget exhausted: 103.21 of 108.00 USD since 2026-11-15;
  reviewed on the subscription (claude_code/opus)`. The budget total
  keeps counting the metered calls that did run. `[budget].on_exhausted
  = "refuse"` is the explicit alternative: the chain is exhausted at that
  point and the review ends `ERROR` with the same figures and `next hop
  not taken`.
- D4. The budget is configuration, read once per process: `[budget]`
  in `repoach.toml` or `REPOACH_BUDGET_USD`, `REPOACH_BUDGET_PERIOD`
  and `REPOACH_BUDGET_SINCE` (the window of D9; amendment 0.5 replaces
  the former default "the day the key was first seen"), `REPOACH_BUDGET_WARN_RATIO`
  (0.8), `REPOACH_BUDGET_ON_EXHAUSTED` (`next_hop`, the default |
  `refuse`). A
  budget of 0 (the default) means every metered call is refused: the
  owner states a budget before the key spends. `repoach doctor` says
  which it is. One resolver, `resolve_budget_section` in
  `project/config.py`, lays the variables over an optional `[budget]`
  section; the guard and the CI preflight both call it. In CI the
  section is never passed (D10).
- D5. Price rows for three current ids (F6), `claude-opus-5-5`,
  `claude-sonnet-5-5` and `claude-fable-5-1`, are added to `prices.py`
  with `read_on` set to the day they are read from the vendor page;
  `PRICES_READ_ON` moves to that day. `claude-haiku-5-5` gets no row:
  the vendor page lists no cache prices for it (F6), so it stays
  refused by name with `unpriced_model` until it is priced (owner
  decision 2026-11-16; no live review lens uses an Anthropic haiku). A
  metered model with no row is refused before dispatch with
  `unpriced_model`, since a guard cannot sum what it cannot price (F5
  makes this the state of every current model today).
- D6 (amended 0.11, orchestrator decision 2026-12-02). Key kind. A key
  beginning with `sk-ant-usr` is a user-level key. When
  `REPOACH_ANTHROPIC_WORKSPACE_ID` is set, every direct and gateway
  call carries `anthropic-workspace-id`; when it is not, the key is no
  longer refused: the gateway boots the `anthropic` provider and the
  direct route builds its transport, and every call is sent without the
  header, since a user-level key without it passed authentication on
  2026-12-02 (F12). `repoach doctor` warns on stderr, without failing,
  with `USER_KEY_WARNING`: `anthropic key is user-level and
  REPOACH_ANTHROPIC_WORKSPACE_ID is unset: it is sent without the
  anthropic-workspace-id header (accepted by the API on 2026-12-02); set
  the id if the API asks for it`. If the API does ask for it, the
  failure scenario below names the setting. No key value, prefix
  included, ever reaches a log or an error (the kind is named, the
  characters are not).
- D7. The total is visible without a failure: `repoach budget` prints
  spent, budget, since, the ratio, the last ten calls and the day's
  total; the gateway's `/health` and `chain-status` carry a `budget`
  line (`spent 41.20 / 108.00 USD, 38 %, since 2026-11-15`); the review
  report and the archive comment carry `cost: 4.17 USD (budget 41.20 /
  108.00)`. At `warn_ratio` the line is prefixed `WARN` once per
  process. Under the `monthly` period of D9 every one of these lines,
  the refusal sentence of D3 and the `x-repoach-budget*` response
  headers name the window instead of `since <date>`: `spent 41.20 /
  108.00 USD, 38 %, window 2026-12-01..2026-12-31 (monthly)` and
  `budget exhausted: 103.21 of 108.00 USD, window 2026-12-01..2026-12-31
  (monthly)`; the `since` period keeps the `since 2026-11-15` text.
- D8. This spec lands before, or in the same pull request as, the first
  chain that names an `anthropic/…` hop (SP-REVIEW-CHAINS-ANTHROPIC-
  FIRST depends on it). Nothing here edits `chains.env`.
- D9 (amendment 0.5, owner decision 2026-12-01). The spend window has a
  period, `REPOACH_BUDGET_PERIOD` / `[budget].period`, `monthly` or
  `since`. `monthly`: the window starts at 00:00 UTC on the 1st of the
  current calendar month and ends on its last day; it is computed from
  the UTC day of each call, not cached with the configuration, so a
  long-running gateway starts a new window at 00:00 UTC on the 1st with
  no restart. `since`: the window starts on `REPOACH_BUDGET_SINCE` and
  has no end, the behaviour of 0.4. When the period is unset it is
  `monthly` if `REPOACH_BUDGET_SINCE` is unset and `since` if it is set,
  so an existing configuration is unchanged. `period = monthly` with an
  explicit `REPOACH_BUDGET_SINCE`, and `period = since` without one, are
  configuration errors refused by name (fail closed, like the unset
  budget of D4): every metered call is refused with the sentence, `repoach
  doctor` and `repoach budget` print it, and `repoach ci review` stops
  with `config_error` before the job runs. Neither is ever resolved by a
  silent pick.
- D10 (amendment 0.7, orchestrator decision 2026-12-01). In CI the
  budget settings come only from the environment (the job's repository
  variables); the `[budget]` section of the checked-out tree is never
  trusted there, since the pull request under review writes it.
  `repoach ci review` never reads it for its preflight, and sets
  `REPOACH_BUDGET_ENV_ONLY=1` in the environment of every process it
  starts (the review and the loopback gateway); `load_budget_config`
  reads no `repoach.toml` when that variable is `1`. A checkout whose
  `[budget]` raises `usd`, changes `period` or sets `on_exhausted`
  therefore changes neither the CI verdict nor the budget the review's
  calls are admitted against. The variable only narrows what is read:
  setting it by hand outside CI is allowed and means the same.
- D11 (amendment 0.9, orchestrator decision 2026-12-01). A sent call
  that failed is not recorded only when the upstream answered a 4xx
  status before any token was reported, whether the transport raised it
  or reported it in-band (an SSE `error` event carrying `status_code`);
  its hold is released. Every other failure is recorded at the upper
  bound: a 5xx, a timeout, a dropped connection, a cancel, an interrupt,
  a reply past its cap (`output_cap_exceeded`, whatever its status), and
  a 4xx after the stream reported tokens. The upper-bound row takes the
  reported prompt count, else the estimate of D2; an output of
  `max(reported output, max_tokens)`; and a `price_source` ending
  `upper bound, call incomplete`. One predicate, `failed_call_is_billed`,
  and one recorder, `record_upper_bound`, both in `providers/budget.py`,
  serve the gateway's chain walk, its budget retry and the direct route;
  the dispatch layer (`llm_proxy/api/services.py`) holds no billing rule.
- D12 (amendment 0.11, orchestrator decision 2026-12-02). A provider
  that fails to boot (its factory raises a `ProviderError`: a missing
  credential, a refused key, any construction error the registry
  reports) is skipped in the chain with a named reason, never a
  gateway-wide failure. The gateway's provider getter raises that error
  as is (no HTTP 503); the chain walk skips the candidate with reason
  `provider_unbootable`, logs `proxy_chain_skip_unbootable` with the
  candidate and the error's message passed through the secret scrubber
  `core/redaction.py:redact_error` (0.12), trips the candidate's breaker ref
  under `provider_unbootable` (so `/health` `breaker` and `chain-status`
  name it), and dispatches the next ref. The response headers of D7
  leave an unbootable candidate out of their preview instead of the
  whole chain's. Only when no ref of the chain can serve does the
  request fail: the terminal `chain_exhausted` error names every skipped
  ref and the reason code only, `<ref> skipped: provider_unbootable`
  (0.12); the message stays in the scrubbed log. `repoach doctor` still
  names a misconfigured provider, as a warning.

## End state

The owner's key is behind the reviews; `repoach budget` answers what
it has spent since the date he chose and what is left; a review that
would cross the line finishes on the subscription and says so, with the
figures, in the comment on the merge request and in `review-gate.json`;
no review ever ran on a provider the report does not name; the
gateway's `/health` shows the ratio before anyone has to ask; and
`claude-haiku-5-5` is refused by name (`unpriced_model`) until the
vendor lists its cache prices and a row is written for it.

## Easy solution rejected

Price after the call and alert when the month's `repoach usage` total
looks high. Rejected: the ledger is written in the job's cached
`.repoach/` on Yoob (F4), so no process that holds the key ever sees the
total, and an alert after the fact is a bill, not a guard. Also
rejected: a hard cap on the Anthropic console alone, because repoach
would then see a 4xx it classifies as an account fault, quarantine the
provider for six hours and fall to `claude_code` in silence, the very
chain of events this family exists to end.

## Hard part

The estimate before dispatch has to be an upper bound without a second
round-trip on every call. What is pinned is that `ceil(chars / 3.0)`
(amendment 0.14; 0.9 shipped 3.2) is at least the `cl100k_base` count
on five repository files of the shapes a review sends (D2), and the real
usage is recorded after each call, so an estimate below the real count
lets the total overshoot the budget (0.10) by at most the real cost of
the calls in flight (admitted, not yet recorded) when the budget is
crossed; one call when calls run one at a time; never when real usage
stays under the estimate. The second hard part is the two homes of the
table (D1): the module must be identical for both routes and the tests
must prove that a budget reached through the gateway refuses a direct
call too when both read the same database file.

## Goals

- G1: `anthropic_spend` exists in the gateway state database and beside the direct provider's ledger; every metered call writes one row with `host`, `model`, `input`, `output`, `cache_read`, `cache_write`, `cost_usd`, `price_source`, `day`, `run_id`.
- G2: a call whose estimate would cross the budget is refused before dispatch with `budget_exhausted`, the total and the budget in the message; a metered model with no price row is refused with `unpriced_model`.
- G3: on `budget_exhausted` the chain continues to its `claude_code` tail by default and the fallback is named in the log, the review JSON (`provider.served_by`, `provider.refusal`), the stderr line and the archive comment with the sentence of D3; `[budget].on_exhausted = refuse` ends the review `ERROR` with the same figures instead. Neither outcome is ever silent.
- G4: three current Anthropic ids (`claude-opus-5-5`, `claude-sonnet-5-5`, `claude-fable-5-1`) are priced at the vendor's list price, each row citing its page and day; `PRICES_READ_ON` is that day; the stale rule is unchanged; `claude-haiku-5-5` is refused by name with `unpriced_model` until it is priced.
- G5: `repoach budget`, `/health` and `chain-status` print the budget line of D7; the review report prints the review's cost and the running total.
- G6 (amended 0.11): a user-level key with `REPOACH_ANTHROPIC_WORKSPACE_ID` set sends the header on every call; without it the key is sent without the header and `doctor` warns (D6); no log or error carries a key character.
- G10 (0.11): a provider that cannot boot is skipped by name and the next ref of its chain serves; a chain with no bootable ref fails naming every skipped cause (D12).
- G7: a budget of 0 refuses every metered call; `repoach doctor` names the setting.
- G8 (2026-11-16, amended 0.9, amended 0.14): `estimate_prompt_tokens`, `request_prompt_tokens` and `ESTIMATOR_NAME` live in `providers/budget.py`; `grep -rn "/ 3.0" src/repoach --include=*.py` finds that file only (pinned by `test_the_estimator_rule_has_one_home`). `review/refuter_evidence.py` keeps its own `ceil(utf8_bytes / 3)` until SP-REVIEW-TOKEN-ESTIMATE lands; the gateway's `cl100k_base` count (`llm_proxy/core/anthropic/tokens.py`) serves its own logging and is never a budget rule.
- G9 (2026-12-01): under `monthly` a call on 2026-11-30 (UTC) is judged against November's spend and a call on 2026-12-01 against December's alone, and 2026-12-31 → 2027-01-01 likewise; the period resolves as D9 says, a conflicting setting is refused by name, and the refusal, `repoach budget`, `doctor`, `/health` and the `/v1/messages` headers name the window.

## Non-Goals

- NG1: no change to `chains.env` (SP-REVIEW-CHAINS-ANTHROPIC-FIRST).
- NG2: no new tier (SP-REVIEW-FABLE-TIER) and no prompt caching (SP-REVIEW-DELTA-FIRST G5).
- NG3: no reading of the Anthropic console's balance: the budget is the owner's number, the spend is what repoach sent.
- NG4: no budget for subscription or self-hosted providers (`claude_code`, `ollama`), which the price table already treats as unpriced by design.
- NG5 (2026-12-01): no currency conversion; the owner's 100 EUR is set as a USD amount in `REPOACH_BUDGET_USD`.
- NG6 (0.9, resolved 0.14): no calibration of the 3.2 characters per token against the vendor's own tokenizer; resolved by amendment 0.14 with the calibrated 3.0 ratio.

## Assumptions

- A1: the Messages API response carries `usage.input_tokens`, `output_tokens`, `cache_read_input_tokens`, `cache_creation_input_tokens` on every route the direct provider and the gateway translate (SP-PROVIDER-DIRECT-ANTHROPIC).
- A2: one Anthropic key is used by the gateway or by the direct provider, not both at once on the same machine; when both exist they are configured on the same `budget_db_path`, which the tests pin.
- A3: Yoob's `review:gate` keeps reaching the owner's shared gateway (`REPOACH_LLM_PROXY_BASE_URL`), so the gateway's table is the one that matters for the 100 €.

## Interface

```python
# src/repoach/providers/budget.py
class BudgetConfig(BaseModel):
    budget_usd: Decimal            # default 0
    period: Literal["monthly", "since"]   # D9; unset: "since" when since is given, else "monthly"
    since: date | None             # required by "since", refused with "monthly"
    warn_ratio: float = 0.8
    on_exhausted: Literal["next_hop", "refuse"] = "next_hop"
    db_path: Path

class SpendRow(BaseModel):
    host: str; model: str; input: int; output: int
    cache_read: int; cache_write: int
    cost_usd: Decimal; price_source: str; day: date; run_id: str | None

class BudgetState(BaseModel):
    spent_usd: Decimal; budget_usd: Decimal; since: date; ratio: float
    period: Literal["monthly", "since"]; until: date | None   # the window's last day under "monthly"

def budget_window(config: BudgetConfig, on: date) -> tuple[date, date | None]: ...   # D9
def budget_period_problem(period: str | None, since: str | None) -> str | None: ...  # project/config.py, the named refusal
def resolve_budget_section(env: Mapping[str, str], section: BudgetSection | None = None) -> BudgetSection: ...  # project/config.py, D4/D10
BUDGET_ENV_ONLY_VAR = "REPOACH_BUDGET_ENV_ONLY"   # project/config.py; "1": load_budget_config reads no repoach.toml (D10)
METERED_HOSTS: frozenset[str] = frozenset({ANTHROPIC_HOST})   # 0.14, #340: API hosts metered under any provider name
def is_metered_provider(name: str, host: str) -> bool: ...   # 0.14, D2: the one metering predicate, both routes

class BudgetRefusedError(GatewayError):               # retryable = False; reason; state: BudgetState | None
    ...
class BudgetExhaustedError(BudgetRefusedError): ...    # budget_exhausted
class UnpricedModelError(BudgetRefusedError): ...      # unpriced_model
class BudgetLedgerUnwritableError(BudgetRefusedError): ...  # budget_ledger_unwritable

def load_budget_config(root: Path, default_db_path: Path) -> BudgetConfig: ...
ESTIMATOR_NAME = "ceil(chars / 3.0)"              # 0.9, D2 (amended 0.14): the rule's name
UPPER_BOUND_NOTE = "upper bound, call incomplete"  # 0.9, D11: the end of an upper-bound row's price_source
def estimate_prompt_tokens(text_length: int) -> int: ...   # ceil(text_length / 3.0)
def request_prompt_tokens(request: Any) -> int: ...        # 0.9, D2: estimate over the JSON of system, messages, tools
def request_max_tokens(request: Any, *, default: int) -> int: ...   # 0.9: the request's max_tokens, else default
def failed_call_is_billed(status: int | None, *, output_cap_exceeded: bool = False) -> bool: ...   # 0.9, D11
def record_upper_bound(
    config: BudgetConfig, *, host: str, model: str, prompt_tokens: int, max_tokens: int, on: date,
    run_id: str | None, reported_input: int = 0, reported_output: int = 0,
    cache_read_tokens: int = 0, cache_write_tokens: int = 0,
) -> tuple[SpendRow, BudgetState]: ...   # 0.9, D11; raises UnpricedModelError, BudgetLedgerUnwritableError
def estimate_call_usd(*, host, model, prompt_tokens: int, max_tokens: int, on: date) -> Decimal: ...
def admit(config: BudgetConfig, *, host, model, prompt_tokens, max_tokens, on) -> BudgetState: ...   # raises the three refusal errors
def reserve(config: BudgetConfig, *, host, model, prompt_tokens, max_tokens, on) -> Reservation: ...   # admit + hold until release()
def price_spend(*, host, model, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, on, run_id) -> SpendRow: ...
def record_spend(config: BudgetConfig, row: SpendRow) -> BudgetState: ...
def budget_state(config: BudgetConfig, *, on: date | None = None) -> BudgetState: ...   # the window holding ``on`` (UTC today by default)
def render_budget_line(state: BudgetState, *, warn_ratio: float = 0.8) -> str: ...    # format:budget-refusal-line
def key_kind(key: str) -> Literal["workspace", "user", "unknown"]: ...

# src/repoach/llm_proxy/routing/budget_gate.py
def resolved_host(provider: Any) -> str: ...   # 0.14: the transport base URL's hostname, "" when it names none
def is_metered(candidate: ModelRef, host: str) -> bool: ...   # 0.14, D2: name in METERED_PROVIDERS or host in METERED_HOSTS
def skip_for_budget(
    candidate: ModelRef, config: BudgetConfig, request: Any, *, host: str
) -> tuple[BudgetSkip | None, Reservation | None]: ...
# (None, None): unmetered; (None, reservation): admitted; (skip, None): skip.reason is
# budget_exhausted | unpriced_model | budget_ledger_unwritable

# src/repoach/llm_proxy/api/services.py (changed, 0.9): the MeteredCall Protocol the dispatch guard returns
class MeteredCall(Protocol):
    def feed(self, chunk: str | bytes) -> None: ...
    def finish(self) -> str | None: ...
    def fail(self, status: int | None, *, output_cap_exceeded: bool = False) -> str | None: ...   # D11

# src/repoach/providers/errors.py (changed, 0.9)
class GatewayError(Exception):
    status: int | None = None   # the upstream HTTP status behind the error, None when no answer came

# src/repoach/providers/direct.py (changed): reserve() before every anthropic call with request_prompt_tokens()
# and request_max_tokens(); record_spend() after; on a failure, record_upper_bound() when
# failed_call_is_billed(error.status, output_cap_exceeded=...) (D11); release() on every exit
# src/repoach/providers/select.py (changed): sends the workspace header when the id is set (0.11: no require_usable_key refusal)
# src/repoach/llm_proxy/api/dependencies.py (changed, 0.11): the provider getter raises a boot ProviderError, no HTTPException;
# 0.12: re-raised as providers/exceptions.py:ProviderUnbootableError (redact_error'd message, `from None`, 503 naming the provider and the reason code)
# src/repoach/llm_proxy/api/services.py (changed, 0.11): _walk_chain skips a candidate whose getter raises ProviderError (D12), through _boot_or_skip (0.12, scrubbed by core/redaction.py:redact_error)
# src/repoach/cli/doctor_cmds.py (changed, 0.11): budget_report(root, settings) -> (lines, problems, warnings)
# src/repoach/cli/budget_cmds.py: `repoach budget [--json]`
```

Inputs: `REPOACH_BUDGET_USD`, `REPOACH_BUDGET_PERIOD`, `REPOACH_BUDGET_SINCE`, `REPOACH_BUDGET_WARN_RATIO`, `REPOACH_BUDGET_ON_EXHAUSTED`, `REPOACH_ANTHROPIC_WORKSPACE_ID`, `REPOACH_BUDGET_ENV_ONLY` (D10), `[budget]` in `repoach.toml` (never in CI).

Outputs: table `anthropic_spend`; review JSON keys `cost.review_usd`, `cost.budget` (`BudgetState`), `provider.served_by`, `provider.refusal`; log events `budget_refused`, `budget_warn`, `budget_recorded`.

Errors: `BudgetExhaustedError`, `UnpricedModelError`, `BudgetLedgerUnwritableError`. (0.11: no `ProviderConfigError` for a user-level key; `USER_KEY_WARNING` in `core/anthropic_keys.py` is `doctor`'s warning.)

## Behavior

### Nominal
Budget 108 USD since 2026-11-15, 41.20 spent: a review of 7 calls is
estimated call by call, each admitted, each recorded from the real
`usage`; the report says `cost: 4.17 USD (budget 45.37 / 108.00, 42 %)`.

### Edge cases
- the estimate admits and the real usage crosses the budget → the call is recorded in full, the next call is refused; the total may overshoot (0.10) by at most the real cost of the calls in flight (admitted, not yet recorded) when the budget is crossed; one call when calls run one at a time; never when real usage stays under the estimate. The report states the total.
- `warn_ratio` crossed during a review → one `WARN` line, the review continues.
- a model with no row at the day of the call (F5, or a `valid_until` passed) → `unpriced_model`, refused before dispatch, named.
- budget reached mid-review (default `next_hop`) → the remaining calls run on `claude_code/<tier>`, `served_by` names it per lens, the archive comment carries `budget exhausted: … reviewed on the subscription`, the metered calls already made stay counted.
- `on_exhausted = refuse` → chain exhausted, review `ERROR` with the figures and `next hop not taken`.
- `monthly`: a call admitted before 00:00 UTC on the 1st and recorded after it is judged against the old month and counted in the new one: the UTC day at record time decides the row's `day`.
- `monthly`: held estimates (admitted, not yet recorded) are not windowed, so a reservation made before the rollover still holds budget after it until it is released; the guard then refuses more, never less.
- the key is `sk-ant-usr…` and the workspace id is set → header sent, no refusal; unset (0.11) → the key is sent without the header, no refusal, `doctor` warns with `USER_KEY_WARNING` and exits as it would without it.
- (0.11, D12) a provider of the chain fails to boot (no credential, a refused key) → that candidate is skipped as `provider_unbootable` with its message, its breaker ref is tripped under that reason, and the next ref serves the request; every ref unbootable → the request ends `chain_exhausted` naming each `<ref> skipped: provider_unbootable` (0.12: no message in the body; the message is logged scrubbed).

### Failure scenarios
- the spend table is unwritable → the call is refused (`budget_ledger_unwritable`): a guard that cannot count does not admit.
- the API answers 400 `must include the anthropic-workspace-id header` although the key was classified `workspace` → `ProviderRequestError` with the API's sentence and the hint to set the id; no retry.
- (0.9, D11) the upstream answers a 4xx (400, 401, 402, 404, 409, 413, 429…) before any token, raised or reported in-band → no row, the hold released, on the gateway walk, its budget retry and the direct route alike.
- (0.9, D11) the upstream answers a 5xx (500, 529…), the call times out, the connection drops, the walk is cancelled or the caller interrupted → one row at the upper bound, `price_source` ending `upper bound, call incomplete`, the hold released.
- (0.9, D11) the reply outgrows its cap (`output_cap_exceeded`) → one upper-bound row, whatever status it carried.
- (0.9, D11) the stream reported tokens (`message_start` with `input_tokens`) and then a 4xx → one upper-bound row whose input is the reported count.

## Tests

| Test | What it pins | Mutation that must turn it red |
|---|---|---|
| `tests/unit/test_budget_guard.py::test_call_over_budget_is_refused_before_dispatch_with_the_figures` | a fake transport records zero requests; the error message holds spent, budget, since | admit when `spent + estimate == budget + 0.01` |
| `::test_estimate_is_an_upper_bound_on_the_fixture_prompts` | `ceil(chars / 3.0)` ≥ the `cl100k_base` count (the oracle) on five repository files: `providers/budget.py`, `llm_proxy/api/services.py`, `tests/provider_fakes.py`, `chains.env`, `prompts/review/architect_0.5.1.md` | change 3.0 to 4 |
| `::test_real_usage_is_recorded_not_the_estimate` | the row carries the response `usage` | record the estimate |
| `::test_budget_zero_refuses_every_metered_call` | D4 | default 1 |
| `::test_warn_once_at_ratio` | one `budget_warn` event per process | warn per call |
| `tests/unit/test_budget_gate_dispatch.py::test_gateway_skips_anthropic_candidate_for_budget_exhausted_and_falls_to_the_subscription_named` | default: reason recorded, `claude_code/<tier>` dispatched, log line `budget_exhausted_fallback`, `served_by` names it | serve without naming |
| `::test_refuse_setting_exhausts_the_chain_with_the_figures` | `on_exhausted=refuse` → chain exhausted, `claude_code` not dispatched | fall through |
| `::test_metered_total_keeps_counting_after_the_fallback` | the next metered call after a fallback is still judged against the same total | reset the total |
| `tests/unit/test_prices_current_models.py::test_current_anthropic_ids_are_priced_and_dated` | the three rows of D5 exist, `read_on == PRICES_READ_ON`, `price_row` answers | drop the `claude-fable-5-1` row |
| `::test_unpriced_model_is_refused_not_dispatched` | D5 | dispatch and record cost None |
| `tests/unit/test_anthropic_key_kind.py::test_user_level_key_without_workspace_id_is_sent_without_the_header_and_doctor_warns` | 0.11, D6 (replaces `…_is_refused_by_name_without_the_key`): the direct route sends the call with no `anthropic-workspace-id`, the gateway registry boots the provider with no workspace id, `doctor` gives `USER_KEY_WARNING` as a warning and no problem; no output carries a key character | refuse the key again, or print the prefix |
| `::test_workspace_header_travels_when_the_id_is_set` | the fake transport sees `anthropic-workspace-id` | send it only on the first call |
| `tests/integration/test_budget_exhausted_names_the_refusal.py::test_review_pr_completes_on_the_subscription_and_names_it_in_json_and_comment` | end to end on fakes, default setting: the review completes, `provider.refusal == budget_exhausted`, `provider.served_by == claude_code/…`, archive comment matches `^budget exhausted: \d+\.\d\d of \d+\.\d\d USD since \d{4}-\d{2}-\d{2}; reviewed on the subscription` | complete without the line |
| `::test_review_pr_ends_error_under_refuse` | `on_exhausted=refuse` → `final_verdict == ERROR`, same figures, `next hop not taken` | approve |
| `tests/unit/test_budget_window.py::test_month_rollover_resets_the_window` | D9: November's spend refuses a call at 2026-11-30T23:59Z; the same call at 2026-12-01T00:00Z is admitted against 0.00, on one cached configuration | compute the window once at load |
| `::test_december_to_january_rolls_the_year` | D9: 2026-12-31 counts December, 2027-01-01 starts `2027-01-01..2027-01-31` | keep the year of the configuration day |
| `::test_period_defaults_to_monthly_without_since` | D9 default, the window of the current UTC month | default to `since` today |
| `::test_period_defaults_to_since_when_since_is_set` | D9 default: an existing `REPOACH_BUDGET_SINCE` keeps 0.4's window and text | default to `monthly` always |
| `::test_monthly_with_an_explicit_since_is_refused_by_name` | D9: `ProviderConfigError` naming both settings, from env and from `repoach.toml` | silently pick either |
| `::test_since_period_without_a_since_is_refused_by_name` | D9: `period=since` alone is refused by name | fall back to the first recorded day |
| `::test_refusal_and_budget_line_name_the_monthly_window` | D7: `window 2026-12-01..2026-12-31 (monthly)` in the refusal and the line | print `since` |
| `::test_repoach_budget_and_doctor_name_the_window` | D7: `repoach budget --json` (`period`, `until`, line) and `doctor`'s `budget=` line | drop the window from the CLI |
| `tests/unit/test_budget_gate_dispatch.py::test_a_messages_client_reads_the_monthly_window_in_the_headers` | D7: `x-repoach-budget` names the window | header without the window |
| `tests/unit/test_ci_review.py::TestInProcessProviders::test_a_metered_job_with_a_conflicting_period_is_refused_before_it_runs` | D9: `config_error` with the sentence, nothing started | run the job |
| `tests/unit/test_ci_review.py::TestInProcessProviders::test_the_checkout_budget_section_never_changes_the_ci_verdict` | D10: a checkout `repoach.toml` with a higher `usd`, another `period` or `on_exhausted = "refuse"` leaves the preflight verdict as the environment alone gives it, and every child started carries `REPOACH_BUDGET_ENV_ONLY=1` | read `[budget]` from the checkout when `REPOACH_BUDGET_USD` is unset |
| `tests/unit/test_budget_window.py::test_env_only_ignores_the_checkout_budget_section` | D10: under `REPOACH_BUDGET_ENV_ONLY=1` `load_budget_config` takes `usd`, `period` and `on_exhausted` from the environment and the defaults, never from `repoach.toml` | read the file whatever the variable |
| `tests/unit/test_budget_gate_dispatch.py::test_a_turn_with_a_billed_failover_and_a_refused_hop_sums_the_cost_and_keeps_the_latest_budget` | D7: one `/v1/agent` turn with a billed failover, a refused hop and a served metered hop reports the summed `cost_usd`, the refusal and the latest `budget` | keep one event's cost, the first `budget`, or the last event alone |
| `tests/unit/test_budget_guard.py::test_direct_failed_call_billing_by_status` | a direct call refused with 401 or 402 records no row; a 500, a timeout or an interrupt records the upper bound; every case releases the hold | bill every failure, bill none, bill a 4xx that is not 401/403/400/404/422 (the 402 case), or skip the release |
| `tests/unit/test_ci_review.py::TestInProcessProviders::test_gateway_env_forwards_budget_vars_and_env_only` | D10: `gateway_env` forwards every `BUDGET_VARS` value stripped, drops blank ones and forces `REPOACH_BUDGET_ENV_ONLY=1` | copy blank values, or keep the job's own `REPOACH_BUDGET_ENV_ONLY` |
| `tests/unit/test_budget_guard.py::test_request_prompt_tokens_counts_system_messages_and_tools` | D2 (0.9): adding a system, a message or a tool raises the estimate; the estimate is ≥ the gateway's `get_token_count` on a request built from a fixture file | drop `tools` (or `system`) from the counted parts |
| `tests/unit/test_budget_guard.py::test_request_max_tokens_falls_back_to_the_default` | the request's `max_tokens`, else the default when it is None or absent | return the default always |
| `tests/unit/test_budget_guard.py::test_estimator_name_states_the_shipped_rule` | `ESTIMATOR_NAME == "ceil(chars / 3.0)"`; 0 → 0, 32 → 11, 33 → 11, -5 → 0 | round down, or change 3.0 |
| `tests/unit/test_budget_guard.py::test_the_estimator_rule_has_one_home` | G8: `"/ 3.0"` appears in `providers/budget.py` alone across `src/repoach/**/*.py` | a second copy of the rule in `budget_gate.py` |
| `tests/unit/test_budget_guard.py::test_record_upper_bound_takes_the_reported_counts_over_the_bound` | D11: a reported prompt count replaces the estimate, a reported output above `max_tokens` is kept, `price_source` ends `upper bound, call incomplete` | always take the estimate, or cap the output at `max_tokens` |
| `tests/unit/test_budget_guard.py::test_failed_call_is_billed_by_status` | D11: None → billed; 400, 401, 404, 429, 499 → not; 500, 529 → billed; 422 with `output_cap_exceeded` → billed | bill every 4xx, or ignore `output_cap_exceeded` |
| `tests/unit/test_budget_guard.py::test_estimate_keeps_the_calibrated_margin_over_the_vendor_count_on_the_fixture_prompts` | the estimate on the five fixtures reaches at least 107 % of the `cl100k_base` count (0.14, calibrated margin ≥ 10.2 % on `chains.env`) | lower the margin |
| `tests/unit/test_budget_gate_dispatch.py::test_upstream_4xx_releases_hold_but_5xx_and_output_cap_record_upper_bound` | D11 on the walk: in-band 400/401/404/429 and a raised 400 → no row; in-band 500/529, a raised 503 and a reply past its cap → one upper-bound row; tokens then an in-band 400 → a row with the reported input; every case releases the hold | book an in-band 4xx at the upper bound (the `1081cd2` defect), or skip the release |
| `tests/unit/test_budget_gate_dispatch.py::test_a_refused_status_from_the_real_transport_books_nothing` | D11 through the real `AnthropicMessagesTransport` against a loopback server answering 400: no row, the hold released | settle a peek with an upstream status through `finish` |
| `tests/unit/test_budget_gate_dispatch.py::test_a_refused_budget_retry_books_only_the_first_call` | D11 on the budget retry: an empty billed first call, then a retry refused in-band with a 4xx: one row (the first call), no hold left | settle the retry's peek through `finish` |
| `tests/unit/test_budget_gate_dispatch.py::test_the_budget_retry_reuses_the_provider_the_walk_resolved` | the retry dispatches on the provider the walk resolved: the provider getter is called once for the hop | resolve the provider again in the retry |
| `tests/integration/test_budget_exhausted_names_the_refusal.py::test_review_pr_dry_run_counts_the_metered_calls_and_the_tail[in_flight]` | 0.10: every reviewer's call reaches an upstream before any answers (a gated fake upstream), `BUDGET = "0.10"`: the held estimates refuse at least one call, which the tail serves and the fallback names | let a held estimate stop counting before its row lands; the old numbers (budget 1, 100 000 reported input tokens) make it red at metered 4, tail 0 |
| `::test_review_pr_dry_run_counts_the_metered_calls_and_the_tail[one_at_a_time]` | 0.10: one reviewer at a time (`ReviewTeamOrchestrator(max_workers=1)`): the first recorded call (0.122 USD) passes the budget and `(metered, tail) == (1, 3)` | admit a call on the estimate alone, ignoring the recorded total |
| `tests/unit/test_budget_window.py::test_budget_cmd_exits_2_on_unreadable_config` | D7: `repoach budget` under `REPOACH_BUDGET_PERIOD=monthly` with `REPOACH_BUDGET_SINCE` set exits 2, stderr starts `repoach: budget configuration invalid`, no traceback | remove the `except` of `budget_cmds.py:56-58` |
| `tests/unit/test_budget_guard.py::test_is_metered_provider_meters_the_anthropic_host_under_any_name` | 0.14: the predicate meters `api.anthropic.com` under any name, keeps the named providers metered with an empty host, and meters neither another host nor an empty host | meter by name only, or meter any non-empty host |
| `tests/unit/test_budget_guard.py::test_resolved_host_reads_the_transport_base_url_and_candidate_host_falls_back` | 0.14: `resolved_host` reads `_base_url`'s hostname (`""` when the transport names none), `candidate_host` falls back to `DEFAULT_HOST`, `is_metered` combines the two per candidate | drop the fallback, or read the provider config instead of the transport |
| `tests/unit/test_budget_gate_dispatch.py::test_a_renamed_provider_at_the_anthropic_host_is_refused_when_the_budget_is_exhausted` | 0.14, #340: chain `openai_compatible/claude-opus-5-5` whose provider's base URL is `https://api.anthropic.com/v1`, budget 0.001: zero requests on it, the `claude_code` tail serves, `refusal == budget_exhausted`, `served_by == claude_code/opus`, one `budget_exhausted_fallback` log | meter by provider name only |
| `::test_a_provider_at_another_host_is_dispatched_without_metering` | 0.14: the same chain with base URL `https://api.example.com` under a 0.001 budget is dispatched, holds no reservation and writes no spend row | meter by any base URL |
| `tests/unit/test_budget_window.py::test_budget_cmd_prints_no_recent_calls` | D7: an empty table prints `recent: no metered call recorded` and no `recent: last` | remove `budget_cmds.py:76-78` |
| `tests/unit/test_chain_status.py::test_chain_status_prints_budget_line_when_health_reports_it` | D7: a `/health` `budget.line` is printed as `  budget:  <line>` right after `  proxy: reachable` | remove `chain_status.py:161-163` |
| `tests/unit/test_chain_status.py::test_chain_status_ignores_a_non_dict_budget` | D7: a string, a list, `{}` or `{"line": ""}` as `budget` prints no `budget:` line and the breaker lines still render | remove the `isinstance` check |
| `tests/unit/test_budget_gate_dispatch.py::test_each_refusal_under_refuse_reaches_the_client_as_its_named_error` | parametrised over `REFUSAL_ERRORS`: under `on_exhausted=refuse`, every code (`budget_exhausted`, `unpriced_model`, `budget_ledger_unwritable`) reaches `ProxyGatewayClient` through the real gateway app as `REFUSAL_ERRORS[code]`, and neither fake upstream receives a request | drop a code from `BUDGET_ERROR_CODES` (`agent_dispatcher.py:72-74`) or from `REFUSAL_ERRORS` (`budget.py:281-285`), or add a key to `REFUSAL_ERRORS` alone |
| `tests/unit/test_capability_gateway_dispatcher.py::test_metering_events_sum_their_costs_and_a_costless_event_keeps_the_sum` | D7: `aggregate_sse_stream` sums the `cost_usd` of its metering events; a costless event, first or last, keeps the sum, and a refusal it carries is kept | merge a `None` value over an earlier cost, or keep the last cost alone (`agent_dispatcher.py:354-360`) |
| `tests/unit/test_ci_review.py::TestInProcessProviders::test_a_metered_job_with_an_invalid_budget_value_names_the_variable` | D10: an invalid `REPOACH_BUDGET_USD`, `_SINCE` or `_WARN_RATIO` ends the job `config_error` before anything starts, the reason naming the variable, the validator's sentence and the unset message, in both metered modes | return the unset message alone (`advisory.py:736`) |
| `tests/unit/test_project_config.py::test_resolve_budget_section_names_the_origin_of_an_invalid_value` | D4: an invalid environment value is refused prefixed by its variable; an invalid `repoach.toml` value is refused earlier by `load_project_config` as `key 'budget.<key>'` | name every value `[budget].<key>` (`config.py:548`) |
| `tests/unit/test_ci_review.py::TestInProcessProviders::test_budget_vars_carry_every_resolver_variable` | D4/D10: `BUDGET_VARS` holds every name of `BUDGET_ENV_NAMES`, the workspace id and the ledger path | drop `REPOACH_BUDGET_WARN_RATIO` from a hand-written `BUDGET_VARS` |
| `tests/unit/test_budget_gate_dispatch.py::test_health_carries_the_budget_line_and_its_figures` | G5/D7: an authenticated `/health` carries `budget` with the line, `on_exhausted` and the six figures | delete the `budget` key (`routes.py:257`) |
| `tests/unit/test_budget_gate_dispatch.py::test_health_budget_is_unavailable_when_the_configuration_or_the_ledger_cannot_be_read` | D7: a conflicting period or a spend table that is not a database gives `{"line": "unavailable (<error type>)"}` and `/health` stays 200 | re-raise at `routes.py:267`, or catch `ProviderConfigError` alone (`:266`) |
| `tests/unit/test_budget_window.py::test_doctor_names_the_setting_of_a_zero_budget` | G7: with no budget set `doctor` prints the `budget=0 USD` line naming `REPOACH_BUDGET_USD` and `[budget].usd` | never take the zero branch (`doctor_cmds.py:298`) |
| `tests/unit/test_budget_window.py::test_doctor_reports_an_unreadable_budget_configuration_as_a_problem` | D7: a refused configuration prints `budget=unreadable (ProviderConfigError)` and adds the sentence to the problems | drop the problem (`doctor_cmds.py:296`) |
| `tests/unit/test_anthropic_key_kind.py::test_a_committed_env_file_never_supplies_the_workspace_id` | D6 (0.11): a tracked `.repoach.env` or `.env` holding the workspace id is never sent: the call to the fake upstream carries no `anthropic-workspace-id` | `is_tracked` always False (`core/paths.py:471`): the `.env` case; `.repoach.env` is also held by `PROJECT_ENV_ALLOWED` |
| `tests/unit/test_budget_gate_dispatch.py::test_an_unbootable_provider_is_skipped_by_name_and_the_next_hop_serves` | 0.11, D12: through the real gateway app and the real `ProviderRegistry`, a chain `anthropic/claude-opus-5-5` (no credential, so its factory raises) then a fake `claude_code/opus`: `/v1/agent` answers 200 with the tail's text, one `proxy_chain_skip_unbootable` event names the candidate and the missing variable, `/health` `breaker` carries the ref under `provider_unbootable`, no key character in any event | convert the boot error into an HTTP 503 (`dependencies.py`), or call the getter unguarded in the walk |
| `tests/unit/test_budget_gate_dispatch.py::test_a_chain_with_no_bootable_provider_fails_naming_every_skipped_cause` | 0.11, D12: a chain of two unbootable refs (`anthropic`, `open_router`, no credentials) ends `stop_reason == "error"` with `chain_exhausted`, the message naming both refs with `provider_unbootable` and no variable name (0.12), each `proxy_chain_skip_unbootable` event naming its missing variable | name only the last error, or put the factory message in the body |
| `tests/unit/test_budget_gate_dispatch.py::test_an_unbootable_provider_message_is_scrubbed_from_the_log_and_kept_out_of_the_body` | 0.12, D12: a registry whose `anthropic` boot error quotes a credentialed URL and a `ghp_` token; neither secret appears in any log event nor in the response, the `proxy_chain_skip_unbootable` event carries the message as `redact_error` leaves it, the `chain_exhausted` body is `<ref> skipped: provider_unbootable` | log `exc.message` raw, or join it into the body |
| `tests/unit/test_budget_gate_dispatch.py::test_a_direct_resolution_of_an_unbootable_provider_answers_503_without_the_secret` | 0.12, D12: a route outside the chain walk calls `dependencies.resolve_provider("anthropic")` against the same leaky registry; it answers 503 with `provider anthropic: provider_unbootable`, a formatted log line (tracebacks included) carries the `redact_error` text, and neither secret appears in the body or the log | let the raw boot error reach the app's `ProviderError` handler (401 with the factory message), or chain it so a traceback quotes it |
| `tests/unit/test_ci_review.py::test_metered_budget_problem_returns_none_for_unmetered_modes` | D10: every mode outside `METERED_MODES` returns None, with no budget and with `REPOACH_BUDGET_USD=-1`; the same environment is refused for `direct` and `anthropic` | remove the mode check (`advisory.py:731-732`) |
| `tests/unit/test_ci_review.py::test_metered_budget_problem_reads_a_blank_budget_as_unset` | D4/D10: `""` and `"   "` return exactly `BUDGET_UNSET_MESSAGE` in both metered modes | treat a blank value as set (`config.py:540`) |
| `tests/unit/test_ci_review.py::test_metered_budget_problem_names_a_negative_budget` | D10: `-1` returns the variable, the validator's sentence, then the unset sentence | return the unset sentence alone (`advisory.py:736`) |
| `tests/unit/test_ci_review.py::TestInProcessProviders::test_ci_variables_name_each_budget_variable_once` | D4: `CI_VARIABLES` names each variable once and holds every `BUDGET_VARS` name | skip `BUDGET_VARS[1:]` with the `usd` row moved last in `BUDGET_ENV_NAMES` |
| `tests/unit/test_project_config.py::test_resolve_budget_period_honours_an_explicit_period` | D9: `period=since` with a first day is `since`, `period=monthly` without one is `monthly` | the explicit branch returns the other period (`config.py:409-410`) |
| `tests/unit/test_project_config.py::test_resolve_budget_period_explicit_wins_and_conflict_raises` | D9: both explicit periods, both defaults (`since` with a first day, `monthly` without), and both refused pairs raise `ValueError` | delete the raise (`config.py:407-408`), or swap the default (`:411`) |

## Success conditions

- C1: with `REPOACH_BUDGET_USD=1`, a fake Anthropic transport and a fake `claude_code` tail, `repoach review pr <n> --dry-run` makes on the metered transport exactly the calls whose cumulative estimate fits in 1 USD, finishes the rest on the tail, and prints the fallback line; oracle: the metered fake's request count equals the number of rows in `anthropic_spend`, and the tail's count equals the remaining lens and judge calls.
- C2: on the owner's gateway after SP-REVIEW-CHAINS-ANTHROPIC-FIRST, `repoach budget` after one Yoob review shows `spent` grown by the review's `cost.review_usd` ± one cent; oracle: the Anthropic console's usage for the same day agrees within 5 %.
- C3 (amended 0.11): a `sk-ant-usr…` key in `.env` without a workspace id makes `repoach doctor` warn with `USER_KEY_WARNING` (not a problem) and the gateway boot the provider and send its calls without the header; the printed text contains none of the key's characters past `sk-ant-usr`; oracle: `grep -c <the key's 8th to 20th characters> <log>` → 0.
- C6 (0.11): on a gateway whose `anthropic` provider cannot boot, a review whose chains list `claude_code/*` next completes on `claude_code/*`; oracle: the gateway log holds `proxy_chain_skip_unbootable` and no 503 answer to `/v1/agent`.
- C4: `pytest -q tests/unit/test_prices_current_models.py` is green on the day the rows are written and `python -c "from repoach.providers.prices import prices_stale; from datetime import date; print(prices_stale(date.today()))"` prints `False`.
- C5: no review on fakes carries `provider.refusal` without the fallback (or refusal) sentence in its archive comment and JSON; oracle: the integration test, and `pytest -q tests/unit/test_review_transport_error_verdict.py` stays green under `refuse`.

## Architecture Impact
- Adds dependency: SP-ANTHROPIC-BUDGET-GUARD -> SP-USAGE-LEDGER (prices and the per-call row shape are reused; the ledger stays the after-the-fact record)
- Adds dependency: SP-ANTHROPIC-BUDGET-GUARD -> SP-PROVIDER-DIRECT-ANTHROPIC, SP-UNIVERSAL-PROVIDERS (the direct provider calls `admit` and `record_spend`; `select.py` learns the key kind and the header)
- Adds dependency: SP-ANTHROPIC-BUDGET-GUARD -> SP-FAILOVER-SKIPS-BLOCKED-PROVIDER, SP-BREAKER-PROVIDER-SCOPE (the pre-dispatch skip and the provider-wide reason reuse their hooks)
- Adds dependency: SP-ANTHROPIC-BUDGET-GUARD -> SP-CREDITS-CHECK, SP-CHAIN-STATUS-DIGEST (`/health` and `chain-status` gain the budget line next to the credits line)
- Adds dependency: SP-ANTHROPIC-BUDGET-GUARD -> SP-REVIEW-TRANSPORT-ERROR-VERDICT (a refused model is `ERROR`)
- Adds dependency: SP-ANTHROPIC-BUDGET-GUARD -> SP-PROXY-STATE-PERSIST (the table lives in the gateway's state database)
- Adds dependency (0.11): SP-ANTHROPIC-BUDGET-GUARD -> SP-PROVIDER-TRANSPORT-SPI (D12's tests build the chain on the real `ProviderRegistry`, whose factories fail to boot)
- New table `anthropic_spend`; `budget.py` imports `prices.py` and `core.config` only; no cycle.

### Settled in review (PR #339)

- `key_kind` lives in `providers/budget.py`; `select.py` imports `WORKSPACE_ID_VAR` from `core/anthropic_keys.py` (0.11: `require_usable_key` is removed with the D6 refusal).
- The refusal classes and `REFUSAL_ERRORS` live in `providers/budget.py`; `agent_engine/adapters.py` imports the mapping.
- `get_proxy_service` is the composition root; `/health` builds the budget object in `routes.py`, like `credits`.
- The registry reads the workspace id with `configured_env_value`, not through `Settings`.
- The spend table lives in `breaker_probe_seed_db`; `REPOACH_BUDGET_DB_PATH` moves it.
- Deferred: #344 (refusal code names), #345 (walk accumulator), #346 (reserved events, `Decimal` parse).

## Diagram
```mermaid
flowchart TD
    R[request for anthropic/<model>] --> P{price row?}
    P -->|no| U[refused: unpriced_model]
    P -->|yes| E[estimate = prompt x in + max_tokens x out]
    E --> A{spent + estimate <= budget?}
    A -->|no| X[refused: budget_exhausted -> refuse chain or named next hop]
    A -->|yes| D[dispatch] --> S[record real usage -> anthropic_spend]
    S --> L[report: cost, budget line, served_by]
```

## Acceptance Criteria
- [ ] AC1: `pytest -q tests/unit/test_budget_guard.py tests/unit/test_budget_gate_dispatch.py` → green: refusal before dispatch with the figures, upper-bound estimate, real usage recorded, budget 0 refuses, warn once, gateway skip and named next hop. Today (`5354767`): the files do not exist and `grep -rn budget_exhausted src/` → 0.
- [ ] AC2: `pytest -q tests/unit/test_prices_current_models.py tests/unit/test_anthropic_key_kind.py` → green: three priced ids, `claude-haiku-5-5` refused as `unpriced_model`, user-level key without a workspace id sent without the header and warned by `doctor` (0.11), header sent when the id is set. Today: `price_row("api.anthropic.com", "claude-opus-5-5", on=date.today())` → `None`.
- [ ] AC3: `pytest -q tests/integration/test_budget_exhausted_names_the_refusal.py` → green: `ERROR` with the line in JSON and archive comment.
- [ ] AC4: `repoach arch check --base origin/develop` → `edge-honesty: ok`.
- [ ] AC5: `docs/merge_gate.md` gains a `budget exhausted` row in its refusal table and `README.md:51` names the budget variables next to the key.
- [ ] AC6 (2026-12-01): `pytest -q tests/unit/test_budget_window.py tests/unit/test_budget_gate_dispatch.py::test_a_messages_client_reads_the_monthly_window_in_the_headers "tests/unit/test_ci_review.py::TestInProcessProviders::test_a_metered_job_with_a_conflicting_period_is_refused_before_it_runs"` → green: month and year rollover, both default resolutions, both named refusals, the window in the refusal, the line, `repoach budget`, `doctor` and the headers. Today (0.4 tree): `test_month_rollover_resets_the_window` fails, since the window is `since` the first recorded day and never resets. `src/repoach/project/repoach.toml.template`, `repoach.toml`, the README budget rows, `ci_entry/variables.py` and the CI refusal sentence of `ci_entry/advisory.py` name `REPOACH_BUDGET_PERIOD`.
- [ ] AC7 (0.7): `pytest -q "tests/unit/test_ci_review.py::TestInProcessProviders::test_the_checkout_budget_section_never_changes_the_ci_verdict" tests/unit/test_budget_window.py::test_env_only_ignores_the_checkout_budget_section` → green: the D10 rows of the Tests table. Today (0.6 tree, `ec8000c`): the first fails, since a checkout `[budget] usd = "500"` turns the `config_error` of an unset `REPOACH_BUDGET_USD` into a review (`advisory.py:726-731`).
- [ ] AC8 (0.8): `pytest -q tests/unit/test_budget_gate_dispatch.py::test_a_turn_with_a_billed_failover_and_a_refused_hop_sums_the_cost_and_keeps_the_latest_budget tests/unit/test_budget_guard.py::test_direct_failed_call_billing_by_status tests/unit/test_budget_guard.py::test_a_direct_call_that_fails_after_it_was_sent_is_recorded_at_its_upper_bound tests/unit/test_budget_guard.py::test_a_direct_call_the_upstream_refused_is_not_recorded "tests/unit/test_ci_review.py::TestInProcessProviders::test_gateway_env_forwards_budget_vars_and_env_only"` → green. These characterise shipped behaviour: each is red under the mutation its Tests row names.
- [ ] AC9 (0.9): `pytest -q tests/unit/test_budget_guard.py::test_request_prompt_tokens_counts_system_messages_and_tools tests/unit/test_budget_guard.py::test_request_max_tokens_falls_back_to_the_default tests/unit/test_budget_guard.py::test_estimator_name_states_the_shipped_rule tests/unit/test_budget_guard.py::test_the_estimator_rule_has_one_home tests/unit/test_budget_guard.py::test_record_upper_bound_takes_the_reported_counts_over_the_bound tests/unit/test_budget_guard.py::test_failed_call_is_billed_by_status tests/unit/test_budget_guard.py::test_direct_failed_call_billing_by_status tests/unit/test_budget_gate_dispatch.py::test_upstream_4xx_releases_hold_but_5xx_and_output_cap_record_upper_bound tests/unit/test_budget_gate_dispatch.py::test_a_refused_status_from_the_real_transport_books_nothing tests/unit/test_budget_gate_dispatch.py::test_a_refused_budget_retry_books_only_the_first_call tests/unit/test_budget_gate_dispatch.py::test_the_budget_retry_reuses_the_provider_the_walk_resolved` → green. Today (`1081cd2`): the in-band 400 case of the walk books an upper-bound row and the 402 case of the direct route books one too; `grep -rn "/ 3.2" src/repoach --include=*.py` also finds `llm_proxy/routing/budget_gate.py`.
- [ ] AC10 (0.10): `pytest -q tests/integration/test_budget_exhausted_names_the_refusal.py tests/unit/test_budget_window.py::test_budget_cmd_exits_2_on_unreadable_config tests/unit/test_budget_window.py::test_budget_cmd_prints_no_recent_calls tests/unit/test_chain_status.py::test_chain_status_prints_budget_line_when_health_reports_it tests/unit/test_chain_status.py::test_chain_status_ignores_a_non_dict_budget tests/unit/test_budget_gate_dispatch.py::test_each_refusal_under_refuse_reaches_the_client_as_its_named_error` → green, every test of the integration file under both schedules (`in_flight`, `one_at_a_time`). Today (`c8b2d85`): CI on Python 3.11 failed `test_review_pr_dry_run_counts_the_metered_calls_and_the_tail` at metered 4, tail 0, which the `in_flight` schedule makes deterministic under the old numbers.
- [ ] AC12 (2026-12-06): `pytest -q tests/unit/test_budget_guard.py tests/unit/test_budget_gate_dispatch.py` → green, including the four 0.14 selectors of the Tests table. Today (0.13): `test_a_renamed_provider_at_the_anthropic_host_is_refused_when_the_budget_is_exhausted` fails, since `openai_compatible/*` pointed at `api.anthropic.com` is not metered by name.
- [ ] AC11 (0.11): `pytest -q tests/unit/test_budget_gate_dispatch.py::test_an_unbootable_provider_is_skipped_by_name_and_the_next_hop_serves tests/unit/test_budget_gate_dispatch.py::test_a_chain_with_no_bootable_provider_fails_naming_every_skipped_cause tests/unit/test_budget_gate_dispatch.py::test_an_unbootable_provider_message_is_scrubbed_from_the_log_and_kept_out_of_the_body tests/unit/test_anthropic_key_kind.py` → green (the third selector, 0.12). Today (`40a69fe`): the first answers 503 (`ANTHROPIC_API_KEY is not set`) with the tail never called, and `test_user_level_key_without_workspace_id_is_sent_without_the_header_and_doctor_warns` fails on the `ProviderConfigError` of the direct route.
- [ ] AC13 (0.14): `pytest -q tests/unit/test_budget_guard.py::test_estimate_keeps_the_calibrated_margin_over_the_vendor_count_on_the_fixture_prompts` → green: the calibrated estimator keeps a measured margin over the vendor tokenizer count on the five fixture prompts, and `grep -rn "/ 3.0" src/repoach --include=*.py` finds only `providers/budget.py`. Today (`HEAD`): the test and the grep pass with the 3.0 rule.

## Open Questions
- None. Decided by the owner on 2026-11-15:
  - Q1 (user-level keys): accepted with `REPOACH_ANTHROPIC_WORKSPACE_ID`, the header sent on every call; refused by name without it (D6). Superseded on 2026-12-02 (0.11, F12): without the id the key is sent without the header and `doctor` warns.
  - Q2 (`on_exhausted` default): `next_hop` — « de toute façon on a le plan en fallback »; the fallback to the `claude_code` tail is named in the log and in the review output, never silent, and the total keeps counting (D3). The recommendation (`refuse`) was not taken; `refuse` stays as the explicit setting.
  - Q3 (budget figure): `REPOACH_BUDGET_USD=108` once, `REPOACH_BUDGET_SINCE=` the top-up day, reset by hand at the next top-up. Superseded on 2026-12-01 (D9): 100 EUR per calendar month, `REPOACH_BUDGET_SINCE` unset so the period is `monthly`.
