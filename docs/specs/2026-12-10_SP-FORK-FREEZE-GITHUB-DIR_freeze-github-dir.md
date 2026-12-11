---
id: SP-FORK-FREEZE-GITHUB-DIR
title: Freeze .github paths for fork pull requests at the pure merge gate
version: 0.2
status: approved
author: agent
created: 2026-12-10
updated: 2026-12-11

owns:
  code: [tests/unit/test_fork_github_freeze.py]
  resources: []

depends_on: [SP-FORK-CI-HOSTED-RUNNER, SP-FORK-GATE-HEAD-REF, SP-UNIVERSAL-FORGE, SP-FINDINGS-INIT-RACE, SP-DEDUP-CLASSIFICATION-CONSTANTS, SP-OPEN-THREADS-BLOCK-THE-MERGE]
provides_to: []

constraints: {}
---

# SP-FORK-FREEZE-GITHUB-DIR — freeze `.github/**` for fork pull requests

Amendment (0.2, 2026-12-11): `owns.code` narrowed to `tests/unit/test_fork_github_freeze.py` because `src/repoach/review/merge_gate.py` is owned by `SP-DEDUP-CLASSIFICATION-CONSTANTS`, `src/repoach/forge/protocol.py` is owned by `SP-UNIVERSAL-FORGE`, and `src/repoach/review/auto_merge.py` is an un-owned frontier module; claiming them here caused ownership overlap and undeclared edges.

## Intent

A fork pull request must not be able to change the workflow, affected-job
table, or another file under `.github/` and then reach the pure merge gate.
The gate therefore verifies complete changed paths from a trusted local git
checkout pinned to the verified head and refuses the fork when it cannot
prove that the protected directory was untouched between a trusted base and
that head.
Same-repository pull requests keep the maintainer path: this rule does not
block their `.github/**` changes.

## Scope

- Add a pure `fork_forbidden_paths` check for normalized POSIX paths under
  `.github/`.
- Extract both the old `a/` path and the new `b/` path from every `diff --git`
  header, so deletions and renames cannot hide the protected old path.
- Carry one explicit `ForkContext` (`FORK`, `SAME_REPO`, or `UNKNOWN`)
  through every gate caller (including sticky review report rendering).
  `UNKNOWN` is fail-closed and represents missing or unreadable pull request
  metadata.
- Run the check from the shared `decide_at_head` path used by the read-only
  review gate and auto-merge evaluation.
- Authorize a fork only from complete changed paths returned by trusted local
  git primitives for the immutable verified head (explicitly supplied checkout,
  never ambient CWD) and a freshly fetched `origin/<base_ref>` merge-base
  full SHA verified as an ancestor of `verified_head` (never falling back to
  a stale remote-tracking ref or local `refs/heads/<base_ref>`). A missing
  head tree, missing base, failed path read, or incomplete result is unchecked
  and refuses closed.
- Never fall back to `Forge.diff` or another mutable current-diff read for the
  fork-freeze decision. Forge adapters remain available to other callers.
- Preserve both old and new paths for renames and deletions. The local git
  path query uses rename-disabled name output so both sides are explicit.
- Render only fixed fork-freeze categories in decision reasons and fixed
  diagnostics in `diff_touched_paths` errors. Do not copy forge diagnostics,
  diff headers, or attacker-controlled path text into a rendered refusal
  reason or parser error; structured facts may retain normalized paths for
  contract inspection.

## Non-goals

- Do not block a fork pull request from being opened on the forge.
- Do not block same-repository pull requests because they touch `.github/`.
- Do not alter CI workflow routing or fork approval on the forge.
- Do not merge a fork automatically; that policy belongs to
  `SP-FORK-GATE-HEAD-REF`.

## Interface and behavior

