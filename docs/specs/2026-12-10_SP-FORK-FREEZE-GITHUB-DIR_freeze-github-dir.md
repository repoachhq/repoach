---
id: SP-FORK-FREEZE-GITHUB-DIR
title: Freeze .github paths for fork pull requests at the pure merge gate
version: 0.1
status: approved
author: agent
created: 2026-12-10
updated: 2026-12-10

owns:
  code: [src/repoach/review/merge_gate.py, src/repoach/review/auto_merge.py, src/repoach/forge/protocol.py]
  resources: []

depends_on: [SP-FORK-CI-HOSTED-RUNNER, SP-FORK-GATE-HEAD-REF]
provides_to: []

constraints: {}
---

# SP-FORK-FREEZE-GITHUB-DIR — freeze `.github/**` for fork pull requests

## Intent

A fork pull request must not be able to change the workflow, affected-job
table, or another file under `.github/` and then reach the pure merge gate.
The gate therefore verifies the diff from the trusted forge boundary and
refuses the fork when it cannot prove that the protected directory was
untouched at the verified head.
Same-repository pull requests keep the maintainer path: this rule does not
block their `.github/**` changes.

## Scope

- Add a pure `fork_forbidden_paths` check for normalized POSIX paths under
  `.github/`.
- Extract both the old `a/` path and the new `b/` path from every `diff --git`
  header, so deletions and renames cannot hide the protected old path.
- Carry explicit, backwards-compatible fork-freeze facts in `MergeFacts`.
- Run the check from the shared `decide_at_head` path used by the read-only
  review gate and auto-merge evaluation.
- After reading a fork diff, re-read `Forge.head_sha` and compare it with the
  already verified head passed to `decide_at_head`. GitHub and GitLab both
  implement these protocol methods, so this closes the diff/head race without
  depending on forge-specific compare APIs. A mismatch, missing SHA, or read
  error marks the freeze unchecked and the pure gate refuses closed. The
  second read is deliberately after parsing the diff, so a fork push between
  the diff read and the decision cannot make an old safe diff authorize the
  new head.
- Fail closed for a fork when `forge.diff` raises `ForgeError`, naming the
  protected paths when a path is found and naming the unreadable-diff reason
  when the diff cannot be read.
- Treat unreadable pull request metadata as an unverified fork context so the
  `.github/**` freeze cannot be skipped.
- Fail closed when a fork diff has no `diff --git` header, including an empty
  or truncated diff response.
- Keep all `diff --git` shape validation in `diff_touched_paths`; callers only
  translate its `ValueError` into the fork-freeze fact tuple.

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

`MergeFacts` carries the fork context, whether the fork freeze was checked,
which protected paths were found, and why the diff was unreadable. The default
freeze state is unchecked; `compute_merge_decision` applies it to fork facts
and refuses an unchecked fork freeze or any protected path, including facts
constructed outside the auto-merge path.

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

## Verification

The focused command is:

```bash
pytest -q tests/unit/test_fork_github_freeze.py tests/unit/test_merge_gate.py tests/unit/test_review_gate.py
```

The full unit suite, Ruff checks, formatting check, and repository lint
scripts must also pass. A mutation that disables the fork refusal must make
the focused fork-freeze tests fail.
