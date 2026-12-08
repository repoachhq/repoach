---
id: SP-SAFE-MERGE-NAMES-AN-ALREADY-MERGED-PR
title: safe_merge tells a PR merged by someone else from a merge-ready PR and from a stale head
version: 0.4
status: approved
author: agent
created: 2026-12-08
updated: 2026-12-08

owns:
  code: [src/repoach/review/safe_merge_verdict.py, tests/unit/test_safe_merge_verdict.py, tests/unit/test_safe_merge_already_merged.py]
  resources: []

depends_on: [SP-UNIVERSAL-FORGE, SP-LEDGER-FORMAT-IS-VERSIONED, SP-REVIEW-PERSIST-RECORDED-AT]
provides_to: []

constraints: {}
---

# safe_merge names an already-merged PR

## Intent

When the Auto-merge lane (or anyone) merges a pull request while
`scripts/safe_merge.sh` runs on it, the script says so, in one line
naming who merged it and at which commit, and exits 0 without trying to
merge. A PR closed without merge while the script runs is refused by
name before `gh pr merge`. It no longer prints "pure gate satisfied — merge-ready" with
facts it never read, and no longer refuses on a "stale head" whose only
cause is the deleted branch of a merged PR. A real stale head, a real
refusal and a gate it cannot evaluate keep failing closed.

## Context

Measured 2026-12-08 at `74eb8a0` (`origin/develop`). Trigger: issue
#396, a `safe_merge` run raced by `app/repoach-merge`.

| # | Fact (at `74eb8a0`) | Where |
|---|---|---|
| F1 | `repoach review gate` exits 0 both when the gate is satisfied (`merge` true) and when the PR is already merged (`outcome` `ALREADY_MERGED`, `merge` false): the merged case returns before the `merge` check | `src/repoach/cli/review_cmds.py:1374-1377`, docstring `:1204-1207` |
| F2 | A merged PR short-circuits the gate with `outcome_tag = ALREADY_MERGED`, its reason as the only entry of `reasons`, and `_unknown_facts()` | `src/repoach/review/auto_merge.py:954-963` |
| F3 | `_unknown_facts()` sets `ci_green`, `spec_covered`, `review_complete` to `False` and the `*_known` flags to `False`; the gate JSON prints them as `false`. The stale-head and ledger-skew short-circuits use it too | `src/repoach/review/auto_merge.py:583-593`, `:965-1004`; JSON keys `src/repoach/cli/review_cmds.py:1340-1350` |
| F4 | Step 5 treats any exit 0 as "pure gate satisfied — merge-ready" and prints `facts` as they come | `scripts/safe_merge.sh:202-207` |
| F5 | Step 6 refuses when `git ls-remote` returns no tip for the head branch, which is what a merged PR whose branch was deleted returns: "stale head detected — refusing to merge", exit 1 | `scripts/safe_merge.sh:244-254` |
| F6 | The PR state is read once, in step 1; nothing re-reads it before `gh pr merge` | `scripts/safe_merge.sh:141-147`, `:257-262` |
| F7 | The only shell-level harness of the script stubs `gh`, `git`, `repoach` and `ci_local.sh` on `PATH`; its fake gate payload carries neither `merge` nor `outcome` | `tests/unit/test_safe_merge_skip_review_warns.py:46-117` |
| F8 | The fresh-head guard test pins the order gate → `ls-remote` → `gh pr merge` and forbids the override prompt between the guard and the merge | `tests/unit/test_automerge_fresh_head.py:257-280` |

## Decisions

- D1. **The decision lives in Python.** `repoach.review.safe_merge_verdict`
  reads the gate's stdout and exit code (subcommand `gate`) or the PR
  state JSON (subcommand `pr-state`) on stdin and prints one verdict
  word on its first line, then the lines the script shows. The script
  only dispatches on the word. Reason: the JSON reading and the
  fail-closed rules get unit tests; the shell keeps no inline Python.
  The `already-merged` gate verdict has a fixed layout the script
  reads by position: the word, exactly one message line (the reason's
  whitespace and newline runs collapsed to one space), then the facts
  line (`json.dumps`, one line). A helper that cannot run (non-zero
  exit) at step 5 refuses: `could not read the pure gate verdict —
  refusing to merge`, exit 1, before any retry.
