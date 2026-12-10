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
host isolation. Its tests do not execute code from a fork.

## Trust predicate

For `pull_request` events, the head repository must equal
`github.repository`, and the actor must be in `REPOACH_ALLOWED_ACTORS` or be
the configured merge actor on the same-repository `develop` to `main` release
pull request. Non-`pull_request` events retain the configured runner.

The predicate is repeated in each affected job's `runs-on` expression. It is
not derived from a `gate` output or any value written by PR-authored code.

## Constraints

- Owner decision: an untrusted pull request (a fork head, or a
  same-repository head whose actor is outside the allowlist) runs on a
  GitHub-hosted runner; it is not skipped. A same-repository head receives
  repository secrets from GitHub, so no step of `ci.yml` or `shellcheck.yml`
  that can run on a `pull_request` event may reference `${{ secrets.* }}`.
  Only a step whose `if` is, or ends in `&&`, `github.event_name == 'push'`
  with no `||` may, and no workflow-level or job-level key outside the steps
  may. Workflow permissions stay `contents: read` and no job overrides them.
- GitHub resolves `runs-on` without the `needs` context, and the predicate
  may not come from a value a job wrote, so it cannot be computed once and
  shared: the five copies are held identical by a test instead.
- Not covered: a collaborator with write access can edit the workflow on
  their own branch. That trust exists with or without this slice
  (`docs/security_posture.md`, G2).
- Not covered: a `pull_request` run reads its workflow from the pull
  request's merge ref, so a fork can edit `ci.yml` to name the self-hosted
  runner and drop the predicate. The routing is a property of the committed
  workflows; it keeps a fork off the self-hosted runner only while fork
  workflow runs require a maintainer's approval (repository setting
  `fork-pr-contributor-approval`: `all_external_contributors`, read
  2026-12-10) and no run carrying a workflow edit is approved. S5 closes
  it.

## Acceptance criteria

- A fork pull request routes `ci.yml`'s four jobs and `shellcheck.yml`'s job
  to `ubuntu-latest`, regardless of whether the actor is external or
  allowlisted
  (`tests/unit/test_ci_portability.py::test_fork_pr_routes_every_ci_and_shellcheck_job_to_ubuntu_latest`,
  `::test_maintainer_event_on_fork_pr_routes_to_ubuntu_latest`).
- A same-repository pull request by an allowlisted actor routes to
  `vars.REPOACH_RUNNER || 'self-hosted'`
  (`tests/unit/test_ci_portability.py::test_trusted_event_routes_to_the_configured_runner`,
  case `same-repo-allowlisted-pr`).
- A same-repository `develop` to `main` pull request by
  `vars.REPOACH_MERGE_ACTOR` routes to the configured runner, and to
  `ubuntu-latest` when either ref differs (same test, case `release-pr`;
  `tests/unit/test_ci_admits_the_release_head.py::test_the_merge_identity_reaches_the_configured_runner_on_the_release_pair`,
  `::test_the_merge_identity_off_the_release_pair_routes_to_ubuntu_latest`).
- Pushes and workflow dispatches retain the configured runner (same test,
  cases `push` and `workflow-dispatch`).
- No affected `runs-on` expression references `needs.*`
  (`tests/unit/test_ci_portability.py::test_no_job_runs_on_reads_needs_outputs`).
- `gate`, `test`, `wheel-build` and `wheel-smoke` carry one identical
  `runs-on` expression and no job-level `if`, so no job routes differently
  and none is skipped again
  (`tests/unit/test_wheel_smoke_ci.py::test_ci_wheel_jobs_share_the_trust_routing_of_gate_and_test`).
- Workflow permissions are exactly `contents: read` and no job declares its
  own
  (`tests/unit/test_ci_portability.py::test_ci_and_shellcheck_declare_read_only_permissions`).
- A pull request whose head repository object is missing routes to
  `ubuntu-latest`, allowlisted actor included: the event carries no
  `head.repo` key or a null `head.repo`
  (`tests/unit/test_ci_portability.py::test_pr_with_missing_head_repo_routes_to_ubuntu_latest`),
  or a `head.repo` whose `full_name` is null
  (`::test_pr_with_null_head_repo_routes_to_ubuntu_latest`).
- The `runs-on` of the four `ci.yml` jobs and of the `shellcheck.yml` job is
  one expression once whitespace is collapsed, equal to the one
  `docs/security_posture.md` quotes
  (`tests/unit/test_ci_portability.py::test_ci_and_shellcheck_runs_on_expressions_are_identical`,
  `::test_security_posture_quotes_the_trust_predicate_of_the_workflows`).
- No step of `ci.yml` or `shellcheck.yml` that can run on a `pull_request`
  event references the `secrets` context, and a copy of `ci.yml` that hands
  one to such a step, by any of eight routes, is named
  (`tests/unit/test_ci_portability.py::test_no_step_reachable_from_a_pull_request_reads_a_secret`,
  `::test_a_secret_reachable_from_a_pull_request_is_named`).
- The derived required-check names remain unchanged, and skipped jobs remain
  subject to the existing merge gate. No test of this slice pins the `name:`
  of a job; the evidence is the diff, which edits no `name:` key, and the
  required checks reported on this slice's own pull request.
- The tests above are static: they parse and simulate the committed
  workflows and run no fork-authored code.

## Dependencies and risks

This slice has no code dependency. S5 must still prevent approval of fork
workflow changes, and later slices must close the separate auto-fix,
auto-merge, local execution, and pull-request-head verification surfaces.
GitHub-hosted compatibility must be validated by a real hosted run after the
full fork path is delivered.
