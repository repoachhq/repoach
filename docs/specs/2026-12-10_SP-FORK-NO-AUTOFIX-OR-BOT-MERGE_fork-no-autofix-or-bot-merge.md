---
id: SP-FORK-NO-AUTOFIX-OR-BOT-MERGE
title: Fork PRs never run auto-fix or bot auto-merge
version: 0.1
status: approved
author: maintainer
created: 2026-12-10
updated: 2026-12-10

owns:
  code: []
  resources: []

depends_on: []
provides_to: []

constraints: {}
---

# Fork PRs never run auto-fix or bot auto-merge

## Intent

Ensure pull requests and merge requests from forks — or with missing, null, or malformed
cross-repository provenance — never execute the Coder auto-fix loop or bot auto-merge.
Positively identified same-repository changes retain their existing workflow and Coder
behavior unchanged.

## Context

In the review factory, `auto-review.yml` runs `review`, then optionally `auto_fix` (which
executes PR code with `contents: write` and the `bots` Environment) and `auto_merge` (which
mints the merge identity token). In Python, `run_coder_fix_from_findings` reads PR metadata
from the selected forge (`GitHubForge` or `GitLabForge`) before touching the findings ledger,
git, verifiers, LLM, or push.

Previously:
- `auto-review.yml` did not emit `is_cross_repository` from `review`, did not gate
  `auto_fix` or `auto_merge` on `needs.review.outputs.is_cross_repository == 'false'`, and
  did not pin `auto_merge`'s checkout to the trusted base ref.
- `run_coder_fix_from_findings` had no fork provenance guard.
- `pull_request_from_github` coerced missing, null, or malformed `isCrossRepository` values
  via `bool(...)` into `False`, and `pull_request_from_gitlab` collapsed missing or malformed
  project IDs into `is_cross_repository=False`, erasing provenance uncertainty before the
  Coder guard could inspect it.

## Goals

- G1: Emit `is_cross_repository` from `auto-review.yml`'s `review` job using strict boolean
  extraction (`true`, `false`, or empty) and gate both `auto_fix` and `auto_merge` fail-closed
  on `needs.review.outputs.is_cross_repository == 'false'`.
- G2: Pin `auto_merge`'s `Checkout` step in `auto-review.yml` to the trusted base ref
  (`${{ github.event.pull_request.base.ref || 'develop' }}`).
- G3: Preserve provenance uncertainty across the trusted input boundary for supported forges
  (`PullRequest`, `GitHubForge`, `GitLabForge`) without weakening existing protocol or
  conformance contracts, and refuse cross-repository or unverified provenance fail-closed in
  `run_coder_fix_from_findings` with `ReasonCode.FORK_PR_REFUSED` before any ledger, git,
  verifier, LLM, or push side effect.
- G4: Lock existing cross-repository guards in `merge-on-ci.yml` with regression tests without
  modifying `merge-on-ci.yml`.

## Non-Goals

- NG1: Modify `.github/workflows/merge-on-ci.yml`, `ci.yml`, or `shellcheck.yml` (owner
  authorization covers `.github/workflows/auto-review.yml` only).
- NG2: Add GitHub Environment protection rules on `bots`.
- NG3: Change the recorded conformance fixture serialization format for `PullRequest` or
  weaken existing GitLab `SP-FORK-GATE-HEAD-REF` assertions.

## Assumptions

- A1: `gh pr view --json ...,isCrossRepository` returns a JSON boolean (`true` or `false`)
  for normal GitHub PR responses; anything else is treated as unknown provenance.
- A2: GitLab `GET projects/:id/merge_requests/:iid` returns integer `source_project_id` and
  `target_project_id` for normal GitLab MR responses; anything missing or non-integer (or a
  boolean) is treated as unknown provenance for Coder auto-fix.
- A3: Owner authorization has been granted for edits to `.github/workflows/auto-review.yml`
  alone among workflow files.

## Interface

Inputs:
- GitHub `gh pr view` / `gh pr list` JSON field `isCrossRepository`: strict `bool` (`True` or
  `False`); any absent, `null`, or non-bool value maps to unknown provenance.
- GitLab `merge_requests/:iid` JSON fields `source_project_id`, `target_project_id`: pair of
  non-bool `int` values; equality positively identifies same-repository, inequality identifies
  cross-repository, and any missing or malformed value marks provenance unknown.
- `auto-review.yml` `review` job output `is_cross_repository`: `'true'`, `'false'`, or `''`.

Outputs:
- `PullRequest.is_cross_repository`: `StrictBool | None = False` (`None` on GitHub when
  `isCrossRepository` is missing or malformed; `bool` when positively reported).
- `PullRequest.provenance_known`: `StrictBool = Field(default=True, exclude=True)` (excluded
  from JSON serialization so protocol fixtures stay unchanged; `False` whenever either forge
  adapter cannot positively establish same-repository vs cross-repository provenance).
- `ReasonCode.FORK_PR_REFUSED = "fork_pr_refused"`: returned on `CoderFindingsResult` when
  provenance is cross-repository or unverified; CLI `review fix` maps non-push results to
  exit code `4`.

Errors:
- `ForgeError` from `forge.pull_request(pr_number)`: caught in `run_coder_fix_from_findings`,
  logged as `coder_findings.pr_view_failed`, and refused fail-closed with
  `ReasonCode.FORK_PR_REFUSED`.

## Behavior

### Nominal

