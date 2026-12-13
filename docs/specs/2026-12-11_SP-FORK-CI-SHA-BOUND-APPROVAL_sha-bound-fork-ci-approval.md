---
id: SP-FORK-CI-SHA-BOUND-APPROVAL
title: SHA-bound approval of fork CI runs via CLI
version: 0.3
status: approved
author: agent
created: 2026-12-11
updated: 2026-12-11

owns:
  code: []
  resources: []

depends_on: [SP-FORK-GATE-HEAD-REF, SP-FORK-CI-HOSTED-RUNNER, SP-UNIVERSAL-CI-ENTRY]
provides_to: []

constraints: {}
---

# SHA-bound approval of fork CI runs via CLI

Amendment (0.2, 2026-12-11): `owns.code` narrowed to `[]` because both `src/repoach/ci_entry/approve_fork.py` and `src/repoach/ci_entry/cli.py` live under `src/repoach/ci_entry/`, which is owned by `SP-UNIVERSAL-CI-ENTRY`, so claiming either here caused ownership overlap and undeclared edges.

Amendment (0.3, 2026-12-11): the GitHub REST endpoint `GET /pulls/<N>` used by `run_approval` omits GraphQL's `isCrossRepository` field, so the previous check refused every real fork PR in production. Fork provenance is now derived fail-closed from the REST payload itself: `head.repo` must differ from `base.repo`, compared by strict integer `id` and falling back to a case-insensitive `full_name` when ids are absent. Missing or malformed repository metadata (deleted fork with `head.repo == null`, missing `base.repo`, bool ids, empty names) is treated as not-a-fork; there is no fallback to `isCrossRepository` because the endpoint never sends it. The AC1 and AC6 selectors are aligned with the actual test names in `tests/unit/test_approve_fork.py`.

## Intent

A maintainer must be able to approve a fork's CI runs bound to the exact commit SHA they inspected, replacing the GitHub web UI "Approve and run" button with a testable CLI command that fails closed on any deviation. This closes the TOCTOU window (T7) and enforces the `.github/**` freeze (T1) before any workflow executes.

## Context

- S6 (`SP-FORK-GATE-HEAD-REF`) added `PullRequest.is_cross_repository` and `Forge.head_ref_spec()` returning `refs/pull/<N>/head` for GitHub. The fresh-head check reads this ref.
- S1 (`SP-FORK-CI-HOSTED-RUNNER`) routed fork PR CI jobs to `ubuntu-latest` when approved.
- The `ci` command group (`src/repoach/ci_entry/cli.py`) is owned by `SP-UNIVERSAL-CI-ENTRY` and already contains `ci review`, `ci doctor`, `ci init`. New subcommands are added under the same Typer app `ci_app`.
- `SETTINGS_FREE_COMMANDS` in `src/repoach/cli/main.py` already includes `"ci"` so `repoach ci approve-fork --help` works without configuration.
- GitHub `actions/runs` API returns workflow runs; those awaiting approval have `status == "action_required"` (or `conclusion == "action_required"`). The `POST /actions/runs/{run_id}/approve` endpoint approves a single run.
- The merge commit SHA of a PR (`merge_commit_sha`) is available via `gh pr view --json merge_commit_sha`. Its workflow file blob SHAs can be read via `GET /repos/:owner/:repo/contents/<path>?ref=<merge_commit_sha>` (returns a blob object with `sha`).
- `origin/develop` blob SHAs are read locally via `git ls-tree origin/develop -- <path>`.

## Goals

