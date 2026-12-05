---
id: SP-PROXY-GEMINI-PROVIDER
title: Gemini API as a first-class provider in the chain-failover gateway
version: 0.4
status: approved
author: agent
created: 2026-11-09
updated: 2026-12-03

owns:
  code: [tests/unit/test_proxy_gemini_provider.py]
  resources: []

depends_on: [SP-CHAINS-THINKING-CLASS, SP-PROXY-FIRST-BYTE-DEADLINE, SP-PROVIDER-INIT-DEDUP, SP-PROVIDER-TRANSPORT-SPI, SP-CHAINPILOT-REASONING-WIRE-GENERIC, SP-UNIVERSAL-PROVIDERS, SP-CHAINPILOT-CATALOG-MODELS, SP-CHAINPILOT-MATRIX]
provides_to: []

constraints:
  gemini_default_base_url: "https://generativelanguage.googleapis.com/v1beta/openai"
  credential_env: "GEMINI_API_KEY"
  repoach_credential_alias: "REPOACH_GEMINI_API_KEY"
  google_api_key_read: false
  swept_by_chainpilot: false
---

# Gemini API as a first-class provider in the chain-failover gateway

## Amendment (0.3, 2026-12-03): re-measured, unswept, unguarded by name, one measured thinking class

Spec review of the PR #292 split (2026-12-03). Changes:

- Context re-measured on `develop` `ece973f`, merged into this branch as
  `39f5fdc`; F1, F2, F4 and F5 carry the new line numbers, F6 to F9 are new.
- D1: `gemini` joins `UNSWEPT_PROVIDERS` (G5, AC6).
- D2: gateway Gemini spend is outside the budget guard, as a Non-Goal (NG5).
- D3: G4 no longer classifies Gemini families as `hybrid`; only
  `gemini/gemini-2.5-pro` is classed, `reasoner`, from a cited source; the
  substring patterns `gemini-2.5`, `gemini-3.`, `gemini-4-` are removed
  (AC4, AC5).
- D4: the README Providers section names the gateway ref and its key rule (G6).
- Failure scenarios cite SP-ANTHROPIC-BUDGET-GUARD D12 for a missing key.
- New sections: Decisions, End state, Easy solution rejected, Hard part,
  Tests, Success conditions. ACs are `- [ ]` until verified on this branch.

## Intent

