---
id: SP-FORK-GATE-HEAD-REF
title: A fork pull request is verified at its pull head ref and never merged automatically
version: 0.2
status: approved
author: agent
created: 2026-12-09
updated: 2026-12-10

owns:
  code: [tests/unit/test_forge_recorded_github.py, tests/unit/test_forge_gitlab.py]
  resources: []

depends_on: [SP-UNIVERSAL-FORGE, SP-AUTOMERGE-FRESH-HEAD, SP-PRECISION-MEASUREMENT, SP-AUTO-MERGE-WAITS-FOR-CHECKS-NOT-ITSELF]
provides_to: []

constraints: {}
---

# A fork pull request is verified at its pull head ref and never merged automatically

## Intent

A pull request opened from a fork has no `refs/heads/<head_ref>` on
`origin`, so the fresh-head check refuses it as a stale head even with
CI green, so `repoach review gate` cannot judge it. This spec makes the
protocol say whether a change comes from another repository and reads a
fork's tip from the forge's own pull head ref, so the gate judges a
fork at its exact head. It does not open the automatic merge to forks:
`run_auto_merge` never merges a fork nor deletes its branch, even with
CI and review green. Outside code reaches `develop` only by a
maintainer's manual merge (owner policy). It is the first slice of the
fork-CI plan: the later slices (workflow provenance, `safe_merge.sh`,
approval by run id) build on it.

## Context

- `PullRequest` (`src/repoach/forge/protocol.py:471-498`) carries no
  cross-repository field; `Forge.fetch_head` (`protocol.py:972-974`) is
  the only place the protocol knows the pull head ref.
- GitHub: `pull_request_from_github` (`src/repoach/forge/github.py:509-525`)
  maps `gh pr view` (`github.py:1425-1433`) and `gh pr list`
  (`github.py:2028-2037`), neither asks for `isCrossRepository`.
  `_head_ref_spec` (`github.py:861-864`) returns `refs/pull/<N>/head`,
  used by `fetch_head` (`github.py:2130-2140`). `merge` appends
  `--delete-branch` whenever asked (`github.py:1987-1991`).
- GitLab: `pull_request_from_gitlab` (`src/repoach/forge/gitlab.py:214-227`)
  ignores `source_project_id` / `target_project_id`; `fetch_head`
  (`gitlab.py:1264-1270`) fetches `refs/merge-requests/<iid>/head`.
- `LocalDiffForge.fetch_head` (`src/repoach/bench/local_forge.py:223-226`)
  returns the head commit already present.
- `_ls_remote_tip` (`src/repoach/review/auto_merge.py:610-643`) always
  runs `git ls-remote origin refs/heads/<head_ref>`; it backs
  `resolve_verified_head` (`auto_merge.py:646-711`), called by
  `evaluate_merge_gate` (`auto_merge.py:993`) and `run_auto_merge`
  (`auto_merge.py:1274`), and the pre-squash re-read (`auto_merge.py:1387`).
  `run_auto_merge` passes the configured `delete_branch` to
  `merge_change` (`auto_merge.py:1415-1421`). Both callers already hold
  the `PullRequest` (`auto_merge.py:965`, `:1174`).
- Recorded fixtures `tests/fixtures/forge/github/{pull_request,pull_request_not_found,pull_request_forbidden,open_pull_requests}.json`
  pin the exact `--json` argv, and a recorded answer keeps only
  `RECORDED_FIELDS` keys (`src/repoach/forge/fixture_reading.py:31`).

## Goals

- G1: `PullRequest.is_cross_repository: bool = False`. GitHub maps
  `bool(payload.get("isCrossRepository"))` and asks for the field in
  `gh pr view` and `gh pr list`; GitLab is `True` only when
  `source_project_id` and `target_project_id` are both ints and differ.
- G2: `Forge.head_ref_spec(number) -> str`: GitHub
  `refs/pull/<N>/head`, GitLab `refs/merge-requests/<N>/head`, the
  local bench its head commit. `fetch_head` reads the same value.