- G1: New pure module `src/repoach/ci_entry/approve_fork.py` with logic that takes injected `gh`/`git` seams, so all decisions are testable with real boundary fakes.
- G2: New Typer subcommand `repoach ci approve-fork <PR> --head <SHA> [--dry-run] [--json]` in `src/repoach/ci_entry/cli.py`.
- G3: All checks fail-closed before any `POST /approve`:
  1. `--head` is a mandatory full 40-hex SHA.
  2. PR is `open`, targets `integration_branch` (`develop`), and `is_cross_repository` is `true`.
  3. `api_head` (PR `head.sha`) == `ls_remote` (`git ls-remote origin refs/pull/<N>/head`) == `--head`.
  4. Full paginated file list via `GET /pulls/<N>/files?per_page=100`; `len(files) == changed_files`; no file touches `.github/` (path == `.github` or startswith `.github/`).
  5. For each of `ci.yml`, `shellcheck.yml`, `affected-jobs.toml`: blob SHA at `merge_commit_sha` == blob SHA on `origin/develop`.
  6. List runs with `head_sha == --head`, `status == "action_required"`, `path` in `{ci.yml, shellcheck.yml}`; **never** approve `auto-review.yml` or any unknown workflow.
  7. `--dry-run` prints plan and emits zero `POST /approve`.
- G4: Human stderr line + JSON stdout report; `--json` prints only the JSON document.

## Non-Goals

- NG1: No change to GitHub Actions workflows (`.github/workflows/*.yml`).
- NG2: No modification of `scripts/safe_merge.sh` (handled by S4).
- NG3: No auto-merge logic; this command only approves runs so CI can execute on `ubuntu-latest` (S1).

## Assumptions

- A1: `origin` advertises `refs/pull/<N>/head` to `git ls-remote`.
- A2: `gh` CLI is authenticated as a maintainer with `repo`/`workflow` scope for `POST /approve`.
- A3: The `merge_commit_sha` is non-empty (PR not in conflict, mergeability already computed).

## Interface

Inputs (to `run_approval`):
- `pr_number: int` — Pull request number.
- `head: str` — Full 40-hex commit SHA the maintainer inspected.
- `seams: GhSeams` — Protocol with `run_gh(args) -> CommandResult`, `run_git(args) -> CommandResult`.
- `dry_run: bool = False` — When true, never POST.

Outputs:
- `ApprovalReport` (Pydantic model):
  - `pr_number`, `head`, `dry_run`, `ok: bool`
  - `refusal: str | None` — why the approval was refused
  - `api_head`, `ls_remote_head`, `merge_commit_sha`
  - `files_checked: int`
  - `eligible_run_ids: list[int]` — runs that would be / were approved
  - `held_back: list[HeldRun]` — runs at this SHA in `action_required` with disallowed paths
  - `approved_run_ids: list[int]` — run IDs successfully POSTed (empty when `dry_run`)

Errors:
- All failure modes return a report with `ok=False` and `refusal` naming the specific check; exit code 1.

## Behavior

### Nominal

1. Validate `--head` is 40 lowercase hex chars.
2. `gh api repos/:owner/:repo/pulls/<N>` → require `state == "open"`, `base.ref == "develop"`, and `head.repo` different from `base.repo` (REST fork provenance by strict integer `id`, case-insensitive `full_name` fallback, fail-closed). Extract `head.sha`, `merge_commit_sha`, `changed_files`.
3. `git ls-remote origin refs/pull/<N>/head` → compare with `--head` and `api_head`.
4. `gh api --paginate --slurp repos/:owner/:repo/pulls/<N>/files?per_page=100` → flatten pages; require `len(files) == changed_files`; scan each file's `filename` and `previous_filename` for `.github/` touch.
5. `gh api repos/:owner/:repo/contents/<path>?ref=<merge_commit_sha>` for each protected workflow → get blob SHA; `git ls-tree origin/develop -- <path>` for develop-side blob SHA; require equality.
6. `gh api --paginate --slurp repos/:owner/:repo/actions/runs?head_sha=<head>&event=pull_request` → filter `head_sha == head` and `status == "action_required"`. Keep `run_id` where `path in {ci.yml, shellcheck.yml}`. Record others as `held_back`.
7. If not `dry_run`: `POST /actions/runs/{run_id}/approve` for each eligible `run_id`.
8. Print human line to stderr; JSON to stdout (or JSON-only with `--json`).

### Edge cases

- `changed_files > 3000` → GitHub API truncates; `len(files) != changed_files` triggers refusal (fail-closed).
- `merge_commit_sha` missing or empty → refusal ("merge commit unavailable / conflict").
- Unknown workflow in `action_required` → listed in `held_back`, never approved.
- `--head` mismatches `api_head` or `ls_remote` → refusal (T7 TOCTOU).
- File renamed from/to `.github/` → `previous_filename` or `filename` catches it → refusal.