`SP-UNIVERSAL-PROVIDERS` (slice 2) added `gemini` as a direct in-process
provider (`REPOACH_PROVIDER=gemini`), posting to Google's
OpenAI-compatible endpoint (`https://generativelanguage.googleapis.com/v1beta/openai`)
with `REPOACH_GEMINI_API_KEY` / `GEMINI_API_KEY` / `GOOGLE_API_KEY`
(the direct route's own precedence, unchanged here).
Inside the chain-failover gateway (`src/repoach/llm_proxy/`), however,
`PROVIDER_DESCRIPTORS` (`catalog.py`) has no `gemini` entry, so a tier
chain (`MODEL_OPUS`, `MODEL_SONNET`, `MODEL_HAIKU` in `chains.env` or a
CI job proxy) cannot include `gemini/<model>` hops without hijacking the
single `openai_compatible` slot. This spec adds the `gemini` descriptor
and settings to the gateway so `gemini/<model>` is a first-class chain
candidate alongside `cerebras`, `groq`, `deepseek`, `kimi`, `openai` and
`anthropic`.

## Context

Measured 2026-12-03 on `develop` `ece973f` (merged into this branch as `39f5fdc`):

| # | Fact | Where |
|---|---|---|
| F1 | `GEMINI_CREDENTIAL_NAMES = ("REPOACH_GEMINI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY")` and `GEMINI_DEFAULT_BASE = "https://generativelanguage.googleapis.com/v1beta/openai"` serve the direct route | `src/repoach/providers/select.py:91-99` |
| F2 | `PROVIDER_DESCRIPTORS` defines `nvidia_nim`, `open_router`, `claude_code`, `kimi`, `groq`, `cerebras`, `deepseek`, `openai`, `anthropic` and `openai_compatible`; `gemini` is absent | `src/repoach/llm_proxy/providers/catalog.py:111-201` |
| F3 | `defaults.py` holds the default base URLs for every gateway provider; `GEMINI_DEFAULT_BASE` lives in `select.py` instead | `src/repoach/llm_proxy/providers/defaults.py`, `src/repoach/providers/select.py:98` |
| F4 | `Settings` has `openai_api_key` … `openai_compatible_base_url` and no `gemini_api_key` | `src/repoach/llm_proxy/config/settings.py:256-276` |
| F5 | `_BESPOKE_FACTORIES` (`registry.py:119`) names the providers with their own factory, `anthropic` among them (`_create_anthropic`, `registry.py:97`); every other `openai_chat` provider is built by `_build_generic_openai` (`registry.py:56`) | `src/repoach/llm_proxy/providers/registry.py` |
| F6 | `UNSWEPT_PROVIDERS = frozenset({"claude_code"})`; `sweep_model_matrix` lists the models of every other descriptor that has a credential | `src/repoach/llm_proxy/providers/model_catalog.py:31`, `src/repoach/llm_proxy/providers/model_matrix.py:147` |
| F7 | `METERED_PROVIDERS = frozenset({"anthropic"})`: the budget guard admits or refuses only `anthropic` calls; `prices.py` prices Gemini models for the direct route's ledger | `src/repoach/providers/budget.py:93` |
| F8 | `classify_thinking` returns the class of the first `THINKING_CLASSIFICATION` pattern that is a substring of the ref, so a bare family pattern also matches `open_router/google/gemini-…` and `antigravity/gemini-…` refs | `src/repoach/llm_proxy/providers/catalog.py:207-224` |
| F9 | Google's thinking guide: Gemini 2.5 Pro cannot turn thinking off (its thinking budget has a non-zero minimum); the other Gemini models either default to no thinking or let the caller disable it | https://ai.google.dev/gemini-api/docs/thinking |

## Decisions (2026-12-03)

- D1 (orchestrator). `gemini` is excluded from the automatic model sweep
  until a ChainPilot spec opts it in. A sweep lists, and its probes call,
  every keyed sweepable provider (F6); with `GEMINI_API_KEY` set for one
  chain hop, the sweep would spend a metered key nobody pointed at it.
- D2 (orchestrator). Gateway `gemini/*` spend is not under the budget
  guard in this PR (NG5). The guard is one concern with its own spec
  (SP-ANTHROPIC-BUDGET-GUARD) and price-model work (estimator, windows,
  refusal wiring); widening `METERED_PROVIDERS` is a second reason to
  revert, so it lands on its own. The orchestrator opens the follow-up.
- D3 (orchestrator). Only a thinking class backed by a cited source is
  written: `gemini/gemini-2.5-pro` is `reasoner` (F9). Every other Gemini
  id stays `unknown`, which the thinking policy already handles. The
  pattern carries the `gemini/` provider prefix so it cannot reclassify
  `open_router/google/gemini-2.5-pro` or `antigravity/gemini-2.5-pro`
  (F8): those refs reach the model through another provider whose
  thinking controls this spec has not measured.
- D4 (orchestrator). The README Providers section says `gemini/<model>`
  is also a gateway chain ref and that the gateway reads only
  `REPOACH_GEMINI_API_KEY` / `GEMINI_API_KEY`, never `GOOGLE_API_KEY`;
  a user with only `GOOGLE_API_KEY` set sees the direct route work and a
  gateway hop skipped, and the README is where that is looked up.
- D5 (orchestrator). AC4 and AC5 follow D3: one `reasoner` id, `unknown`
  for every other Gemini id and for the other providers' Gemini refs.

## End state

A chain can carry `gemini/<model>` hops on the operator's
`GEMINI_API_KEY`; a missing key skips the hop by name and the next ref
serves; ChainPilot never lists or probes Gemini on its own; the README
says which variable the gateway reads and that its Gemini spend is not
budgeted; and `gemini/gemini-2.5-pro` is the one Gemini id with a
thinking class.

## Easy solution rejected

Point the `openai_compatible` slot at Google's endpoint. Rejected: there
is one such slot, so Gemini would take it from any other compatible
server, and every chain ref would read `openai_compatible/<model>`,
which hides the vendor from the breaker, `chain-status` and the review's
`served_by`. Also rejected: classify every `gemini-2.5`, `gemini-3.`,
`gemini-4-` id as `hybrid` (v0.2 G4): no measurement backed it, Gemini
2.5 Pro contradicts it (F9), and the substring patterns reclassified
other providers' refs (F8).

## Hard part

`classify_thinking` is first-substring-match over one shared table
(F8), so a pattern written for one provider applies to every ref that
contains it. The pattern must be specific enough to name the gateway's
`gemini` provider only, and the test must prove that the Gemini refs of
`open_router` and `antigravity` still read `unknown`.

## Goals

- G1: Define `GEMINI_DEFAULT_BASE = "https://generativelanguage.googleapis.com/v1beta/openai"` in `src/repoach/llm_proxy/providers/defaults.py` and import it from both `catalog.py` and `src/repoach/providers/select.py` (single source of truth).
- G2: Add `gemini_api_key: str` to `src/repoach/llm_proxy/config/settings.py` with `_aliases("GEMINI_API_KEY")` (`REPOACH_GEMINI_API_KEY`, then `GEMINI_API_KEY`; `GOOGLE_API_KEY` is deliberately not read: it is a generic Google Cloud name another tool may have set for another API, and a gateway hop never spends a key nobody named for it) (and register `"GEMINI_API_KEY": "REPOACH_GEMINI_API_KEY"` in `_LEGACY_TO_REPOACH_ALIAS`), plus optional `gemini_base_url: str` (`REPOACH_GEMINI_BASE_URL` / `GEMINI_BASE_URL`).
- G3: Add the `"gemini"` `ProviderDescriptor` to `PROVIDER_DESCRIPTORS` in `src/repoach/llm_proxy/providers/catalog.py` with `transport_type="openai_chat"`, `credential_env="GEMINI_API_KEY"`, `credential_url="https://aistudio.google.com/app/api-keys"`, `credential_attr="gemini_api_key"`, `default_base_url=GEMINI_DEFAULT_BASE`, `base_url_attr="gemini_base_url"`, `capabilities=("chat", "streaming", "tools")`.
- G4 (0.3, D3): `THINKING_CLASSIFICATION` gains one entry, `"gemini/gemini-2.5-pro": "reasoner"` (F9). No other Gemini pattern; every other Gemini id, and every `open_router/google/gemini-*` or `antigravity/gemini-*` ref, classifies `unknown`.
- G5 (0.3, D1): `UNSWEPT_PROVIDERS` (`src/repoach/llm_proxy/providers/model_catalog.py`) contains `gemini`, so `sweep_model_matrix` never lists Gemini models, keyed or not.
- G6 (0.3, D4): the README Providers section names `gemini/<model>` as a gateway chain ref, its key rule (`REPOACH_GEMINI_API_KEY`, else `GEMINI_API_KEY`, never `GOOGLE_API_KEY`), and that its spend is not under the budget guard.

## Non-Goals

- NG1: No Google-proprietary `generateContent` REST transport; the gateway uses Google's official OpenAI-compatible `/v1beta/openai/chat/completions` surface via `GenericOpenAIProvider`.
- NG2: No subprocess or CLI invocation (covered by `SP-PROVIDER-ANTIGRAVITY-CLI`).
- NG3: No change to `chains.env` defaults until live cell probes measure the Gemini models under ChainPilot.
- NG4: The direct `gemini` route keeps its own `GEMINI_CREDENTIAL_NAMES` (`SP-UNIVERSAL-PROVIDERS`), which still lists `GOOGLE_API_KEY`; dropping it there changes a shipped route and belongs to that spec.
- NG5 (lifted in 0.4, #353): Gateway `gemini/*` spend is now guarded by SP-ANTHROPIC-BUDGET-GUARD: `METERED_PROVIDERS` includes `"gemini"`, calls are priced against Gemini rows in `prices.py` and refused by name when the budget is reached.
- NG6 (0.3, D3): No measured thinking class for any Gemini id but `gemini-2.5-pro`; a later spec adds a fact row per family before classing it.

## Assumptions

- A1: Google's `/v1beta/openai/chat/completions` endpoint accepts standard Bearer `Authorization: Bearer <GEMINI_API_KEY>` headers, streaming SSE (`data: {...}`), and OpenAI tool definitions, as already relied on by the direct `gemini` route in `SP-UNIVERSAL-PROVIDERS`.

## Interface

Inputs:
- `REPOACH_GEMINI_API_KEY` / `GEMINI_API_KEY`: `str` — API key from Google AI Studio, first non-empty wins. `GOOGLE_API_KEY` is never read by the gateway.
- `REPOACH_GEMINI_BASE_URL` / `GEMINI_BASE_URL`: `str` — optional base URL override (defaults to `https://generativelanguage.googleapis.com/v1beta/openai`).
- Chain model reference: `gemini/<model-slug>` (e.g. `gemini/gemini-2.5-pro`, `gemini/gemini-2.5-flash`).

Outputs:
- `create_provider("gemini", settings)` returns a `GenericOpenAIProvider` configured with `base_url=GEMINI_DEFAULT_BASE` and `api_key=<resolved_key>`.
- `classify_thinking("gemini/gemini-2.5-pro") == "reasoner"`; any other Gemini ref `== "unknown"`.
- `is_sweepable("gemini") is False`.

Errors:
- `AuthenticationError`: raised by `build_provider_config` when a chain dispatches to `gemini/*` and neither `REPOACH_GEMINI_API_KEY` nor `GEMINI_API_KEY` is set (a set `GOOGLE_API_KEY` changes nothing) (`"GEMINI_API_KEY is not set. Add it to your .env file. Get a key at https://aistudio.google.com/app/api-keys"`).

## Behavior

### Nominal
- A chain containing `gemini/gemini-2.5-flash` resolves `"gemini"` in `PROVIDER_DESCRIPTORS`, validates the key via `build_provider_config`, instantiates `GenericOpenAIProvider(config, provider_name="gemini")`, and streams `/chat/completions` from `https://generativelanguage.googleapis.com/v1beta/openai/chat/completions`.

### Edge cases
- Both `REPOACH_GEMINI_API_KEY` and `GEMINI_API_KEY` set -> `REPOACH_GEMINI_API_KEY` wins.
- Only `GOOGLE_API_KEY` set -> `gemini_api_key == ""` and a `gemini/*` hop raises `AuthenticationError` naming `GEMINI_API_KEY`: the key is never borrowed.
- `REPOACH_GEMINI_BASE_URL` set -> overrides `GEMINI_DEFAULT_BASE`.
- `GEMINI_API_KEY` set and a ChainPilot sweep runs -> no request reaches Google; `gemini` is absent from the matrix listings (G5).

### Failure scenarios
- Missing key -> the `gemini` factory raises `AuthenticationError` at boot; the chain walk skips that ref by name as `provider_unbootable` and the next ref serves; a chain with no bootable ref ends `chain_exhausted` naming every skipped ref (SP-ANTHROPIC-BUDGET-GUARD amendment 0.11, D12). The scrubbed log line names `GEMINI_API_KEY`.
- HTTP 401/403/429/5xx from upstream -> mapped by `GenericOpenAIProvider` error handling (`AuthenticationError`, `RateLimitError`, `ProviderError`) like every other `openai_chat` provider.

## Architecture Impact
- Adds dependency: `SP-PROXY-GEMINI-PROVIDER` -> `SP-CHAINS-THINKING-CLASS` (adds `gemini` descriptor and thinking classification in `catalog.py`).
- Adds dependency: `SP-PROXY-GEMINI-PROVIDER` -> `SP-PROXY-FIRST-BYTE-DEADLINE` (adds `gemini_api_key` and `gemini_base_url` fields in `llm_proxy/config/settings.py`).
- Adds dependency: `SP-PROXY-GEMINI-PROVIDER` -> `SP-PROVIDER-INIT-DEDUP` (uses `ProviderConfig` / `BaseProvider`).
- Adds dependency: `SP-PROXY-GEMINI-PROVIDER` -> `SP-PROVIDER-TRANSPORT-SPI` (wires `create_provider("gemini", settings)`).
- Adds dependency: `SP-PROXY-GEMINI-PROVIDER` -> `SP-CHAINPILOT-REASONING-WIRE-GENERIC` (instantiates `GenericOpenAIProvider`).
- Adds dependency: `SP-PROXY-GEMINI-PROVIDER` -> `SP-UNIVERSAL-PROVIDERS` (shares `GEMINI_DEFAULT_BASE` with `src/repoach/providers/select.py`).
- Adds dependency (0.3): `SP-PROXY-GEMINI-PROVIDER` -> `SP-CHAINPILOT-CATALOG-MODELS` (adds `gemini` to `UNSWEPT_PROVIDERS` in `model_catalog.py`).
- Adds dependency (0.3): `SP-PROXY-GEMINI-PROVIDER` -> `SP-CHAINPILOT-MATRIX` (AC6 runs the real `sweep_model_matrix`).
- No dependency on SP-ANTHROPIC-BUDGET-GUARD: its D12 is cited for behaviour, no test imports its code.
- New / changed coupling, cycles, or shared state: none.

## Diagram
```mermaid
flowchart LR
    A["Chain: gemini/gemini-2.5-flash"] --> B["ProviderRegistry.get('gemini')"]
    B --> C["build_provider_config (GEMINI_API_KEY)"]
    C --> D["GenericOpenAIProvider (openai_chat)"]
    D --> E["generativelanguage.googleapis.com/v1beta/openai"]
```

## Tests

| Test | What it pins | Mutation that must turn it red |
|---|---|---|
| `tests/unit/test_proxy_gemini_provider.py::test_gemini_descriptor_registered_and_buildable` | G1, G3: descriptor registered, default and overridden base URL | drop the descriptor, or ignore `gemini_base_url` |
| `::test_gemini_api_key_precedence_repoach_then_gemini_never_google` | G2: precedence, `GOOGLE_API_KEY` never read | add `GOOGLE_API_KEY` to the aliases |
| `::test_gemini_missing_key_raises_authentication_error_with_aistudio_url` | the boot error names the variable and the URL | change `credential_env` or `credential_url` |
| `::test_gemini_chain_parses_and_classifies_thinking` | G4: `gemini/gemini-2.5-pro` is `reasoner`, other Gemini ids `unknown` | restore a `gemini-3.` or `gemini-4-` pattern, or class 2.5 Pro `hybrid` |
| `::test_gemini_thinking_pattern_leaves_other_providers_gemini_refs_unknown` | G4, D3: `open_router/google/gemini-*` and `antigravity/gemini-*` stay `unknown` | write the pattern without its `gemini/` prefix |
| `::test_gemini_is_not_swept_even_with_a_key` | G5: a keyed sweep sends no request to Google and lists no `gemini` | drop `gemini` from `UNSWEPT_PROVIDERS` |
| `tests/unit/test_model_catalog.py::test_sweepability_excludes_claude_code` | `UNSWEPT_PROVIDERS` is exactly `{claude_code, gemini}` | add or drop a provider |

## Success conditions

- C1: every AC selector below passes on this branch.
- C2: `scripts/ci_local.sh --fast` passes.
- C3: `git diff origin/develop...HEAD | wc -c` stays under 140 000.
- C4: `budget.py` is unchanged on this branch (`git diff origin/develop...HEAD -- src/repoach/providers/budget.py` is empty).

## Acceptance Criteria

- [ ] AC1: `pytest -q tests/unit/test_proxy_gemini_provider.py::test_gemini_descriptor_registered_and_buildable` — `"gemini"` is in `SUPPORTED_PROVIDER_IDS`, `create_provider("gemini", settings)` returns a `GenericOpenAIProvider` with `base_url == "https://generativelanguage.googleapis.com/v1beta/openai"`.
- [ ] AC2: `pytest -q tests/unit/test_proxy_gemini_provider.py::test_gemini_api_key_precedence_repoach_then_gemini_never_google` — `Settings` resolves `REPOACH_GEMINI_API_KEY` > `GEMINI_API_KEY`, and a set `GOOGLE_API_KEY` alone leaves the key empty and the hop failing with `AuthenticationError`.
- [ ] AC3: `pytest -q tests/unit/test_proxy_gemini_provider.py::test_gemini_missing_key_raises_authentication_error_with_aistudio_url` — `create_provider("gemini", Settings(gemini_api_key=""))` raises `AuthenticationError` naming `GEMINI_API_KEY` and `https://aistudio.google.com/app/api-keys`.
- [ ] AC4: `pytest -q tests/unit/test_proxy_gemini_provider.py::test_gemini_chain_parses_and_classifies_thinking` — `Chain.parse("gemini/gemini-2.5-pro,gemini/gemini-3.8-flash,gemini/gemini-4-argon-high")` succeeds; `classify_thinking` returns `"reasoner"` for `gemini/gemini-2.5-pro` and `"unknown"` for `gemini/gemini-2.5-flash`, `gemini/gemini-3.8-flash` and `gemini/gemini-4-argon-high`.
- [ ] AC5: `pytest -q tests/unit/test_proxy_gemini_provider.py::test_gemini_thinking_pattern_leaves_other_providers_gemini_refs_unknown` — `classify_thinking` returns `"unknown"` for `open_router/google/gemini-2.5-pro`, `open_router/google/gemini-3.8-flash`, `antigravity/gemini-2.5-pro` and `antigravity/gemini-4-argon-high`.
- [ ] AC6: `pytest -q tests/unit/test_proxy_gemini_provider.py::test_gemini_is_not_swept_even_with_a_key` — with `REPOACH_GEMINI_API_KEY` set, `sweep_model_matrix` over the `nvidia_nim` and `gemini` descriptors sends no request to `generativelanguage.googleapis.com` and returns no `gemini` listing; `is_sweepable("gemini") is False`.

## Open Questions

None.