- G3: the fresh-head check (`review gate` and `run_auto_merge`) runs
  `git ls-remote origin refs/heads/<head_ref>` for a same-repository
  pull request (unchanged) and `git ls-remote origin
  <forge.head_ref_spec(N)>` for a fork, with the same fail-closed
  contract.
- G4: `run_auto_merge` never merges a fork. The fork goes through the
  same checks (base, state, ledger format, fresh head, CI, pure gate)
  and a refusal keeps its own outcome; when all are green the outcome is
  `SKIP_FORK_MANUAL_MERGE` (non-fatal, exit 5), recorded as an attempt,
  and the forge is asked neither a merge nor a branch deletion, whatever
  `merge_method` and `delete_branch` say. Why: before this spec every
  fork failed the fresh-head check, which was the only thing keeping
  untrusted code out of the automatic merge; with the head now
  verifiable, the refusal must be explicit, since workflow provenance
  and approval by run id are not built yet (NG1, NG3).
- G5: a same-repository pull request is merged as before: pre-squash
  re-read of `refs/heads/<head_ref>`, `--match-head-commit`, the
  configured `delete_branch`.

## Non-Goals

- NG1: no workflow change (`.github/**`).
- NG2: no `scripts/safe_merge.sh` change. It stays the manual path
  (`review gate`, then the maintainer's merge); its fork rules (no local
  execution, `--match-head-commit`, no `--delete-branch`) are a later slice.
- NG3: no change to which CI runs for a fork, nor to who may trigger it.
- NG4: GitLab's project ids are not added to `RECORDED_FIELDS`: they are
  repository ids the recorder synthesises (D9), so a recorded merge
  request reads as same-repository.

## Assumptions

- A1: `origin` advertises `refs/pull/<N>/head` (GitHub) and
  `refs/merge-requests/<N>/head` (GitLab) to `git ls-remote`.
- A2: `gh pr view|list --json isCrossRepository` returns a boolean.

## Interface

- `PullRequest.is_cross_repository: bool = False`.
- `Forge.head_ref_spec(self, number: int) -> str`.
- `resolve_verified_head(forge, pr_number, head_ref, *, cross_repository: bool = False, repo_root, attempts, delay_s, sleep) -> tuple[str | None, str]`.
- `_ls_remote_tip(forge, head_ref, *, pr_number: int, cross_repository: bool = False) -> tuple[str | None, str]`.
- `OUTCOME_SKIP_FORK_MANUAL_MERGE = "SKIP_FORK_MANUAL_MERGE"`, in `NON_FATAL_SKIP_OUTCOMES`.

Errors: none new; every failure stays a `(None, reason)` value.

## Behavior

### Nominal

- Same repository: `ls-remote origin refs/heads/<head_ref>`, compared
  with the API head, re-polled up to `attempts` times.
- Fork: `ls-remote origin <head_ref_spec(N)>`, the same comparison and
  re-poll. `review gate` reports the decision at that head.
  `run_auto_merge` (`repoach review merge`, the `auto_merge` jobs)
  decides at that head too, then stops at `SKIP_FORK_MANUAL_MERGE`
  instead of merging: no pre-squash re-read, no merge, no deletion.

### Edge cases

- Fork with an empty `head_ref` -> still resolved through the pull ref.
- GitLab payload with a missing or non-int project id -> `False`, so
  it is merged as a same-repository merge request (NG4).
- Fork refused by a gate -> that gate's outcome and reasons, not
  `SKIP_FORK_MANUAL_MERGE`.

### Failure scenarios

- Pull ref absent from `origin` -> `None`, reason names the ref
  (`pull head 'refs/pull/<N>/head' not found on origin`).
- Persistent mismatch -> `None`, reason carries `api=<12>` and
  `ls_remote=<12>`; nothing is merged.

## Architecture Impact

