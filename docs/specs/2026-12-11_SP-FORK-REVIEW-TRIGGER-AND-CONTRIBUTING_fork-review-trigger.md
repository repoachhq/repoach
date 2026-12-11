---
id: SP-FORK-REVIEW-TRIGGER-AND-CONTRIBUTING
title: Fork PRs trigger the review bench only via a `/repoach review` comment; docs match reality
version: 0.1
status: approved
author: maintainer
created: 2026-12-11
updated: 2026-12-11

owns:
  code: []
  resources:
    - .github/workflows/auto-review.yml
    - CONTRIBUTING.md
    - README.md

depends_on:
  - SP-FORK-CI-HOSTED-RUNNER
  - SP-FORK-NO-AUTOFIX-OR-BOT-MERGE
  - SP-FORK-CI-SHA-BOUND-APPROVAL
  - SP-COMMUNITY-ONBOARDING
provides_to: []

constraints: {}
---

# Fork PRs trigger the review bench only via a `/repoach review` comment; docs match reality

## Intent

Resolve the measured contradiction F12: `CONTRIBUTING.md` promised `/repoach review` and
"checks show as skipped", but no code parsed `/repoach review`, and since SP-FORK-CI-HOSTED-RUNNER
the fork checks are not `skipped` but wait for maintainer approval then run on `ubuntu-latest`.
On a fork PR, only a maintainer comment starting with `/repoach review` may start the review
bench (choix A): an ordinary comment on a fork PR is a clean no-op that spends zero LLM budget.
Same-repository PRs keep the existing behavior: any maintainer comment re-evaluates the gate.
The contributor docs then describe the real path.

## Context

`auto-review.yml` job `review` resolves the PR number and `is_cross_repository` (from the
`gh` API, since the `issue_comment` payload does not carry `isCrossRepository`), then installs
the package, checks out the PR head as data only, starts the LLM proxy sidecar and runs
`review pr`. Today every maintainer comment on a fork PR boots the proxy and runs the bench.

## Change

- `.github/workflows/auto-review.yml`, job `review`: a new step right after
  `Resolve PR number` — when `github.event_name == 'issue_comment'` and
  `steps.pr.outputs.is_cross_repository == 'true'`, the trimmed comment body must start with
  `/repoach review`, otherwise the step exits 0 (clean no-op) before `Checkout PR head`,
  `Start LLM proxy sidecar` and `review pr`. Same-repo PRs and non-comment events are
  untouched.
- `CONTRIBUTING.md` (lines ~14 and the fork note ~108-112), `README.md` (~346) and
  `SP-COMMUNITY-ONBOARDING` G7: describe the real fork path —
  1. CI and ShellCheck on a fork PR wait for maintainer approval
     (`all_external_contributors`), then run on GitHub-hosted `ubuntu-latest`; PRs touching
     `.github/**` are refused by the fork gate.
  2. A maintainer comments `/repoach review` to run the review bench in data-only mode
     (no auto-fix, no bot auto-merge on forks).
  3. A maintainer merges explicitly via `scripts/safe_merge.sh` once CI, review and gate
     are green.
  The phrase "checks show as skipped" is removed everywhere.

## Acceptance criteria

- AC1: `python -c "import yaml; yaml.safe_load(open('.github/workflows/auto-review.yml'))"` exits 0.
- AC2: `pytest -q tests/unit/test_fork_review_trigger.py` passes:
  - the filter step exists in job `review`, after `Resolve PR number`, before
    `Start LLM proxy sidecar`;
  - the step's script requires the `/repoach review` prefix only when
    `issue_comment` and `is_cross_repository == 'true'`;
  - a simulated ordinary fork `issue_comment` exits the job before the proxy step, a
    `/repoach review` fork comment proceeds, and a same-repo comment is unaffected.
- AC3: `python scripts/check_contributing.py CONTRIBUTING.md` exits 0.
- AC4: `grep -ri "show as skipped" CONTRIBUTING.md README.md docs/specs/` returns nothing.
- AC5: `pytest -q tests/unit/test_auto_review_workflow_wiring.py tests/unit/test_merge_wait_workflows.py` still passes.

## Risks

- Doc/implementation divergence until the `develop → main` release (F19): before the release,
  any maintainer comment still triggers the bench on `main`; only the budget saving on ordinary
  fork comments waits for the release. Mitigation: ship this spec with the release.
