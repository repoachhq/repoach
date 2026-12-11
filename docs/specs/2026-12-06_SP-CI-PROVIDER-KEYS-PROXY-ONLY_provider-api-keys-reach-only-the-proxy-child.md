---
id: SP-CI-PROVIDER-KEYS-PROXY-ONLY
title: Provider API keys reach only the proxy child process in CI review jobs
version: "0.8"
status: approved
author: agent
created: 2026-12-06
updated: 2026-12-07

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
  in its `env:`, and neither does the job-level or workflow-level `env:`
  they inherit; the seven secrets are referenced only inside the sidecar
  step's `run:` block.
- G2: The sidecar step writes the seven keys to a `umask 077` file under
  `$RUNNER_TEMP` (the umask is scoped to that write), passes its path to `job_proxy.sh start` via
  `JOB_PROXY_PROVIDER_ENV`, and removes the file whatever the start result:
  an `EXIT` trap set right before the write covers every exit path, and
  `chains.env` is sourced before the file exists. The write never reuses an
  entry already at that path: it is removed first, and `noclobber` fails
  the write if one reappears.
- G3: `job_proxy.sh start` with `JOB_PROXY_PROVIDER_ENV` set loads the
  file's KEY=VALUE entries into the spawned proxy's environment only —
  parsed line by line, never sourced, so the file is data, not code —
  and fails closed when the variable is set but the path is not a regular
  readable file, or the file holds a malformed line, without ever printing
  a line's content. Unset, behavior is unchanged (inherit).
- G4: The embedded heredoc stays byte-identical to `scripts/job_proxy.sh`.

## Non-Goals
- No change to `ci.yml`'s smoke step (dummy token, no provider keys).
- No change to which secrets exist or to the `bots` Environment binding.
- No key rotation or proxy-side key handling change.
- The `claude_code/*` chain tails stay as restored by #330.
- No isolation of the running proxy's environment from other processes of
  the runner uid (see Residual Risk); tracked in issue #405.

## Residual Risk
- The proxy child keeps the seven keys in its environment for as long as it
  runs, until the job's last `Stop LLM proxy sidecar` step. Later steps run
  as the same uid, so they can read `/proc/<pid>/environ`, with the pid
  taken from `llm_proxy.pid`, and recover the keys. This spec removes the
  keys from the environment those steps inherit; it does not stop a
  deliberate same-uid read. Follow-up: issue #405.
- `noclobber` refuses an existing regular file and any symlink to one, or a
  dangling one. A FIFO or device node planted by a concurrent process
  between the `rm` and the write would still be opened.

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
- `start` exits 1 without spawning when the variable is set but the path is
  not a regular readable file.
- `start` exits 1 without running the proxy when a line that is neither
  blank nor a comment has no `=`, or its KEY (the text before the first
  `=`) does not match `^[A-Za-z_][A-Za-z0-9_]*$`. The error names the line
  number only.

`.github/workflows/auto-review.yml`, jobs `review` and `auto_fix`, step
`Start LLM proxy sidecar`:
- `env:` keeps only non-provider settings (`REPOACH_ANTHROPIC_AUTH_TOKEN`,
  `REPOACH_BREAKER_PROBE_SEED_DB`, `HTTP_READ_TIMEOUT`).
- `run:` sources `chains.env`, sets `trap 'rm -f "$keys"' EXIT`, then
  writes `$RUNNER_TEMP/job_proxy_provider.env` in a `( umask 077; … )` subshell,
  so `start` and the proxy child keep the step's umask; the subshell runs
  `rm -f "$keys"` and `set -o noclobber`, then writes the
  seven `printf '%s=%s\n' '<KEY>' '${{ secrets.<SECRET> }}'` lines, then runs
  `JOB_PROXY_PROVIDER_ENV="$keys" bash "$RUNNER_TEMP/job_proxy.sh" start`,
  captures the exit code, `rm -f "$keys"`, and fails the step on non-zero.

## Behavior
### Nominal
- Sidecar step: keys file written 0600, proxy started with the keys injected
  into its env only, file removed; the `review` job writes `proxy_ready=true`
  on success.
- Proxy child: sees the seven `REPOACH_*_API_KEY` values plus the inherited
  non-secret env. The keys file is read as data: blank lines and `#`
  comments are skipped, every other well-formed line is exported as-is.
### Edge cases
- A secret that is unset/empty lands as `KEY=` in the file: the proxy sees a
  blank key, i.e. the missing-key path (AuthenticationError at provider
  build, chain failover) — same as today's empty step env.
- `JOB_PROXY_PROVIDER_ENV` set but the path is not a regular readable file
  (missing, a directory, no read permission): `start` exits 1 before
  spawning anything.
- The path stops being a regular readable file after that check: the spawn
  subshell exits before `exec`, so no proxy runs.
- A malformed line: the spawn subshell exits before `exec`, so no proxy
  runs; the log, and the tail of it that `start` prints, name the line
  number and never its content.
### Failure scenarios
- `start` fails (foreign proxy, timeout): the step still removes the keys
  file and fails; the keys file does not remain in `$RUNNER_TEMP`.
- Any other exit of the step shell after the write: the `EXIT` trap removes
  the keys file. Sourcing `chains.env` fails: the file was never written.