- Adds dependency: SP-FORK-GATE-HEAD-REF -> SP-UNIVERSAL-FORGE (protocol field and method on its forges).
- Adds dependency: SP-FORK-GATE-HEAD-REF -> SP-AUTOMERGE-FRESH-HEAD (extends its verified-head contract).
- Adds dependency: SP-FORK-GATE-HEAD-REF -> SP-PRECISION-MEASUREMENT (the bench forge implements the method).
- Adds dependency: SP-FORK-GATE-HEAD-REF -> SP-AUTO-MERGE-WAITS-FOR-CHECKS-NOT-ITSELF (its fixture forge echoes the new field).
- New / changed coupling, cycles, or shared state: none.

## Diagram

```mermaid
flowchart TD
    A[PullRequest.is_cross_repository] -->|False| B[ls-remote refs/heads/head_ref]
    A -->|True| C[ls-remote forge.head_ref_spec N]
    B --> D[compare with API head, fail closed]
    C --> D
    D -->|same repo, gates green| E[merge: match-head-commit, configured delete-branch]
    D -->|fork, gates green| F[SKIP_FORK_MANUAL_MERGE: no merge, no deletion]
```

## Acceptance Criteria

- [ ] AC1: a fork's head is read from the pull ref, converges on
  agreement, fails closed with both prefixes on mismatch and names the
  ref when absent:
  `tests/unit/test_automerge_fresh_head.py::test_verified_head_fork_uses_pull_head_ref`.
- [ ] AC2: a same-repository head still reads `refs/heads/<head_ref>`
  and is still merged with `--delete-branch` after the pre-squash re-read:
  `tests/unit/test_automerge_fresh_head.py::test_verified_head_same_repo_keeps_branch_ref`.
- [ ] AC3: a fork green on every gate is verified and decided at its
  pull head, ends `SKIP_FORK_MANUAL_MERGE` (exit 5) with a recorded
  attempt, and the forge receives no merge and no deletion:
  `tests/unit/test_automerge_fresh_head.py::test_run_auto_merge_green_fork_is_left_to_a_manual_merge`.
- [ ] AC4: GitHub asks for and maps `isCrossRepository`, and its head
  ref is `refs/pull/<N>/head`:
  `tests/unit/test_forge_recorded_github.py::test_pull_request_maps_is_cross_repository`,
  `tests/unit/test_forge_recorded_github.py::test_open_pull_requests_asks_for_is_cross_repository`,
  `tests/unit/test_forge_recorded_github.py::test_head_ref_spec_is_the_pull_head_ref`.
- [ ] AC5: GitLab maps differing int project ids to `True`, anything
  else to `False`, and its head ref is `refs/merge-requests/<N>/head`:
  `tests/unit/test_forge_gitlab.py::test_cross_repository_needs_two_differing_int_project_ids`,
  `tests/unit/test_forge_gitlab.py::test_head_ref_spec_is_the_merge_request_head_ref`.
- [ ] AC6: the recorded fixtures replay with the new argv and stay a
  fixed point of the redaction: `tests/unit/test_forge_conformance.py`,
  `tests/unit/test_forge_recording_redaction.py`.
- [ ] AC7: `repoach arch check --base origin/develop` passes.
- [ ] AC8: the pull number is a required argument of the head read, so a
  fork can never be read at `refs/pull/0/head`:
  `tests/unit/test_automerge_fresh_head.py::test_ls_remote_tip_requires_the_pull_number`.

- [ ] AC9: a fork a gate refuses keeps that gate's outcome, and
  `review gate` judges a fork at its pull head:
  `tests/unit/test_automerge_fresh_head.py::test_run_auto_merge_fork_with_a_refused_gate_keeps_the_gate_outcome`,
  `tests/unit/test_automerge_fresh_head.py::test_run_auto_merge_fork_with_a_stale_pull_head_is_refused_as_stale`,
  `tests/unit/test_automerge_fresh_head.py::test_evaluate_merge_gate_fork_reads_pull_head_ref`.

## Open Questions

None.