- Same-repository PR on GitHub (`isCrossRepository == false`) or GitLab
  (`source_project_id == target_project_id`, both non-bool ints):
  - `auto-review.yml` emits `is_cross_repository=false`, allowing `auto_fix` and `auto_merge`
    subject to their existing gates.
  - `PullRequest` carries `is_cross_repository=False` and `provenance_known=True`.
  - `run_coder_fix_from_findings` passes the provenance guard and proceeds normally.

### Edge cases

- Cross-repository PR (`isCrossRepository == true` or differing integer GitLab project IDs):
  - `auto-review.yml` emits `is_cross_repository=true`; both `auto_fix` and `auto_merge`
    conclude `skipped`.
  - `run_coder_fix_from_findings` returns immediately with
    `reason_code=ReasonCode.FORK_PR_REFUSED`,
    `no_op_reason="cross-repository pull request refused"`, `pushed=False`, without
    initializing the ledger DB or calling git, verifiers, diff, LLM, or push.
- Missing, `null`, or malformed provenance (`"false"`, `"true"`, `""`, `0`, `1`, `[]`, `{}`,
  missing/null/string/bool GitLab project IDs, or objects missing `is_cross_repository`):
  - `auto-review.yml` emits `is_cross_repository=` (empty); both `auto_fix` and `auto_merge`
    conclude `skipped`.
  - `pull_request_from_github` sets `is_cross_repository=None` and `provenance_known=False`.
  - `pull_request_from_gitlab` preserves `is_cross_repository=False` for `SP-FORK-GATE-HEAD-REF`
    compatibility while setting `provenance_known=False`.
  - `run_coder_fix_from_findings` refuses immediately with
    `reason_code=ReasonCode.FORK_PR_REFUSED`,
    `no_op_reason="same-repository provenance missing or unreadable; refusing"`,
    `pushed=False`, with zero DB/git/verifier/LLM/push side effects.

### Failure scenarios

- `gh pr view` fails in `auto-review.yml` `Resolve PR number` -> `is_cross_repository` is
  emitted empty and both `auto_fix` and `auto_merge` skip fail-closed.
- `forge.pull_request(pr_number)` raises `ForgeError` in `run_coder_fix_from_findings` ->
  `pr` is `None`, refusal returns `ReasonCode.FORK_PR_REFUSED` with zero side effects.

## Architecture Impact

- Adds dependency: none (changes stay within existing module boundaries in `repoach.forge`
  and `repoach.review.coder_findings` with no new intra-repo imports).
- Removes dependency: none.
- New / changed coupling, cycles, or shared state: `PullRequest` widens
  `is_cross_repository` to `StrictBool | None` and adds non-serialized `provenance_known` so
  both supported forge adapters preserve uncertainty across the protocol boundary without
  altering serialized conformance fixtures.

## Diagram

```mermaid
flowchart TD
    A["Forge payload (gh / glab)"] --> B["Forge adapter (strict provenance parse)"]
    B --> C{"is_cross_repository is False AND provenance_known is True?"}
    C -- "No (true / None / unknown)" --> D["Refuse: ReasonCode.FORK_PR_REFUSED (no DB/git/LLM/push)"]
    C -- "Yes (same-repo verified)" --> E["Proceed with Coder fix loop"]
```

## Acceptance Criteria

- [x] AC1: `review` job in `.github/workflows/auto-review.yml` queries `isCrossRepository`
  and emits `outputs.is_cross_repository`
  (`tests/unit/test_auto_review_workflow_wiring.py::test_review_emits_is_cross_repository_output`).
- [x] AC2: `auto_fix` and `auto_merge` in `.github/workflows/auto-review.yml` skip when
  `needs.review.outputs.is_cross_repository` is `'true'` or `''` and run when `'false'`
  (`tests/unit/test_auto_review_workflow_wiring.py::test_auto_fix_and_auto_merge_skip_unverified_provenance`).
- [x] AC3: `auto_merge` `Checkout` step pins the trusted base ref
  (`tests/unit/test_auto_review_workflow_wiring.py::test_auto_merge_checkout_pins_trusted_base_ref`).
- [x] AC4: Existing cross-repository guards in `.github/workflows/merge-on-ci.yml` stay
  locked (`tests/unit/test_merge_wait_workflows.py::test_merge_on_ci_excludes_cross_repository_prs`).
- [x] AC5: `run_coder_fix_from_findings` refuses fork, missing, and unreadable provenance
  with `ReasonCode.FORK_PR_REFUSED` and zero DB/diff/LLM/push side effects
  (`tests/unit/test_fork_autofix_guard.py::test_run_coder_fix_from_findings_refuses_unverified_provenance`).
- [x] AC6: Realistic offline adapter-to-coder tests exercise real `GitHubForge` and
  `GitLabForge` payload parsing for missing/null/malformed provenance and valid true/false
  controls
  (`tests/unit/test_fork_autofix_guard.py::test_github_adapter_to_coder_refuses_missing_null_or_malformed_provenance`,
  `tests/unit/test_fork_autofix_guard.py::test_github_adapter_to_coder_valid_controls`,
  `tests/unit/test_fork_autofix_guard.py::test_gitlab_adapter_to_coder_refuses_missing_null_or_malformed_provenance`,
  `tests/unit/test_fork_autofix_guard.py::test_gitlab_adapter_to_coder_valid_controls`).
- [x] AC7: `ReasonCode.FORK_PR_REFUSED` exists and maps to non-push CLI exit code `4` in
  `review fix`
  (`tests/unit/test_fork_autofix_guard.py::test_reason_code_fork_pr_refused_and_cli_exit_code`).

## Open Questions

None.
