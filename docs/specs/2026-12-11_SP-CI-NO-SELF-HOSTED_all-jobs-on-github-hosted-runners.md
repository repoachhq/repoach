---
id: SP-CI-NO-SELF-HOSTED
title: All jobs on GitHub-hosted runners
version: 0.1
status: approved
author: agent
created: 2026-12-11
updated: 2026-12-11

owns:
  code: .github/workflows
  resources: N/A

depends_on: [SP-FORK-CI-HOSTED-RUNNER]
provides_to: []

constraints: {}
---

# SP-CI-NO-SELF-HOSTED — all jobs on GitHub-hosted runners (fork-CI, item I2)

Date: 2026-12-11
Status: approved (owner decision 2026-12-09 21:58, fork-CI plan: "retrait runners
self-hosted jofaye (I2)")
Supersedes: the self-hosted fallback of SP-CI-SELF-HOSTED and the trusted-actor
self-hosted branch of SP-FORK-CI-HOSTED-RUNNER.

## Problem

Every workflow still falls back to the `self-hosted` runner label
(`vars.REPOACH_RUNNER || 'self-hosted'`, and
`vars.REPOACH_REVIEW_RUNNER || vars.REPOACH_RUNNER || 'self-hosted'` for the
review jobs). SP-FORK-CI-HOSTED-RUNNER (S7, #444) already routes untrusted pull
requests to `ubuntu-latest` through a big actor-gated expression, but trusted
actors still land on the operator's self-hosted runner. That runner is a
liability, not a saving: it has no Docker (publish run 44044713038 failed with
`docker: command not found`), it is a single machine whose compromise or lockout
blocks all CI, and it costs operator time to maintain.

## Decision

Remove the self-hosted runner entirely. Every job in every workflow runs on
`ubuntu-latest`. The `REPOACH_RUNNER` / `REPOACH_REVIEW_RUNNER` variables and the
actor-gated `runs-on` expressions are deleted; `runs-on: ubuntu-latest` is a
plain literal everywhere.

Fork safety does not regress: fork pull requests already ran untrusted code only
on GitHub-hosted runners under S7; after I2 *all* pull requests run on
GitHub-hosted runners, so the actor gate on `runs-on` becomes dead code and is
removed with it. Secrets remain protected by the existing `pull_request_target`
guards and the fork approval flow (`repoach ci approve-fork`, S5), not by the
runner label.

## Acceptance criteria

- `grep -rn "self-hosted" .github/workflows/` returns no `runs-on` fallback
  (comments may mention the history).
- Every `runs-on` in every workflow is exactly `ubuntu-latest`.
- `tests/unit/test_ci_portability.py` locks the new invariant: all jobs on
  `ubuntu-latest`, no `REPOACH_RUNNER` expression remains, and the simulator
  asserts a fork PR (actor outside the allowlist) runs all CI jobs successfully
  on the hosted runner.
- `docs/security_posture.md` no longer documents a self-hosted runner as the
  default; the runner table drops the `self-hosted` fallback.
- Full local CI (`scripts/ci_local.sh`) passes.