- D2. **Gate verdicts.** `merge-ready` only for exit 0 with `merge: true`.
  `already-merged` for exit 0 with `outcome == ALREADY_MERGED`; its line
  is `PR #<N> already merged (<reasons[0]>)`, which the script prints
  only when the D3 re-read does not name the actor and commit. `refused` for exit 5
  (with the `reasons`, or the raw output when it does not decode);
  the operator may still type `merge` at the emergency prompt, which
  continues to steps 6 and 7 (their guards still apply).
  `unevaluable` for everything else, an exit 0 that is not `merge: true`
  included: the script retries it like exit 1, then exits 1.
- D3. **Already merged at step 5.** The script re-reads
  `gh pr view --json state,mergedAt,mergeCommit,mergedBy` through the
  same helper as D4. `MERGED` prints the D4 line
  (`PR #<N> already merged by <login> at <sha7>`); any other answer, an
  unreadable state included, prints the D2 gate line instead and still
  exits 0: the gate already proved the PR merged, and the re-read only
  adds the actor and commit. Then the facts line, steps 6 and 7
  skipped, the original branch restored, exit 0. No `gh pr merge` call.
- D4. **Already merged at step 6.** When the remote head is empty or
  differs from the API head, the script re-reads
  `gh pr view --json state,mergedAt,mergeCommit,mergedBy`. `MERGED`
  prints `PR #<N> already merged by <login> at <sha7>` and exits 0.
  Anything else, an unreadable state or a crash of the helper itself
  included, keeps the existing refusal, still without override.
- D5. **Already merged before step 7.** The script re-reads the same
  state just before composing the squash body. `MERGED` prints the D4
  line and exits 0 without calling `gh pr merge`. A state that cannot
  be read, or a crash of the helper itself, refuses (`could not re-read
  the state of PR #<N> — refusing to merge`, exit 1): the merge is never
  attempted on an unread state. Steps 5, 6 and 7 all guard the helper
  call (`|| state_verdict=""`), so a crash under `set -e` lands in the
  step's named branch instead of exiting silently.
  `CLOSED` refuses by name (`PR #<N> was closed without merge`, exit 1)
  instead of leaving the refusal to `gh pr merge` (D8).
- D6. **Unknown is printed as unknown.** For the gate's three
  short-circuit outcomes (`ALREADY_MERGED`, `SKIP_STALE_HEAD`,
  `SKIP_LEDGER_SKEW`, F2-F3), every fact is printed `unknown`. For an
  evaluated outcome, a fact whose `*_known` / `threads_read` flag is
  false is printed `unknown` (`spec_covered` ← `spec_coverage_known`,
  `review_complete` ← `review_integrity_known`, `unresolved_threads` ←
  `threads_read`). Reason for not blanking every `SKIP_*`: the CI
  outcomes (`SKIP_CI_RED`, …) come from an evaluated gate whose facts
  are real. The set is `UNEVALUATED_OUTCOMES`, defined once in
  `src/repoach/review/auto_merge.py` beside `_unknown_facts()` and
  imported by the helper, so a new short-circuit joins it where it is
  written.
- D7. **Missing actor or commit.** A `MERGED` state without `mergedBy`
  or `mergeCommit` prints `unknown` in its place; the state alone
  decides.
- D8. **Closed without merge.** The PR-state verdict names `CLOSED` as
  its own word, `closed`. Only step 7 acts on it (D5); at step 6 a
  closed PR keeps the stale-head refusal (D4), which exits 1 as well.

## Goals

- G1: a PR merged by someone else during the run ends with exit 0, one
  "already merged" line, and no `gh pr merge` call (D3, D4, D5).
- G2: "pure gate satisfied — merge-ready" is printed only for `merge: true` (D2).
- G3: a real stale head still refuses with exit 1 (D4).
- G4: no fact is printed `false` when it was not read (D6).
- G5: a PR closed without merge is never handed to `gh pr merge` (D8).

## Non-Goals

- NG1: no change to `repoach review gate`'s exit codes or JSON (F1 stays;
  the consumer reads `outcome`).
