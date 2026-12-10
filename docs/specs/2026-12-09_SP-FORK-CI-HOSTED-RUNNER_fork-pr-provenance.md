---
id: SP-FORK-CI-HOSTED-RUNNER
title: Route untrusted pull-request CI to GitHub-hosted runners
version: 0.1
status: approved
author: agent
created: 2026-12-09
updated: 2026-12-10

owns:
  code: [tests/unit/test_ci_portability.py]
  resources: []

depends_on: []
provides_to: []

constraints: {}
---

# SP-FORK-CI-HOSTED-RUNNER — route untrusted pull-request CI to GitHub-hosted runners

## Status

S1: provenance routing for `ci.yml` and `shellcheck.yml`.

## Goal

Prevent a maintainer-triggered event on a fork pull request from routing
pull-request workflow jobs to the repository's configurable self-hosted
runner. A pull-request job is trusted for the self-hosted runner only when
its head repository is the current repository and its actor is either in the
repository allowlist or is the configured release actor for the same-repo
`develop` to `main` pull request.

## Scope

- Apply the trust predicate directly to `runs-on` for `gate`, `test`,
  `wheel-build`, and `wheel-smoke` in `.github/workflows/ci.yml`.
- Apply the same predicate directly to `runs-on` in
  `.github/workflows/shellcheck.yml`.
- Route every other case, including a fork head with an allowlisted actor or
  a missing fork repository object, to `ubuntu-latest`.
- Declare workflow-level `contents: read` permissions in both workflows.
- Preserve the existing job names, dependency graph, required-check names,
  third-party action pins, and the push-only deny-list step.
- Add static simulation coverage for fork heads, same-repository heads, and
  the configured release identity.

This slice does not add jobs, change required check names, approve workflow
runs, alter auto-fix or auto-merge, change the merge gate, or modify runner
host isolation. It does not execute code from a fork.

## Trust predicate

For `pull_request` events, the head repository must equal
`github.repository`, and the actor must be in `REPOACH_ALLOWED_ACTORS` or be
the configured merge actor on the same-repository `develop` to `main` release
pull request. Non-`pull_request` events retain the configured runner.

The predicate is repeated in each affected job's `runs-on` expression. It is
not derived from a `gate` output or any value written by PR-authored code.

## Acceptance criteria

- A fork pull request routes `ci.yml`'s four jobs and `shellcheck.yml`'s job
  to `ubuntu-latest`, regardless of whether the actor is external or
  allowlisted.
- A same-repository pull request by an allowlisted actor routes to
  `vars.REPOACH_RUNNER || 'self-hosted'`.
- A same-repository `develop` to `main` pull request by
  `vars.REPOACH_MERGE_ACTOR` routes to the configured runner.
- Pushes and workflow dispatches retain the configured runner.
- No affected `runs-on` expression references `needs.*`.
- `gate`, `test`, `wheel-build` and `wheel-smoke` carry one identical
  `runs-on` expression and no job-level `if`, so no job routes differently
  and none is skipped again
  (`tests/unit/test_wheel_smoke_ci.py::test_ci_wheel_jobs_share_the_trust_routing_of_gate_and_test`).
- Workflow permissions are exactly `contents: read`.
- The derived required-check names remain unchanged, and skipped jobs remain
  subject to the existing merge gate.
- Static checks cover the fork, same-repository, and release cases without
  running any fork-authored code.

## Dependencies and risks

This slice has no code dependency. S5 must still prevent approval of fork
workflow changes, and later slices must close the separate auto-fix,
auto-merge, local execution, and pull-request-head verification surfaces.
GitHub-hosted compatibility must be validated by a real hosted run after the
full fork path is delivered.