### Failure scenarios

- `gh`/`git` subprocess error → refusal with stderr excerpt.
- `POST /approve` returns non-2xx → refusal naming the run_id.
- Network timeout → refusal (subprocess timeout configured).

## Architecture Impact

- Adds dependency: SP-FORK-CI-SHA-BOUND-APPROVAL -> SP-FORK-GATE-HEAD-REF (uses `is_cross_repository` and `refs/pull/<N>/head`).
- Adds dependency: SP-FORK-CI-SHA-BOUND-APPROVAL -> SP-FORK-CI-HOSTED-RUNNER (runs approved here execute on `ubuntu-latest` per S1).
- Adds dependency: SP-FORK-CI-SHA-BOUND-APPROVAL -> SP-UNIVERSAL-CI-ENTRY (edits `ci_entry/cli.py` under its ownership edge).
- New / changed coupling, cycles, or shared state: none.

## Diagram

```mermaid
flowchart TD
    A[repoach ci approve-fork] --> B[Validate --head 40 hex]
    B --> C[PR view: open, base=develop, head.repo != base.repo]
    C --> D[ls-remote refs/pull/N/head == --head == api_head]
    D --> E[Paginated files list: len == changed_files]
    E --> F[No file touches .github/]
    F --> G[Blob SHAs at merge_commit_sha == origin/develop]
    G --> H[Filter runs: head_sha, action_required, allowed paths]
    H --> I{--dry-run?}
    I -->|Yes| J[Print plan, 0 POST]
    I -->|No| K[POST /approve per eligible run_id]
    K --> L[JSON report with approved_run_ids]
    J --> L
```

## Acceptance Criteria

- [ ] AC1: refuses when `--head` mismatches `api_head` or `ls_remote` (T7): `tests/unit/test_approve_fork.py::test_refuses_when_head_mismatches_api_head` and `tests/unit/test_approve_fork.py::test_refuses_when_head_mismatches_ls_remote`.
- [ ] AC2: refuses any diff touching `.github/` including rename (T1/S2): `tests/unit/test_approve_fork.py::test_refuses_any_diff_touching_github_including_rename`.
- [ ] AC3: refuses when merge-commit workflow blob differs from `origin/develop` (pre-S1 run or stale merge): `tests/unit/test_approve_fork.py::test_refuses_when_merge_commit_workflow_differs_from_origin_develop`.
- [ ] AC4: approves only allowlisted held runs (`ci.yml`, `shellcheck.yml`) at exact SHA, never `auto-review.yml`: `tests/unit/test_approve_fork.py::test_approves_only_allowlisted_held_runs_at_exact_sha`.
- [ ] AC5: `--dry-run` issues zero `POST /approve`: `tests/unit/test_approve_fork.py::test_dry_run_issues_no_post`.
- [ ] AC6: refuses same-repo PR, non-develop base, or closed PR: `tests/unit/test_approve_fork.py::test_refuses_same_repo_pr`, `tests/unit/test_approve_fork.py::test_refuses_non_develop_base`, and `tests/unit/test_approve_fork.py::test_refuses_closed_pr`.
- [ ] AC7: `--head` must be 40 hex characters: `tests/unit/test_approve_fork.py::test_refuses_malformed_head`.
- [ ] AC8: `repoach ci approve-fork --help` works without config (SETTINGS_FREE_COMMANDS): manual verification.
- [ ] AC9: `repoach arch check --base origin/develop` passes.
- [ ] AC10: `pytest -q tests/unit/test_approve_fork.py` + neighboring ci_entry tests green.
- [ ] AC11: `scripts/ci_local.sh --affected origin/develop` green.
- [ ] AC12: REST `GET /pulls/<N>` payloads without `isCrossRepository` still detect fork provenance from `head.repo` vs `base.repo` (fail-closed on deleted or malformed repos): `tests/unit/test_approve_fork.py::test_detects_fork_from_rest_head_and_base_repo_without_is_cross_repository`.

## Open Questions

None.