- NG2: no change to the `rp-merge` wrapper, which lives outside the repository.
- NG3: no override on the stale-head path (SP-AUTOMERGE-FRESH-HEAD G6).

## Interface

```python
# src/repoach/review/safe_merge_verdict.py
VerdictWord = Literal["merge-ready", "already-merged", "refused", "unevaluable"]
StateWord = Literal["already-merged", "closed", "not-merged", "unevaluable"]

class SafeMergeVerdict(BaseModel):
    word: VerdictWord | StateWord
    lines: list[str]
    def render(self) -> str: ...

def gate_verdict(stdout: str, rc: int, *, pr_number: int) -> SafeMergeVerdict: ...
def facts_line(payload: Mapping[str, object]) -> str: ...
def pr_state_verdict(stdout: str, *, pr_number: int) -> SafeMergeVerdict: ...
def main(argv: Sequence[str] | None = None) -> int: ...
```

CLI: `python -m repoach.review.safe_merge_verdict gate --pr <N> --rc <rc>`
and `python -m repoach.review.safe_merge_verdict pr-state --pr <N>`,
input on stdin, verdict word on the first stdout line, exit 0.

## Behavior

### Nominal

Issue #396: `app/repoach-merge` merges PR #N while `safe_merge` runs
step 4. Step 5's gate answers exit 0 with `outcome: ALREADY_MERGED`; the
script re-reads the PR state and prints `PR #N already merged by
app/repoach-merge at <sha7>` with `facts` all `unknown`, and exits 0.

### Edge cases

- The merge lands between steps 5 and 6: the branch is gone, the
  re-read says `MERGED` → `PR #N already merged by <login> at <sha7>`,
  exit 0 (D4).
- The merge lands between steps 6 and 7: the pre-merge re-read says
  `MERGED` → same line, exit 0, no `gh pr merge` (D5).
- The gate answers `ALREADY_MERGED` and the state re-read fails →
  `PR #N already merged (ALREADY_MERGED: #N is already merged into
  'develop')`, exit 0 (D3).
- The gate exits 0 with `merge: false` and another outcome → retried
  as could-not-evaluate, then exit 1 (D2).
- The gate answers `ALREADY_MERGED` and the `pr-state` helper crashes →
  the gate reason line, exit 0 (D3, D5).
- The gate's reason spans several lines → printed as one line, then
  the facts line (D1).

### Failure scenarios

- Heads differ and the PR is open → "stale head detected", exit 1 (D4).
- Heads differ and the re-read fails → the same refusal (D4).
- Heads differ and the helper crashes → the same refusal (D4).
- The branch is gone and the PR reads `CLOSED` → the same refusal (D8).
- The `gate` helper itself crashes → `could not read the pure gate
  verdict`, exit 1, no retry, no `gh pr merge` (D1).
- The pre-merge re-read fails, or the helper crashes → refusal, exit 1 (D5).
- The gate refuses (exit 5) and stdin is closed → reasons printed, no
  override, non-zero exit, no `gh pr merge` (D2).
- The pre-merge re-read says `CLOSED` → `PR #N was closed without
  merge`, exit 1, no `gh pr merge` (D5, D8).

## Architecture Impact

- New module `src/repoach/review/safe_merge_verdict.py`; it imports the
  outcome constants and `UNEVALUATED_OUTCOMES` of
  `src/repoach/review/auto_merge.py` so the words the gate prints and
  the words it reads are one. `auto_merge.py` gains `UNEVALUATED_OUTCOMES`
  (D6). `auto_merge.py` has no governed owner (the spec registry's
  `owner_of` answers none at `5e0ab5a`), so there is no spec to name in
  `depends_on` for it; the dependency is recorded here, and AC13 pins it.
- `depends_on` names the specs owning what AC13's test drives the real
  gate with: the GitLab forge and its command runner
  (SP-UNIVERSAL-FORGE), the ledger stamp (SP-LEDGER-FORMAT-IS-VERSIONED)
  and the review schema (SP-REVIEW-PERSIST-RECORDED-AT).
- Amends SP-VERDICT-FLIP (10a) (`docs/specs/2026-06-16_SP-VERDICT-FLIP-10A_report-from-ledger-and-safe-merge-rebranch.md`):
  step 5 no longer reads "exit 0 → merge-ready"; exit 0 is
  merge-ready only with `merge: true` (D2).