`fork_forbidden_paths(files: Sequence[str]) -> list[str]` returns the unique,
normalized paths that touch `.github/`, in input order. Diff path extraction
keeps both sides of `diff --git a/<old> b/<new>`; the existing post-image-only
`diff_files` contract remains unchanged for its other callers. The parser
removes the `a/` and `b/` prefixes before `fork_forbidden_paths` normalizes
paths, so a real first-level directory named `a` remains `a`.

`MergeFacts` carries the `ForkContext`, whether the fork freeze was checked,
which protected paths were found, and one fixed `ForkFreezeError` category
when evidence is unavailable. The default freeze state is unchecked;
`compute_merge_decision` refuses `UNKNOWN`, an unchecked fork, or any
protected path, including facts constructed outside the auto-merge path.

When a pull request is classified as `ForkContext.FORK` and `repo_root` is
omitted (`None`), `decide_at_head`, `evaluate_merge_gate`, and `run_auto_merge`
each return their typed fail-closed refusal (`ForkFreezeError.HEAD_UNAVAILABLE`,
reason `fork freeze evidence unavailable: head_unavailable`, `OUTCOME_SKIP_GATE`
for gate/auto-merge outcomes) before any head resolution, ambient CWD use, or
git action. Same-repository pull requests (`ForkContext.SAME_REPO`) keep the
existing ambient CWD fallback.

## Round 3 decision

The review identified four issues; all four findings are
founded. Two reads around a mutable diff do not guarantee provenance. The
implementation therefore uses one explicit fork classification and immutable
head/base-bound local git evidence, with no mutable-diff fallback.

## Acceptance Criteria

- [ ] `tests/unit/test_fork_github_freeze.py::test_fork_pr_touching_github_workflow_or_affected_table_is_refused`
- [ ] `tests/unit/test_fork_github_freeze.py::test_fork_pr_renaming_or_deleting_under_github_is_refused`
- [ ] `tests/unit/test_fork_github_freeze.py::test_fork_pr_with_unreadable_diff_fails_closed`
- [ ] `tests/unit/test_fork_github_freeze.py::test_missing_pr_metadata_fails_closed_for_fork_freeze`
- [ ] `tests/unit/test_fork_github_freeze.py::test_fork_pr_with_headerless_diff_fails_closed`
- [ ] `tests/unit/test_fork_github_freeze.py::test_fork_pr_with_malformed_diff_header_fails_closed`
- [ ] `tests/unit/test_fork_github_freeze.py::test_fork_pr_head_change_between_diff_and_decision_is_refused`
- [ ] `tests/unit/test_fork_github_freeze.py::test_pure_gate_refuses_unchecked_fork_facts`
- [ ] `tests/unit/test_fork_github_freeze.py::test_fork_pr_outside_github_is_admitted`
- [ ] `tests/unit/test_fork_github_freeze.py::test_same_repo_pr_touching_github_is_not_refused_by_fork_freeze`
- [ ] `tests/unit/test_fork_github_freeze.py::test_unknown_fork_context_is_refused_without_diff_read`
- [ ] `tests/unit/test_fork_github_freeze.py::test_fork_freeze_uses_verified_head_and_trusted_base_paths`
- [ ] `tests/unit/test_fork_github_freeze.py::test_fork_freeze_rejects_unavailable_local_path_evidence`
- [ ] `tests/unit/test_fork_github_freeze.py::test_decision_uses_fixed_fork_freeze_categories`
- [ ] `tests/unit/test_fork_github_freeze.py::test_known_fork_without_repo_root_refuses_before_head_cwd_or_git`
- [ ] `tests/unit/test_fork_github_freeze.py::test_same_repo_without_repo_root_keeps_cwd_behavior`

## Verification

The focused command is:

```bash
pytest -q tests/unit/test_fork_github_freeze.py tests/unit/test_merge_gate.py tests/unit/test_review_gate.py
```

The full unit and integration suites, Ruff checks, formatting check, and repository lint
scripts must also pass. A mutation that disables the fork refusal must make
the focused fork-freeze tests fail.
