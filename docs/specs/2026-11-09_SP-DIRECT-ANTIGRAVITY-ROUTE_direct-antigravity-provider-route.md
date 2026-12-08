---
id: SP-DIRECT-ANTIGRAVITY-ROUTE
title: Direct in-process antigravity provider route and doctor preflight
version: 0.4.14
status: approved
author: agent
created: 2026-11-09
updated: 2026-12-08

owns:
  code: [src/repoach/cli/doctor_cmds.py, tests/unit/test_provider_direct_antigravity.py]
  resources: []

depends_on: [SP-PROVIDER-ANTIGRAVITY-CLI, SP-UNIVERSAL-PROVIDERS, SP-UNIVERSAL-PROJECT-CONFIG, SP-USAGE-LEDGER, SP-DB-PATH-XDG, SP-ANTHROPIC-BUDGET-GUARD]
provides_to: []

constraints:
  default_opus_model: "gemini-4-argon-high"
  default_sonnet_model: "gemini-4-argon-medium"
  default_haiku_model: "gemini-3.8-flash-medium"
  agy_min_version: "1.5.8"
---

# Direct in-process antigravity provider route and doctor preflight

## Changelog

- v0.4.14 (2026-12-08): Declare `SP-ANTHROPIC-BUDGET-GUARD` in `depends_on` after `src/repoach/providers/prices.py` moved there from `SP-UNIVERSAL-PROVIDERS` (0.3.2), satisfying `repoach arch check` for `tests/unit/test_provider_direct_antigravity.py`. Docs only.
- v0.4.13 (2026-12-04): PR #361 review, thread `PRRT_kwDOTKBh0c6_hd0Y` (sentinel, major). An absolute `[provider].cli_path` from `repoach.toml` could still point inside the checkout: runner checkout paths are predictable, so a PR could commit the absolute path of its own script. The file's `cli_path` is now also refused when the executable `shutil.which` finds, with symlinks resolved, lies inside `route.root` (also resolved): a symlink outside the checkout that points inside it counts as inside. The `ProviderConfigError` names `[provider].cli_path` and says it must not point inside the repository (G2, AC5). `REPOACH_ANTIGRAVITY_CLI_PATH`, the `PATH` default and `claude_code`'s `cli_path` are unchanged (#362).
- v0.4.12 (2026-12-04): PR #361 review, finding #269 (thread `PRRT_kwDOTKBh0c6_hHtz`). A `[provider].cli_path` read from `repoach.toml` for `agy` must be absolute: `shutil.which` resolves a relative value against the process cwd, often the checkout under review, so a committed `cli_path = "./tools/agy"` could make `doctor` or a review run a repository file as `agy`, and turns keep `GEMINI_API_KEY`. A relative file value now raises `ProviderConfigError` naming `[provider].cli_path` before anything runs (G2, AC5). `REPOACH_ANTIGRAVITY_CLI_PATH` and the `PATH` default are unchanged: the operator's environment is not repository content. `claude_code`'s `cli_path` is unchanged; the cross-kind policy stays #362.
- v0.4.11 (2026-12-04): `owns.code` keeps only the files no other spec owns (`doctor_cmds.py`, this spec's test). `select.py`, `errors.py`, `prices.py` and `tests/provider_fakes.py` stay owned by `SP-UNIVERSAL-PROVIDERS` (it owns `src/repoach/providers/`), and the antigravity `__init__.py`, `client.py` and `probe.py` by `SP-PROVIDER-ANTIGRAVITY-CLI`: claiming them made `repoach arch check` attribute their imports to this spec (7 undeclared edges, the `gate` job failed on 5c017fc). This spec still edits those files, as the shared edits of v0.4.2 describe; it just no longer co-owns them. Docs only.
- v0.4.10 (2026-12-04): PR #361 review round 4. Intent and the dependency line match the diff and `owns.code`: `direct.py` is read but not changed, `errors.py`, `prices.py` and the new `probe.py` are named, and `project/config.py` (`KINDS`, `ProviderSection` docstring) is edited but stays owned by `SP-UNIVERSAL-PROJECT-CONFIG`. Docs only.
- v0.4.9 (2026-12-04): PR #361 review round 4. AC5 adds `test_antigravity_cli_names_origin_when_toml_cli_path_missing`, which exercises the origin branch of `antigravity_cli`'s not-found error. Tests only.
- v0.4.8 (2026-12-04): PR #361 review round 4. AC4 pins that `repoach doctor` runs `agy --version` once: `doctor` reaches the probe only through `_antigravity_credential` and never calls `require_provider_ready`, so there is no second probe to share. Tests only.
- v0.4.7 (2026-12-04): PR #361 review round 4. The probe's post-kill drain is bounded (`KILL_DRAIN_TIMEOUT_S`, 5 s): a helper that called `setsid()` is outside the killed group and could hold the output pipes open and block `doctor` / `require_provider_ready` forever; after the bound the pipes are closed and the original `TimeoutExpired` is raised. AC2 adds `test_probe_returns_when_a_setsid_helper_holds_the_pipes`.
- v0.4.6 (2026-12-04): PR #361 review round 3. AC2 adds `test_hung_version_probe_leaves_no_grandchild`: a real fake `agy` forks a sleeping grandchild, the probe times out, and the grandchild must be gone, which the mocked `test_hung_version_probe_kills_its_whole_process_group` cannot show. Tests only.
- v0.4.5 (2026-12-04): PR #361 review round 3. The preflight probe's execution moves out of `select.py` into the agy package (`SP-PROVIDER-ANTIGRAVITY-CLI` v0.4.2, `probe.py`): `run_agy_version_probe(cli, timeout_s=...)` owns the credential-free environment, the private directory and the own-session group kill, and `antigravity_version(cli)` only calls it, applies `agy_version_problem` and maps failures to `ProviderConfigError`. The transport's own `_probe_version` stays async and untouched, so two implementations remain by design (async turn path, sync preflight path); they share the scrubber, the private-directory rule and the floor parser.
- v0.4.4 (2026-12-04): PR #361 review round 2. AC6 also names `test_antigravity_version_names_an_unrunnable_binary` and `test_antigravity_version_names_a_timed_out_probe`, which pin the `OSError` / `TimeoutExpired` branch of `antigravity_version` as a `ProviderConfigError` naming the cause. Tests only.
- v0.4.3 (2026-12-04): `owns.code` no longer lists `src/repoach/project/config.py`: `SP-ARCH-EDGE-GATE` code imports it, so co-owning it made `test_self_application_on_real_gate_passes` report an undeclared edge. The 0.4.2 sentence below on that file is superseded.
- v0.4.2 (2026-12-04): PR #361 review round 1. `owns.code` names the source files this spec changes. `src/repoach/providers/select.py`, `errors.py`, `prices.py` and `tests/provider_fakes.py` are shared with `SP-UNIVERSAL-PROVIDERS` (it owns `src/repoach/providers/`); `project/config.py` stays owned by `SP-UNIVERSAL-PROJECT-CONFIG` alone (naming it here would add an undeclared edge from every spec whose code imports it), the antigravity `__init__.py` / `client.py` with `SP-PROVIDER-ANTIGRAVITY-CLI`, and `doctor_cmds.py` with every spec that adds a doctor line. This spec adds only its own route lines to them.
- v0.4.1 (2026-12-04): PR #361 review round 1. The preflight `--version` probe of `antigravity_version(cli)` starts `agy` in its own session and sends SIGKILL to the whole process group on timeout (the transport's `cli_common.send_signal`), so a forked helper cannot outlive it; and it no longer passes `AGY_KEPT_ENV` (`GEMINI_API_KEY`, `GOOGLE_APPLICATION_CREDENTIALS`, `AGY_ADC_AUTH`), which `--version` does not need (G3, AC2). Turns are unchanged and keep them.
- v0.4 (2026-12-04): follows the merged `SP-PROVIDER-ANTIGRAVITY-CLI` (#358, v0.4.1). `antigravity_cli_env` and the `own_process_group` / `child_env` constructor options are gone: the route uses the transport's public `scrub_antigravity_env()` and builds `AntigravityProvider` without them (G3, G4). The preflight floor check is the transport's public `agy_version_problem(output)` (new in v0.4.1); the preflight probe runs in a private temporary directory (G3, G13 of the transport). AC2 now names `test_antigravity_version_probe_gets_scrubbed_env_and_private_cwd`. No AC tick changed.
- v0.3 and earlier: see git history.

## Intent

A user with Google Antigravity CLI (`agy`) installed can run `repoach review pr N --provider antigravity` (or set `REPOACH_PROVIDER=antigravity` / `[provider] kind = "antigravity"` in `repoach.toml`) with no gateway process. This spec wires `antigravity` into `src/repoach/providers/select.py` (route, readiness, build), `src/repoach/providers/errors.py`, `src/repoach/providers/prices.py` and `src/repoach/cli/doctor_cmds.py` (preflight, owned here), and adds the synchronous preflight probe `src/repoach/llm_proxy/providers/antigravity/probe.py`. The `providers/` files and `tests/provider_fakes.py` stay owned by `SP-UNIVERSAL-PROVIDERS`; the antigravity package files (`__init__.py`, `client.py`, `probe.py`) stay owned by `SP-PROVIDER-ANTIGRAVITY-CLI`. `src/repoach/providers/direct.py` is read, not changed: `DirectProvider` already runs any CLI transport. `src/repoach/project/config.py` (`KINDS` and the `ProviderSection` docstring) gets the new kind but stays owned by `SP-UNIVERSAL-PROJECT-CONFIG`. The route reuses `AntigravityProvider` (`SP-PROVIDER-ANTIGRAVITY-CLI`) in-process on the shared direct event loop, with built-in tier defaults and environment scrubbing so unrelated API keys never leak into the child process.

## Context

Measured 2026-11-09 on `develop` `8fabb19`:

| # | Fact | Where |
|---|---|---|
| F1 | `src/repoach/providers/select.py:71-78` defines `RouteKind = Literal["gateway", "claude_code", "anthropic", "openai_compatible", "gemini"]`, `DIRECT_KINDS`, `KINDS`, and `DEFAULT_MODELS` (only `claude_code` and `anthropic` have built-in tier defaults today) | `src/repoach/providers/select.py` |
| F2 | `claude_cli_env` (`select.py:273-288`) strips `*_API_KEY`, `*_AUTH_TOKEN`, `*_TOKEN` except `CLAUDE_CODE_OAUTH_TOKEN`. For `agy`, documented auth modes (`https://antigravity.google/docs/install.md`) are keyring sign-in, ADC (`AGY_ADC_AUTH=true`), or `GEMINI_API_KEY` when `modelProvider == "gemini"` in `~/.gemini/antigravity-cli/settings.json` | `src/repoach/providers/select.py`, `install.md` |
| F3 | `agy` has no `auth status` subcommand; `agy --version` verifies the binary runs, and `agy models` verifies that authentication / model catalog access works (or fails fast with `authentication required` in headless mode when unauthenticated) | Measured 2026-11-09 (`agy --version` -> `1.5.3`) and 2026-11-18 (`1.5.10`); `agy` updates itself, so the version is read on every preflight |
| F4 | `DOCTOR_BINARIES` in `src/repoach/cli/doctor_cmds.py:82` is `("git", "gh", "glab", "claude")` | `src/repoach/cli/doctor_cmds.py` |
| F5 | `DirectProvider._cli_error` (`src/repoach/providers/direct.py:75-81,304-311`) matches `CLI_AUTH_MARKERS` (`"/login"`, `"invalid api key"`, `"not logged in"`, `"oauth token"`, `"authentication"`) to raise `ProviderAuthError` (`retryable = False`) | `src/repoach/providers/direct.py` |

## Goals

- G1: Add `"antigravity"` to `RouteKind`, `DIRECT_KINDS`, `KINDS`, and `PROVIDER_FLAG_HELP` in `src/repoach/providers/select.py`, with built-in tier defaults:
  - `CapabilityTier.OPUS`: `"gemini-4-argon-high"`
  - `CapabilityTier.SONNET`: `"gemini-4-argon-medium"`
  - `CapabilityTier.HAIKU`: `"gemini-3.8-flash-medium"`
  overridable via `[provider].opus/sonnet/haiku` or `REPOACH_MODEL_{OPUS,SONNET,HAIKU}`.
- G2: Resolve the `agy` executable per kind via `antigravity_cli(route)`: `REPOACH_ANTIGRAVITY_CLI_PATH`, then the `cli_path` written in `repoach.toml` when the file's own `[provider].kind` is `antigravity` or unset (read from the file itself: `project/resolve.py` `ENV_NAMES` fills the resolved `cli_path` from `REPOACH_CLAUDE_CODE_CLI_PATH`, which belongs to `claude_code`), then `"agy"` on `PATH`. A configured `agy` path is never dropped because the claude variable is set, and a `cli_path` the file declares for another kind is never run as `agy`. The file's `cli_path` must be an absolute path: the file is repository content, and a relative value would resolve against the process cwd (often the checkout), so it raises `ProviderConfigError` naming `[provider].cli_path` and never reaches `shutil.which`. An absolute file value is also refused, with the same `[provider].cli_path` naming, when the executable it resolves to (symlinks followed) lies inside the resolved `route.root`: a runner checkout path is predictable, so a committed absolute path into the checkout is still repository content. `REPOACH_ANTIGRAVITY_CLI_PATH` keeps accepting any value `shutil.which` resolves. Missing -> `ProviderConfigError` naming the path and where it came from.
- G3: The route adds no scrubber of its own: it uses the transport's public `scrub_antigravity_env()` (`SP-PROVIDER-ANTIGRAVITY-CLI` G10), which reads `os.environ`; it strips keys, tokens, `*SECRET*`, `*PASSWORD*`, `*PASSWD*`, `SSH_AUTH_SOCK` and the like while keeping `GEMINI_API_KEY` (needed when `agy` is configured with `modelProvider: "gemini"`). Every `agy` the direct route runs gets it: the transport's turns and its own `--version` probe by construction, and the preflight `--version` probe of `antigravity_version(cli)`, which also runs in a fresh private temporary directory, never the caller's cwd (`SP-PROVIDER-ANTIGRAVITY-CLI` G13), without `AGY_KEPT_ENV` (`--version` authenticates nothing), and as a session leader whose process group is killed on timeout.
- G4: Build `DirectProvider(name="antigravity", ...)` in `build_direct_provider` wrapping `AntigravityProvider(config, cli_path=..., default_model=..., subprocess_timeout=...)` (the transport always spawns each child in its own session with the scrubbed environment; it takes no process-group or environment option) with `auth_hint="run 'agy' interactively to sign in (or set modelProvider='gemini' and GEMINI_API_KEY)"`, only after `antigravity_version(cli)` accepted the binary: below `1.5.8`, a failing `--version`, or output that is not exactly `X.Y.Z` raises `ProviderConfigError` (the transport's public `agy_version_problem(output)`, one floor and one parser for both routes; the non-zero exit check stays in the route).
- G4b: The direct route runs every turn in the transport's own fresh per-turn workdir, never the PR checkout or the cwd, so `.agents/` planted in the checkout (agy loads `.agents/agents/*.md` from its cwd up to the repository root) is never read.
- G5: Add `"agy"` to `DOCTOR_BINARIES` in `src/repoach/cli/doctor_cmds.py` and report `provider_option=antigravity (agy CLI at <path>|not on PATH; login or GEMINI_API_KEY)` and `provider_route=direct (antigravity)`.

## Non-Goals

- NG1: Never auto-select `antigravity` when no provider is configured; `NoProviderConfiguredError` remains mandatory when neither `--provider`, `REPOACH_PROVIDER`, `[provider].kind`, nor `REPOACH_LLM_PROXY_BASE_URL` is set (`SP-UNIVERSAL-PROVIDERS` G6).
- NG2: No network call inside `repoach doctor` (`doctor` checks binary presence on `PATH` and `agy --version`, never calling `agy models` or a model).

## Assumptions

- A1: `SP-PROVIDER-ANTIGRAVITY-CLI` provides `AntigravityProvider` in `src/repoach/llm_proxy/providers/antigravity`.
- A2: When `agy` is unauthenticated in a non-interactive environment, it exits non-zero with `"authentication required"` in `error` / `stderr`, which matches `"authentication"` in `CLI_AUTH_MARKERS` and maps to `ProviderAuthError` (`retryable = False`).

## Interface

Inputs:
- `--provider antigravity`, `REPOACH_PROVIDER=antigravity`, or `[provider] kind = "antigravity"` in `repoach.toml`.
- Optional `[provider].cli_path` / `REPOACH_ANTIGRAVITY_CLI_PATH`.
- Optional `[provider].{opus,sonnet,haiku}` / `REPOACH_MODEL_{OPUS,SONNET,HAIKU}`.

Outputs:
- `build_direct_provider(route, timeout_s=...)` -> `DirectProvider` with `name="antigravity"`.
- `repoach doctor` output lines:
  - `binary_agy=found: <path>` (or `missing: agy`)
  - `provider=antigravity (<source>)`
  - `provider_route=direct (antigravity)`
  - `provider_credential=agy CLI (<version>; <path>)`
  - `provider_option=antigravity (agy CLI at <path>; login or GEMINI_API_KEY)`

Errors:
- `ProviderConfigError`: when `agy` is not on `PATH`, or `agy --version` fails, prints no `X.Y.Z`, or prints a version below `1.5.8` (rc 2 before any forge call).
- `ProviderAuthError`: when `agy` fails mid-run with an authentication error (`retryable = False`).

## Behavior

### Nominal
- `REPOACH_PROVIDER=antigravity repoach review pr N --dry-run` checks `require_provider_ready()`, resolves `agy` on `PATH` and its tier models (`gemini-4-argon-high`, `gemini-4-argon-medium`, `gemini-3.8-flash-medium`), runs the review team in-process via `DirectProvider` -> `AntigravityProvider`, and records token counts in `usage_ledger` with `provider="antigravity"` and `cost_usd=None` (subscription / CLI).

### Edge cases
- User overrides `REPOACH_MODEL_SONNET=claude-sonnet-5-5-medium` with `REPOACH_PROVIDER=antigravity` -> `tier_models(route)[CapabilityTier.SONNET]` returns `"claude-sonnet-5-5-medium"`, which `AntigravityProvider` passes to `agy --model claude-sonnet-5-5-medium`.
- Environment contains `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, and `GEMINI_API_KEY` -> `scrub_antigravity_env()` strips `OPENAI_API_KEY` and `ANTHROPIC_API_KEY` and keeps `GEMINI_API_KEY`.

### Failure scenarios
- `agy` binary missing -> `require_provider_ready()` and `repoach doctor` fail with `ProviderConfigError: provider antigravity: agy CLI not found ('agy'); install Antigravity CLI and sign in, or set REPOACH_ANTIGRAVITY_CLI_PATH / [provider].cli_path`.

## Architecture Impact
- Adds dependency: `SP-DIRECT-ANTIGRAVITY-ROUTE` -> `SP-PROVIDER-ANTIGRAVITY-CLI` (instantiates `AntigravityProvider` in `select.py`).
- Adds dependency: `SP-DIRECT-ANTIGRAVITY-ROUTE` -> `SP-UNIVERSAL-PROVIDERS` (extends `select.py`, `errors.py`, `prices.py` and `doctor_cmds.py`; `direct.py` is unchanged).
- Adds dependency: `SP-DIRECT-ANTIGRAVITY-ROUTE` -> `SP-UNIVERSAL-PROJECT-CONFIG` (reads `[provider]` config section and `REPOACH_ANTIGRAVITY_CLI_PATH`).
- Adds dependency: `SP-DIRECT-ANTIGRAVITY-ROUTE` -> `SP-USAGE-LEDGER` (records `antigravity` calls in `usage_ledger`).
- Adds dependency: `SP-DIRECT-ANTIGRAVITY-ROUTE` -> `SP-DB-PATH-XDG` (test fixture resets `core.config` settings).
- New / changed coupling, cycles, or shared state: none.

## Diagram
```mermaid
flowchart TD
    A["resolve_route() -> kind='antigravity'"] --> B["require_provider_ready()"]
    B --> C["build_direct_provider()"]
    C --> D["DirectProvider(name='antigravity')"]
    D --> E["AntigravityProvider (in-process loop)"]
```

## Acceptance Criteria

- [x] AC1: `pytest -q tests/unit/test_provider_direct_antigravity.py::test_resolve_route_and_default_tier_models_for_antigravity` — `REPOACH_PROVIDER=antigravity` resolves `route.kind == "antigravity"` and `tier_models(route)` returns `gemini-4-argon-high`, `gemini-4-argon-medium`, `gemini-3.8-flash-medium` unless overridden.
- [x] AC2: `pytest -q tests/unit/test_provider_direct_antigravity.py::test_antigravity_version_probe_gets_scrubbed_env_and_private_cwd` — the preflight `--version` probe drops the foreign `*_API_KEY`, `*_AUTH_TOKEN` and secret variables, holds no `AGY_KEPT_ENV` credential (not `GEMINI_API_KEY`), and runs in a directory outside the repository that is gone afterwards. `tests/unit/test_provider_direct_antigravity.py::test_hung_version_probe_kills_its_whole_process_group` — a hung probe is started with `start_new_session=True` and its whole group gets SIGKILL. `tests/unit/test_provider_direct_antigravity.py::test_hung_version_probe_leaves_no_grandchild` — a real fake `agy` that forks a sleeping grandchild leaves no process alive after the probe times out (POSIX only). `tests/unit/test_provider_direct_antigravity.py::test_probe_returns_when_a_setsid_helper_holds_the_pipes` — a helper that called `setsid()` and holds stdout open cannot block the probe past its bounded drain (POSIX only).
- [x] AC3: `pytest -q tests/unit/test_provider_direct_antigravity.py::test_direct_antigravity_provider_end_to_end_with_fake_agy` — `DirectProvider.call` against a fake `agy` script returns an `AgentResponse` with `model_used == "antigravity/gemini-4-argon-medium"` and accurate token usage, runs it as the text-only agent in a workdir outside the clone (a hostile `.agents/agents/repoach-text-only.md` planted in the clone is not the one read), with no foreign key, secret, password or `SSH_AUTH_SOCK` in its env, and maps `"authentication required"` to `ProviderAuthError`.
- [x] AC4: `pytest -q tests/unit/test_provider_direct_antigravity.py::test_doctor_reports_antigravity_route_and_binary` — `repoach doctor` with `REPOACH_PROVIDER=antigravity` prints `provider_route=direct (antigravity)`, `binary_agy=`, and `provider_option=antigravity (...)`; its `agy --version` probe gets the scrubbed env and runs exactly once per doctor run; `agy` 1.5.7 makes doctor exit 2 naming the floor.
- [x] AC5: `pytest -q tests/unit/test_provider_direct_antigravity.py::test_antigravity_cli_never_runs_the_claude_path` — `[provider].cli_path` under `kind = "antigravity"` (or no kind) is the `agy` binary whether or not `REPOACH_CLAUDE_CODE_CLI_PATH` is set; `REPOACH_ANTIGRAVITY_CLI_PATH` outranks it; a `cli_path` under `kind = "claude_code"` is never run as `agy` (`agy` comes from `PATH`). `tests/unit/test_provider_direct_antigravity.py::test_antigravity_cli_names_origin_when_toml_cli_path_missing` — a `cli_path` in `repoach.toml` that points to a missing file raises `ProviderConfigError` naming the path and `[provider].cli_path` as its origin. `tests/unit/test_provider_direct_antigravity.py::test_antigravity_cli_refuses_a_relative_toml_cli_path` — a relative `cli_path` in `repoach.toml` pointing at an executable inside the checkout (cwd set to the checkout) raises `ProviderConfigError` naming `[provider].cli_path`, while the same relative value in `REPOACH_ANTIGRAVITY_CLI_PATH` still resolves to that file. `tests/unit/test_provider_direct_antigravity.py::test_antigravity_cli_refuses_a_toml_cli_path_inside_the_repository` — an absolute `cli_path` in `repoach.toml` to an executable inside `route.root`, and an absolute path to a symlink outside `route.root` that points inside it, both raise `ProviderConfigError` naming `[provider].cli_path` and saying it must not point inside the repository. `tests/unit/test_provider_direct_antigravity.py::test_antigravity_cli_accepts_an_absolute_toml_cli_path_outside_the_repository` — an absolute `cli_path` outside `route.root` resolves to that executable.
- [x] AC6: `pytest -q tests/unit/test_provider_direct_antigravity.py::test_antigravity_version_refuses_below_floor_or_unreadable` and `pytest -q tests/unit/test_provider_direct_antigravity.py::test_build_direct_provider_refuses_an_agy_below_the_floor` and `pytest -q tests/unit/test_provider_direct_antigravity.py::test_antigravity_version_names_an_unrunnable_binary` and `pytest -q tests/unit/test_provider_direct_antigravity.py::test_antigravity_version_names_a_timed_out_probe` — a non-executable `agy` and a timed-out probe raise `ProviderConfigError` naming the cause; `1.5.7`, a non-zero exit, empty output and `2.0.14 (Claude Code)` raise `ProviderConfigError`; `build_direct_provider` and `require_provider_ready` refuse `1.5.7` before any turn, and build for `1.5.8`.

## Open Questions

None.