- Amends SP-AUTOMERGE-FRESH-HEAD G6: the stale-head refusal is preceded
  by a re-read of the PR state; a merged PR exits 0 (D4). The order
  gate → `ls-remote` → `gh pr merge` and the absence of an override on
  that path are kept (F8).
- Amends SP-SAFE-MERGE-SKIP-WARN (fixtures only): its fake gate payload
  carries `merge: true` and `outcome`, and its fake `gh` answers the
  state re-read with an open PR, so its tests keep reaching the merge.
- Reads, without changing, the SP-GATE-MERGED-MR-NAMED-REASON contract
  (`outcome` `ALREADY_MERGED`, reason in `reasons`).

## Acceptance Criteria

- [x] AC1 (D2, D6): the gate verdict over a satisfied payload, an
  `ALREADY_MERGED` payload, a refused exit-5 payload, a `SKIP_STALE_HEAD`
  payload, garbage JSON and `merge: false` with exit 0; facts printed
  `unknown` when not read —
  `pytest -q tests/unit/test_safe_merge_verdict.py`.
- [x] AC2 (D4, D7, D8): the PR-state verdict over `MERGED`, `OPEN`,
  `CLOSED`, a `MERGED` state without actor or commit, and garbage —
  `pytest -q tests/unit/test_safe_merge_verdict.py -k pr_state`.
- [x] AC3 (G1, D3): the gate answers `ALREADY_MERGED` and the re-read
  reads `MERGED` → exit 0, `already merged by <login> at <sha7>`, facts
  `unknown`, no `gh pr merge`, no "merge-ready", no "stale head", the
  original branch checked out last —
  `pytest -q tests/unit/test_safe_merge_already_merged.py::test_gate_already_merged_exits_zero_without_merging`.
- [x] AC4 (G1, D4): the branch is gone at step 6 and the PR reads
  `MERGED` → exit 0 with `already merged by <login> at <sha7>`, no
  `gh pr merge`, the original branch checked out last —
  `pytest -q tests/unit/test_safe_merge_already_merged.py::test_merged_during_run_exits_zero_without_merging`.
- [x] AC5 (G1, D5): heads agree, the pre-merge re-read reads `MERGED` →
  exit 0, no `gh pr merge`, the original branch checked out last —
  `pytest -q tests/unit/test_safe_merge_already_merged.py::test_merged_just_before_the_merge_exits_zero_without_merging`.
- [x] AC6 (G3, D4): heads differ and the PR is open → exit 1, "stale
  head detected", no `gh pr merge` —
  `pytest -q tests/unit/test_safe_merge_already_merged.py::test_truly_stale_head_still_refuses`.
- [x] AC7 (G2): a satisfied gate on an open PR merges —
  `pytest -q tests/unit/test_safe_merge_already_merged.py::test_satisfied_gate_merges`.
- [x] AC8 (D2): exit 0 with `merge: false` and outcome `SKIP_CI_RED` →
  retried, then exit 1, no "merge-ready", no `gh pr merge` —
  `pytest -q tests/unit/test_safe_merge_already_merged.py::test_exit_zero_without_merge_true_fails_closed`.
- [x] AC9 (D5): the pre-merge re-read fails → exit 1, no `gh pr merge` —
  `pytest -q tests/unit/test_safe_merge_already_merged.py::test_unreadable_state_before_the_merge_refuses`.
- [x] AC10 (F7, F8): the existing harnesses stay green —
  `pytest -q tests/unit/test_safe_merge_skip_review_warns.py tests/unit/test_automerge_fresh_head.py::test_safe_merge_script_contains_fresh_head_guard`.
- [x] AC11 (D3): the gate answers `ALREADY_MERGED` and the re-read
  fails → exit 0 with the gate reason line, no `gh pr merge`, the
  original branch checked out last —
  `pytest -q tests/unit/test_safe_merge_already_merged.py::test_gate_already_merged_with_unreadable_state_names_the_gate_reason`.