- A file or symlink already at the keys path: it is removed and a fresh
  0600 file is written. One that reappears before the write fails the step
  before `start`.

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
- [ ] AC5: `tests/unit/test_job_proxy_provider_env.py::test_start_with_unreadable_provider_env_fails_closed` — set but missing path → exit 1, nothing spawned. A path that is not a regular readable file (a directory included) fails closed (`::test_start_with_directory_provider_env_fails_closed`), as does a regular file without read permission, with no pid file (`::test_start_with_unreadable_regular_provider_env_fails_closed`, skipped for root) and a file swapped for a directory after `start`'s check (`::test_start_fails_closed_when_keys_file_is_swapped_after_check`).
- [ ] AC6: `tests/unit/test_routing_refs.py::test_chains_env_entries_resolve_to_registered_providers` — every entry of the three committed `MODEL_*` chains resolves against `PROVIDER_DESCRIPTORS`.
- [ ] AC7: `tests/unit/test_chain_status.py::test_cli_degradation_matrix_anthropic_head_unreachable_proxy` — anthropic heads + blanked `REPOACH_ANTHROPIC_API_KEY` + unreachable proxy still exit 0 with explicit degradation lines.
- [ ] AC8: `tests/unit/test_job_proxy_workflow_wiring.py::test_sidecar_steps_remove_the_keys_file_on_every_exit` — in both jobs `chains.env` is sourced before the keys file is written, and the only `trap` of the block removes the file on `EXIT` and is set before the write.
- [ ] AC9: `tests/unit/test_job_proxy_provider_env.py::test_start_provider_env_skips_blank_and_comment_lines` — comment and blank lines are skipped; a value holding `=` and spaces reaches the child unchanged.
- [ ] AC10: `tests/unit/test_job_proxy_workflow_wiring.py::test_sidecar_step_fails_and_removes_keys_when_start_fails` — in both jobs, the run block against a helper exiting 3 exits 3, leaves no keys file and writes no `proxy_ready=true`.
- [ ] AC11: `tests/unit/test_job_proxy_workflow_wiring.py::test_sidecar_step_succeeds_and_removes_keys_when_start_succeeds` — in both jobs, a helper exiting 0 gives exit 0 and no keys file; the file was 0600 and `start` kept the step's umask; `review` writes `proxy_ready=true`, `auto_fix` has no such output.
- [ ] AC12: `tests/unit/test_job_proxy_workflow_wiring.py::test_sidecar_step_removes_keys_when_the_shell_is_terminated` — in both jobs, a step shell terminated during `start` leaves no keys file.
- [ ] AC13: `tests/unit/test_job_proxy_provider_env.py::test_start_without_provider_env_inherits_caller_keys` — without the variable, a key set in the caller's environment reaches the child.
- [ ] AC14: `tests/unit/test_job_proxy_workflow_wiring.py::test_sidecar_step_replaces_a_planted_keys_path` and `::test_sidecar_step_fails_closed_when_the_keys_path_reappears` — in both jobs, a planted 0644 file or symlink receives no key and the file handed to `start` is a fresh 0600 one; a symlink planted again before the write fails the step without calling `start`.
- [ ] AC15: `tests/unit/test_job_proxy_workflow_wiring.py::test_sidecar_run_blocks_are_identical_apart_from_proxy_ready` — the sidecar `run:` blocks of `review` and `auto_fix` differ only by the `proxy_ready` line.
- [ ] AC16: `tests/unit/test_job_proxy_provider_env.py::test_start_provider_env_exports_an_empty_value_as_a_blank_key` — a `KEY=` line reaches the child set to "" and `start` exits 0.
- [ ] AC17: `tests/unit/test_job_proxy_provider_env.py::test_start_provider_env_with_malformed_line_fails_closed` — a line with an invalid or empty KEY, or without `=`, gives exit 1, no proxy env dump, the line number in the log and in stderr, and the line's value in none of stdout, stderr and the log. A whitespace-only line (spaces, tabs or a carriage return) is malformed and fails closed (`::test_start_provider_env_rejects_whitespace_only_line`).
- [ ] AC18: `tests/unit/test_job_proxy_workflow_wiring.py::test_no_provider_key_in_any_inherited_env_scope` — for both jobs, the workflow-level, job-level and every step `env:`, the materialization step included, name no provider key and read no provider secret.

## Open Questions
- None.

## Changelog

- v0.8 (2026-12-07): amendment, no behavior change: G3, Interface and Edge
  cases say "not a regular readable file", and AC5 names the tests for a
  file without read permission and for a swap after `start`'s check
  (PR #389 review).
- v0.7 (2026-12-07): amendment: `start` requires a regular readable keys
  file, and the loader exits when it cannot open one, so a directory fails
  closed by an explicit check (AC5, PR #389 review).
- v0.6 (2026-12-07): amendment, no behavior change: AC17 states and pins
  that a whitespace-only line of the keys file is malformed. The
  materialization step writes that file with LF endings only (PR #389
  review).
- v0.5 (2026-12-07): a malformed line of the keys file fails `start`
  without printing it: bash's `export` error echoed the whole line, value
  included, into the proxy log (AC17, PR #389 review). AC18 extends G1 to
  every inherited `env:` scope, and AC1 no longer skips the
  materialization step.
- v0.4 (2026-12-07): the keys write removes any entry already at the keys
  path and runs under `noclobber` (AC14, PR #389 review). AC15 pins the two
  sidecar blocks to each other; AC16 covers the empty-value edge case.
- v0.3 (2026-12-07): AC10-AC12 run the sidecar block and check its
  behavior on a failed, successful and terminated start. `umask 077` is
  scoped to the keys write. AC13 covers inheritance without the variable
  (PR #389 review).
- v0.2 (2026-12-07): G2 is enforced on every exit path by an `EXIT` trap,
  and `chains.env` is sourced before the keys file is written (PR #389
  review). The residual `/proc/<pid>/environ` exposure is stated as a risk
  and a Non-Goal. AC8 and AC9 are added.
- v0.1 (2026-12-06): initial version.
