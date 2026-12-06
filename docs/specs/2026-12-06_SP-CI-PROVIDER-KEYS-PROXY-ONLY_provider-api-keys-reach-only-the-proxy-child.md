---
id: SP-CI-PROVIDER-KEYS-PROXY-ONLY
title: Provider API keys reach only the proxy child process in CI review jobs
version: "0.1"
status: draft
author: agent
created: 2026-12-06
updated: 2026-12-06

owns:
  code: [tests/unit/test_job_proxy_provider_env.py]
  resources: []

depends_on: [SP-JOB-PROXY-IS-PRIVATE-TO-ITS-JOB, SP-CI-SECRETS-ISOLATION]
provides_to: []

constraints:
  provider_key_env_vars: 7
---

# Provider API keys reach only the proxy child process in CI review jobs

## Intent
Follow-up of issue #322 (sentinel/minor on PR #321): the seven
`REPOACH_*_API_KEY` provider secrets must exist only in the environment of
the spawned LLM proxy process, never in the review/auto-fix CLI steps that
handle untrusted PR diffs.

## Context
- `.github/workflows/auto-review.yml` jobs `review` and `auto_fix` each run
  a `Start LLM proxy sidecar` step whose `env:` carried all seven provider
  keys, so the step's shell (and any child it starts) held them; the agent
  CLI steps (`Run review-bot team`, `Run Coder auto-fix`, `Re-review the
  pushed head`) run PR-influenced code paths and must not inherit them
  (SP-CI-SECRETS-ISOLATION).
- `scripts/job_proxy.sh start` spawns the proxy as a background child of
  that step, so the child legitimately needs the keys; the fix is a
  dedicated env file consumed only by the spawn.
- The workflow embeds `scripts/job_proxy.sh` as a heredoc byte-identical to
  the script (pinned by `tests/unit/test_job_proxy_workflow_wiring.py`), so
  both copies change together.

## Goals
- G1: No step of the `review` and `auto_fix` jobs carries a `REPOACH_*_API_KEY`
  in its `env:`; the seven secrets are referenced only inside the sidecar
  step's `run:` block.
- G2: The sidecar step writes the seven keys to a `umask 077` file under
  `$RUNNER_TEMP`, passes its path to `job_proxy.sh start` via
  `JOB_PROXY_PROVIDER_ENV`, and removes the file whatever the start result.
- G3: `job_proxy.sh start` with `JOB_PROXY_PROVIDER_ENV` set loads the
  file's KEY=VALUE entries into the spawned proxy's environment only —
  parsed line by line, never sourced, so the file is data, not code —
  and fails closed when the file is set but unreadable. Unset, behavior
  is unchanged (inherit).
- G4: The embedded heredoc stays byte-identical to `scripts/job_proxy.sh`.

## Non-Goals
- No change to `ci.yml`'s smoke step (dummy token, no provider keys).
- No change to which secrets exist or to the `bots` Environment binding.
- No key rotation or proxy-side key handling change.
- The `claude_code/*` chain tails stay as restored by #330.

## Assumptions
- A1: The seven provider secrets are admin-set API tokens without single
  quotes or newlines, so interpolating them into a `printf` line in the
  `run:` block is syntactically safe (GitHub masks them in logs).
- A2: `$RUNNER_TEMP` is writable and private to the job's runner work area.
- A3: The proxy child still needs its normal environment (PATH, HOME,
  PYTHONPATH, chains); only the keys move to the file.

## Interface
`scripts/job_proxy.sh`:
- `JOB_PROXY_PROVIDER_ENV` (env, optional): path to a KEY=VALUE file whose
  entries `start` loads into the spawned proxy child's environment only
  (parsed line by line, never sourced).
- `start` exits 1 without spawning when the variable is set but the file is
  not readable.

`.github/workflows/auto-review.yml`, jobs `review` and `auto_fix`, step
`Start LLM proxy sidecar`:
- `env:` keeps only non-provider settings (`REPOACH_ANTHROPIC_AUTH_TOKEN`,
  `REPOACH_BREAKER_PROBE_SEED_DB`, `HTTP_READ_TIMEOUT`).
- `run:` writes `$RUNNER_TEMP/job_proxy_provider.env` (umask 077) with the
  seven `printf '%s=%s\n' '<KEY>' '${{ secrets.<SECRET> }}'` lines, then runs
  `JOB_PROXY_PROVIDER_ENV="$keys" bash "$RUNNER_TEMP/job_proxy.sh" start`,
  captures the exit code, `rm -f "$keys"`, and fails the step on non-zero.

## Behavior
### Nominal
- Sidecar step: keys file written 0600, proxy started with the keys injected
  into its env only, file removed, `proxy_ready=true` on success.
- Proxy child: sees the seven `REPOACH_*_API_KEY` values plus the inherited
  non-secret env. The keys file is read as data: blank lines and `#`
  comments are skipped, every other line is exported as-is.
### Edge cases
- A secret that is unset/empty lands as `KEY=` in the file: the proxy sees a
  blank key, i.e. the missing-key path (AuthenticationError at provider
  build, chain failover) — same as today's empty step env.
- `JOB_PROXY_PROVIDER_ENV` set but file missing/unreadable: `start` exits 1
  before spawning anything.
### Failure scenarios
- `start` fails (foreign proxy, timeout): the step still removes the keys
  file and fails; no key material remains in `$RUNNER_TEMP`.

## Architecture Impact
- Modifies files owned by SP-JOB-PROXY-IS-PRIVATE-TO-ITS-JOB
  (`scripts/job_proxy.sh`, the wiring tests, the embedded heredoc) through
  `depends_on`; this spec owns only the new helper test file.
- Tightens SP-CI-SECRETS-ISOLATION layer 2 for the proxy sidecar.

## Acceptance Criteria
- [ ] AC1: `tests/unit/test_job_proxy_workflow_wiring.py::test_sidecar_steps_scope_provider_keys_to_the_proxy_child` — no `REPOACH_*_API_KEY` in any step `env:` of `review`/`auto_fix`; the sidecar `run:` writes the 0600 keys file, passes `JOB_PROXY_PROVIDER_ENV`, and removes the file; each of the seven `secrets.*_API_KEY` refs appears only in sidecar run blocks.
- [ ] AC2: `tests/unit/test_job_proxy_workflow_wiring.py::test_embedded_helper_is_byte_identical_to_the_script` — the heredoc in both jobs equals `scripts/job_proxy.sh` after the change.
- [ ] AC3: `tests/unit/test_job_proxy_provider_env.py::test_start_injects_provider_env_into_the_proxy_child` — the spawned proxy's environment contains the sentinel key from the file.
- [ ] AC4: `tests/unit/test_job_proxy_provider_env.py::test_start_without_provider_env_ignores_the_file` — without the variable the child does not get the file's key.
- [ ] AC5: `tests/unit/test_job_proxy_provider_env.py::test_start_with_unreadable_provider_env_fails_closed` — set-but-unreadable file → exit 1, nothing spawned.
- [ ] AC6: `tests/unit/test_routing_refs.py::test_chains_env_entries_resolve_to_registered_providers` — every entry of the three committed `MODEL_*` chains resolves against `PROVIDER_DESCRIPTORS`.
- [ ] AC7: `tests/unit/test_chain_status.py::test_cli_degradation_matrix_anthropic_head_unreachable_proxy` — anthropic heads + blanked `REPOACH_ANTHROPIC_API_KEY` + unreachable proxy still exit 0 with explicit degradation lines.

## Open Questions
- None.