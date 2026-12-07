---
id: SP-REVIEW-NO-REPOST-REFUTED
title: A finding's thread is posted once per head; a replay or a fresh run at that head never posts it again, resolved or not
version: 0.2
status: draft
author: agent
created: 2026-12-07
updated: 2026-12-07

owns:
  code: [tests/integration/test_no_repost_at_same_head.py]
  resources: []

depends_on: [SP-FINDING-THREAD-IDS, SP-FINDINGS-BRIDGE-DOCFIX, SP-ORCH-DOCSTRING, SP-OPEN-THREADS-BLOCK-THE-MERGE, SP-UNIVERSAL-FORGE, SP-RETRY-BACKOFF-DEDUP]
provides_to: []

constraints: {}
---

# A finding's thread is posted once per head

## Intent

At an unchanged head, a review run (a cached replay or a fresh run)
never opens a thread for a finding that already has a thread on the
pull request at that head, whether that thread is open or resolved. A
thread a maintainer resolved stays resolved, and the open-thread count
the merge gate reads does not move. The held-back post is visible in
the run's output.

## Context

Measured 2026-12-07 on `48ee56c` (base of this branch, `origin/develop`
`4a0f8ac` plus the 0.1 draft). Trigger: PR #389, head `46fc2dc`.

- R1 (operator reproduction, PR #389, not re-measured here): review run
  `206b998d81db` at `46fc2dc` posted threads `PRRT_kwDOTKBh0c7A17c4`
  (`tests/unit/test_job_proxy_provider_env.py:306`, tester/minor) and
  `PRRT_kwDOTKBh0c7A17kV` (`scripts/job_proxy.sh:32`, scribe/minor) at
  20:12Z; a maintainer replied and resolved both at ~20:15Z; `rp-merge
  389` at 20:16Z printed `review: cached at 46fc2dc … findings: 0 new, 4
  already recorded`, made 0 model calls, and posted the same two
  threads again (`PRRT_kwDOTKBh0c7A2C4h`, `PRRT_kwDOTKBh0c7A2DAB`,
  identical bodies). The gate then refused on `2 unresolved review
  thread(s)`, and every rerun repeated it.

| # | Fact (at `48ee56c`) | Where |
|---|---|---|
| F1 | A posting replay posts the stored outcomes through `_publish_all` | `src/repoach/review/orchestrator.py:1380-1381`, `:1442-1449` |
| F2 | `_publish_all` keeps every comment that opens a thread and posts it; it reads neither `finding_posts` nor the forge before building the drafts. This is the root cause | `orchestrator.py:1860-1872` |
| F3 | Every posted thread-opening comment of a recorded finding already gets a `finding_posts` row with its head, comment id and thread id, in the step that posts it | `src/repoach/review/finding_post_record.py:104-185` (`record_posted_comments`), SP-FINDING-THREAD-IDS |
| F4 | The comment-to-finding join is `posted_finding_id`: same head, same `finding_fingerprint`, the reviewer's own row first | `finding_post_record.py:36-64` |
| F5 | A fresh run writes its findings before posting, so a fresh run at a head with a recorded thread joins its comment to the same row | `orchestrator.py:997` (record) before `:1194` (post) |
| F6 | A digest row (`provenance = digest`) opens no thread: `FindingPost.is_root` is false for it | `src/repoach/review/finding_posts.py:134-148` |
| F7 | `forge.Comment` carries no commit sha, so the forge's own comments cannot say at which head a thread was opened; the ledger can (F3) | `src/repoach/forge/protocol.py:512-539` |

## Decisions (0.2, 2026-12-07)

- D1. **Already threaded.** A thread-opening comment `c` of reviewer `L`
  about to be posted at head `H` is held back when its finding
  `posted_finding_id(rows at H, c, role=L)` (F4) has a `finding_posts`
  row with `head_sha == H` that `is_root` (F6). The thread's resolution
  does not matter: open or resolved, it is on the pull request.
- D2. **Head-scoped.** A row at another head holds nothing back: a new
  head posts the finding again, as today (cross-head rules are NG1).
- D3. **Both paths.** The rule runs in `_publish_all`, which a fresh
  posting run and a posting replay both go through (F1, F5); a dry run
  posts nothing and is unchanged.
- D4. **Ledger unreadable.** The comment is posted as today and the run
  prints `repost check unreadable for <role>: <ExceptionName>` and logs
  `review_team.repost_check_failed`. Holding back on no evidence would
  hide a finding at a new head; the duplicate it allows is named.
- D5. **Audit trail.** Each held-back comment logs
  `review_team.repost_skipped`, is listed in the `review pr` JSON under
  `repost_skipped` (`role`, `file`, `line`, `finding_id`, `comment_id`,
  `thread_id`, `head_sha`), and prints `repost skipped: <role>
  <file>:<line> = #<finding_id>, thread <comment_id> already at <sha7>`
  on stderr. No finding status moves; no forge write is made for it.

## Goals

- G1: a replay at `H` posts no thread for a finding with a root post at `H` (D1, D3).
- G2: a fresh posting run at `H` does the same (D3).
- G3: every held-back comment is in the JSON, the stderr lines and the log (D5).
- G4: a thread resolved by a maintainer stays resolved: the run makes no write on it and the open-thread count is unchanged.
- G5: a new head whose code changed posts the finding again (D2).

## Non-Goals

- NG1: no cross-head suppression. Matching a reworded claim
  (`similarity ≥ 0.85`) or a later head whose cited region is unchanged
  (0.1 D2, D4) is left to a future spec, after
  SP-REVIEW-SETTLED-STAYS-SETTLED lands `cited_region_changed`.
- NG2: no maintainer-refutation semantics: who closed the thread and
  whether a maintainer replied (0.1 D1) do not matter here; the rule is
  "already on the PR at this head".
- NG3: no dedupe of the reviewer's verdict review body or of the
  archive comment (SP-POSTING-REPLAY-DEDUPES G2, G5, still draft).
- NG4: no status change: a resolved thread still settles no finding
  (SP-FINDING-THREAD-IDS D2).
- NG5: bot identity separation (0.1 NG1) stays a separate spec.

## Assumptions

- A1: the posting run reads the ledger that recorded the thread's
  `finding_posts` row (local `rp-merge` after a local run, or the CI
  ledger, SP-CI-LEDGER-PERSISTS). A thread recorded only in another
  ledger is not seen and the comment is posted (Open Questions Q1).
- A2: SP-FINDING-THREAD-IDS records the row in the posting step (F3),
  so a thread posted by this code is always recorded.

## Interface

```python
# src/repoach/review/finding_post_record.py
@dataclass(frozen=True)
class RepostSkip:
    role: str; file: str; line: int; finding_id: int
    comment_id: str; thread_id: str | None; head_sha: str
    def as_json(self) -> dict[str, object]: ...
    def line_text(self) -> str: ...

def split_already_threaded(
    db_path: Path, *, pr_number: int, role: BotRole, head_sha: str,
    comments: Sequence[ReviewComment],
) -> tuple[list[ReviewComment], list[RepostSkip]]: ...

# src/repoach/review/orchestrator.py (changed)
TeamOutcome.repost_skipped: list[dict[str, object]]
TeamOutcome.repost_lines: list[str]
ReviewTeamOrchestrator._hold_back_reposts(...)   # called per outcome in _publish_all
```

Outputs: JSON `repost_skipped`; stderr `repost skipped: …` /
`repost check unreadable for …`; log events `review_team.repost_skipped`,
`review_team.repost_check_failed`.

Errors: none raised; `SQLAlchemyError` from the ledger read is D4.

## Behavior

### Nominal

PR #389 at `H = 46fc2dc`: the first posting run posts the tester's
thread on `tests/unit/test_job_proxy_provider_env.py:306` and records
its root post at `H`. A maintainer answers and resolves it. `rp-merge
389` replays the run at `H`: `_publish_all` joins the stored comment to
the same finding, finds its root post at `H`, holds it back and prints
`repost skipped: tester tests/unit/test_job_proxy_provider_env.py:306 =
#<id>, thread <comment> already at 46fc2dc`. No thread is opened; the
gate reads 0 unresolved threads for it.

### Edge cases

- The thread is still open → held back too; the count stays 1.
- A digest row for the finding at `H` → not a thread, the comment is posted.
- A root post at an older head only → posted at `H` (D2).
- The comment joins no finding (off the diff, F4) → posted as today.
- `head_sha` unknown (per-comment fallback path) → nothing held back.

### Failure scenarios

- The ledger read fails → posted as today, the failure is named (D4).

## Architecture Impact

- Adds dependency: SP-REVIEW-NO-REPOST-REFUTED -> SP-FINDING-THREAD-IDS (`finding_posts`, `posted_finding_id`; the new helper lives in its `finding_post_record.py`).
- Adds dependency: -> SP-FINDINGS-BRIDGE-DOCFIX (`finding_fingerprint` through `posted_finding_id`).
- Adds dependency: -> SP-ORCH-DOCSTRING (`_publish_all`, `TeamOutcome`).
- Adds dependency: -> SP-OPEN-THREADS-BLOCK-THE-MERGE (the test reads `review_threads.unresolved`).
- Adds dependency: -> SP-UNIVERSAL-FORGE (the test drives `GitHubForge`).
- Adds dependency: -> SP-RETRY-BACKOFF-DEDUP (owner of `review/reviewer.py`; the test builds `ReviewerOutcome` / `ReviewComment`).
- No new table, column or enum value: `LEDGER_FORMAT` unchanged.
- Amends nothing in SP-REVIEW-SETTLED-STAYS-SETTLED (0.1's NG1 narrowing is withdrawn with 0.1 D1-D8).

## Diagram

```mermaid
flowchart TD
    C[thread-opening comment at H] --> J{joins a finding at H?}
    J -->|no| P[posted as today]
    J -->|yes| R{finding has a root post at H?}
    R -->|no| P
    R -->|yes, open or resolved| S[held back: JSON, stderr, log; no write]
```

## Acceptance Criteria

- [x] AC1 (G1, G3, G4): PR #389's sequence — post at `H`, maintainer
  replies and resolves, posting replay at `H` → no new root comment,
  the thread stays resolved, `review_threads.unresolved == 0`,
  `repost_skipped` and the stderr line name it —
  `pytest -q tests/integration/test_no_repost_at_same_head.py::test_a_replay_at_the_same_head_does_not_repost_a_thread_a_maintainer_resolved`.
- [x] AC2 (G1): an unresolved thread at `H` is not duplicated by a
  replay at `H`; unresolved stays 1 —
  `pytest -q tests/integration/test_no_repost_at_same_head.py::test_a_replay_at_the_same_head_does_not_duplicate_an_open_thread`.
- [x] AC3 (G5, D2): a new head whose code changed posts the finding
  again; `repost_skipped` is empty —
  `pytest -q tests/integration/test_no_repost_at_same_head.py::test_a_new_head_whose_code_changed_posts_the_finding_again`.
- [x] AC4 (D1, D2): root post at `H` holds back; a post at another head
  or a digest row does not —
  `pytest -q tests/unit/test_finding_posts.py -k "holds_the_comment_back or holds_nothing_back"`.
- [x] AC5 (D5): the documented `review pr` JSON carries `repost_skipped` —
  `pytest -q tests/unit/test_review_ci_mode.py::test_review_pr_json_payload_matches_documented_schema`.
- [x] AC6 (G2, D3): a forced fresh posting run at `H` (`--force`, the
  reviewers called again) holds the comment back the same way —
  `pytest -q tests/integration/test_no_repost_at_same_head.py::test_a_forced_fresh_run_at_the_same_head_does_not_repost_a_resolved_thread`.

## Open Questions

- Q1 (from 0.1 Q4, still not groundable from the worktree): on #389,
  did the reposting `rp-merge` read the ledger that recorded the first
  posts? The cached replay was served from that local ledger
  (`cached at 46fc2dc`), which supports A1, but its `finding_posts`
  rows were not read for this revision. If the first posts were written
  to another ledger, this rule sees nothing and only a forge-side read
  (which F7 makes head-blind) could.

## History

- 0.1 (2026-12-07, commit `48ee56c`): "a finding a maintainer refuted is
  not reposted at the same head, nor at a later head whose cited code is
  unchanged" — maintainer-refutation evidence (owner `/resolve`, or a
  maintainer reply plus closure), fuzzy match by `similarity ≥ 0.85` and
  a ±3-line cited region, a later-head rule on
  `cited_region_changed`, `finding_events` audit, new module
  `repost_guard.py`. Narrowed in 0.2 to the same-head rule the #389
  reproduction needs; the fuzzy and cross-head parts are NG1, the
  refutation semantics NG2.
- 0.2 (2026-12-07): same-head, any-resolution rule on the
  `finding_posts` ledger; implemented with this revision.