- [x] AC12 (G5, D8): heads agree, the pre-merge re-read reads `CLOSED`
  → exit 1, `PR #<N> was closed without merge`, no `gh pr merge` —
  `pytest -q tests/unit/test_safe_merge_already_merged.py::test_closed_without_merge_before_the_merge_refuses`.
- [x] AC13 (D6): each outcome of `UNEVALUATED_OUTCOMES` is what
  `evaluate_merge_gate` answers on a real short-circuit (merged MR,
  deleted branch of an open MR, ledger format newer than the reader),
  with facts equal to `_unknown_facts()`; the set holds exactly those
  three —
  `pytest -q tests/unit/test_safe_merge_verdict.py -k unevaluated_outcome`.
- [x] AC14 (D4): heads differ and the re-read fails → exit 1, "stale
  head detected", no `gh pr merge` —
  `pytest -q tests/unit/test_safe_merge_already_merged.py::test_stale_head_with_unreadable_state_still_refuses`.
- [x] AC15 (D4, D5): the `pr-state` helper crashes at step 6 (heads
  differ) or step 7 (heads agree) → exit 1 with that step's named
  refusal, no `gh pr merge`, the original branch checked out last —
  `pytest -q tests/unit/test_safe_merge_already_merged.py::test_state_helper_crash_lands_in_the_named_refusal`.
- [x] AC16 (D2): the gate exits 5 and stdin is closed → non-zero exit,
  "pure gate refused the merge" and each reason printed, no override,
  no `gh pr merge` —
  `pytest -q tests/unit/test_safe_merge_already_merged.py::test_refused_gate_lists_reasons_and_aborts_on_eof`.
- [x] AC17 (D1): an `ALREADY_MERGED` payload whose reason holds
  newlines and tab/space runs renders exactly three lines: the word,
  the reason on one line, the facts line —
  `pytest -q tests/unit/test_safe_merge_verdict.py::test_already_merged_multi_line_reason_keeps_the_fixed_layout`.
- [x] AC18 (D1, D3): the script, given that payload and an unreadable
  state, prints the reason on one line followed only by the facts line,
  exit 0, no `gh pr merge` —
  `pytest -q tests/unit/test_safe_merge_already_merged.py::test_gate_already_merged_multi_line_reason_prints_one_line_then_facts`.
- [x] AC19 (D1): the `gate` helper crashes → exit 1, "could not read
  the pure gate verdict", one gate run, no `gh pr merge`, the original
  branch checked out last —
  `pytest -q tests/unit/test_safe_merge_already_merged.py::test_gate_helper_crash_refuses_without_merging`.
- [x] AC20 (D3, D5): the gate answers `ALREADY_MERGED` and the
  `pr-state` helper crashes → exit 0 with the gate reason line, no
  `gh pr merge`, the original branch checked out last —
  `pytest -q tests/unit/test_safe_merge_already_merged.py::test_gate_already_merged_with_state_helper_crash_names_the_gate_reason`.
- [x] AC21 (D4, D8): the branch is gone and the PR reads `CLOSED` →
  exit 1, "stale head detected", no `gh pr merge` —
  `pytest -q tests/unit/test_safe_merge_already_merged.py::test_closed_pr_with_stale_head_refuses_as_stale`.
- [x] AC22 (D2): the gate exits 5 and the operator types `merge` →
  "Override accepted", steps 6 and 7 run, the PR is merged —
  `pytest -q tests/unit/test_safe_merge_already_merged.py::test_refused_gate_override_typed_merge_reaches_the_guarded_merge`.

## History

- 0.1 (2026-12-08): approved (owner pre-approved the backlog item,
  issue #396).
- 0.2 (2026-12-08): owner-ordered verifier follow-ups — step 5 names the
  actor and commit (D3), a closed PR is refused by name (D8, AC11-AC12),
  `word` typed as the code types it.
- 0.3 (2026-12-08): PR #418 review round — steps 6 and 7 guard the
  helper call like step 5 (D4, D5), `UNEVALUATED_OUTCOMES` moves to
  `auto_merge.py` (D6), AC13-AC16.
- 0.4 (2026-12-08): PR #418 review round 4 — the `already-merged`
  layout is fixed and the reason collapsed to one line (D1); every
  branch of the step 5-7 dispatch has a test (AC17-AC22).
