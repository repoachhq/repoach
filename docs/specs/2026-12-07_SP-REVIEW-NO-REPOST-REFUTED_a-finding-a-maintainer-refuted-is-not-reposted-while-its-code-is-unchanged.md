---
id: SP-REVIEW-NO-REPOST-REFUTED
title: A later run at the same head does not repost a finding whose thread is open or was resolved by the bot or a maintainer
version: 0.7
status: approved
author: agent
created: 2026-12-07
updated: 2026-12-08

owns:
  code: [tests/integration/test_no_repost_at_same_head.py]
  resources: []

depends_on: [SP-FINDING-THREAD-IDS, SP-FINDINGS-BRIDGE-DOCFIX, SP-ORCH-DOCSTRING, SP-OPEN-THREADS-BLOCK-THE-MERGE, SP-UNIVERSAL-FORGE, SP-RETRY-BACKOFF-DEDUP]
provides_to: []

constraints: {}
---

# A later run at the same head does not repost a held thread

## Intent

At an unchanged head, a review run (a cached replay or a fresh run)
does not open a thread for a finding that an earlier run already
threaded at that head, while that thread is open or after the bot or a
maintainer resolved it. A thread a maintainer resolved stays resolved,
and the open-thread count the merge gate reads does not move. A thread
resolved by anyone else holds nothing back: the finding is posted
again, as before, and named. The filter works across runs at one head;
two reviewers raising the same finding inside one run are out of scope
(NG6). Every held-back or released post is visible in the run's output.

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
| F8 | `detect_closed_threads` counts a resolved thread only when its resolver is the bot or a maintainer (`_resolver_counts`); a resolution by anyone else is reported and not recorded, and an unreadable permission records nothing | `src/repoach/review/finding_post_threads.py:262-342` (at `3d68e04`) |
| F9 (0.6) | F3 does not hold on GitHub for a batched review. `GitHubForge.post_review` read the created comments from `GET pulls/<N>/reviews/<id>/comments`, which omits the `line` key (measured 2026-12-08 on PR #408, review `6229854271`, comment `4832228022`: `position` 130, no `line` nor `original_line` key); `pair_posted` matches on path and line, so it paired nothing and `record_posted_comments` wrote no row. In the local ledger, every `provenance = posted` row (14, PRs #286-#331) has `review_id` null (the per-comment path); PR #408's findings 309, 311 and 312 have no row, and the merge gate's replays at `d5cb918` posted the same three threads four times (21:22Z, 21:38Z, 22:09Z, 22:13Z) with `"finding_posts": 0` | `src/repoach/forge/github.py:1060-1094`, `:1615` (at `f95b626`); `src/repoach/review/finding_post_record.py:96-104` |
| F10 (0.7) | Both backfill writers store the finding's `head_sha` as the row's head, not the head the thread was opened at: the forge `Comment` they match on carries no commit (F7). `split_already_threaded` keeps every root at the run's head whatever its provenance, so an older thread linked to a finding at `H` holds the comment back at `H` although `H` is a new head for that thread (issue #409) | `src/repoach/review/finding_post_threads.py:184`, `src/repoach/review/thread_context.py:560`, `src/repoach/review/finding_post_record.py:253-255` (at `6c26609`) |

## Decisions (0.3, 2026-12-07)

- D1. **Already threaded.** A thread-opening comment `c` of reviewer `L`
  about to be posted at head `H` is a hold-back candidate when its
  finding `posted_finding_id(rows at H, c, role=L)` (F4) has a
  `finding_posts` row with `head_sha == H` that `is_root` (F6). It is
  held back when that row's thread holds (D6).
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
- D6. **Who resolved it.** The forge threads are read once per run
  (`RepostThreadCheck`), on the first candidate. A candidate's thread
  holds when it is open, or resolved by the bot or a maintainer, the
  same rule as `detect_closed_threads` "counted" (F8). Anything else
  releases the comment: it is posted as before, logs
  `review_team.repost_released` and prints `repost released: <role>
  <file>:<line> = #<finding_id>, thread <comment_id>: <reason>` on
  stderr. The reasons: `thread resolved by <login>, neither the bot nor
  a maintainer`; `permission of resolver <login> unreadable`; `thread
  resolved by an unreported login`; `thread not listed by the forge`;
  `review threads unreadable: <error>`. Fail-safe: a resolution whose
  author cannot be shown to count never suppresses a finding.
- D7. **Every root counts** (0.5). A released finding is posted again
  at `H`, so it then has two or more root posts at `H` on the run's
  forge. Each of them is judged by D6: the comment is held back when
  any one holds (the skipped entry names that thread), and posted
  again only when every one releases it, with one `repost released`
  line per thread and its reason. Judging only the first root would
  let an old released thread hide a newer open or maintainer-resolved
  one, and every later run at `H` would post the finding again.

## Decisions (0.6, 2026-12-08)

- D8. **A batched review records its root posts.** GitHub's created
  comments are read back from `GET pulls/<N>/comments` (paged), keeping
  those whose `pull_request_review_id` is the review's id: that listing
  carries `line`, so `pair_posted` pairs each with its draft and
  `record_posted_comments` writes its row (F9). A fresh run and a
  replay post through the same `_publish_all`, so both record alike.
  The test forge omits `line` on the per-review listing, as GitHub does,
  so a fake can no longer hide F9.

## Decisions (0.7, 2026-12-08)

- D9. **A backfilled root holds nothing back.** A `backfill` row's
  `head_sha` is the head of the finding it was linked to, not the head
  its thread was opened at (F10), so it cannot show D1's "already
  threaded at `H`". `split_already_threaded` judges only the roots the
  posting path recorded; a comment whose only root at `H` is a backfill
  row is posted as today, its post records a `posted` row, and D1
  applies from the next run. Recording the opening head instead needs
  the forge comment's commit (GitHub `original_commit_id`, GitLab
  `position.head_sha`), a `Comment` protocol change outside this spec;
  the backfill rows keep serving the thread readers (refuted-finding
  sentinel, owner commands, closure detection) unchanged.
- D10. **Same finding, two reviewers, one run (issue #409 point 2).**
  Kept, as a follow-up with its own spec, not implemented here: it
  needs a rule naming which reviewer's comment opens the thread (NG6).

## Goals

- G1: a replay at `H` posts no thread for a finding whose root post at `H` holds (D1, D3, D6).
- G2: a fresh posting run at `H` does the same (D3).
- G3: every held-back and every released comment is named on stderr and in the log; held-back ones are also in the JSON (D5, D6).
- G4: a thread resolved by a maintainer stays resolved: the run makes no write on it and the open-thread count is unchanged.
- G5: a new head whose code changed posts the finding again (D2).
- G6: a thread resolved by someone who is neither the bot nor a maintainer, or whose resolver's permission cannot be read, does not stop the finding being posted at `H` (D6).
- G7: a backfilled thread root never holds a comment back, so a thread opened at an older head cannot stop a post at a new one (D9).

## Non-Goals

- NG1: no cross-head suppression. Matching a reworded claim
  (`similarity ≥ 0.85`) or a later head whose cited region is unchanged
  (0.1 D2, D4) is left to a future spec, after
  SP-REVIEW-SETTLED-STAYS-SETTLED lands `cited_region_changed`.
- NG2: no maintainer-refutation semantics beyond the resolver rule
  (D6): whether a maintainer replied in the thread (0.1 D1) does not
  matter, and a counted resolution settles no finding (NG4); it only
  stops the same thread being opened again at the same head.
- NG3: no dedupe of the reviewer's verdict review body or of the
  archive comment (SP-POSTING-REPLAY-DEDUPES G2, G5, still draft).
- NG4: no status change: a resolved thread still settles no finding
  (SP-FINDING-THREAD-IDS D2).
- NG5: bot identity separation (0.1 NG1) stays a separate spec.
- NG6: no dedupe inside one run. The ledger read happens before the
  run posts, so two reviewers raising the same finding in one run each
  post their comment, as today. Follow-up, not implemented here (D10).

## Assumptions

- A1: the posting run reads the ledger that recorded the thread's
  `finding_posts` row (local `rp-merge` after a local run, or the CI
  ledger, SP-CI-LEDGER-PERSISTS). A thread recorded only in another
  ledger is not seen and the comment is posted (Open Questions Q1).
- A2: SP-FINDING-THREAD-IDS records the row in the posting step (F3),
  so a thread posted by this code is always recorded. Until 0.6 this
  was false for GitHub's batched review (F9); D8 makes it true.

## Known limitations

- L1 (closed in 0.7 by D9): a `backfill` row takes the finding's
  `head_sha`, not the head the thread was opened at (F10). It now holds
  nothing back, so a backfilled thread really opened at `H` lets the
  finding be posted once more at `H`; that post records a `posted` row,
  which holds from the next run on.

## Follow-ups

- SP-REVIEW-NO-DUP-IN-ONE-RUN (unwritten; D10, issue #409 point 2): two
  reviewers raising the same finding in one run open one thread, not two.

## Interface

```python
# src/repoach/review/finding_post_record.py
@dataclass(frozen=True)
class RepostSkip:
    role: str; file: str; line: int; finding_id: int
    comment_id: str; thread_id: str | None; head_sha: str
    def as_json(self) -> dict[str, object]: ...
    def line_text(self) -> str: ...

@dataclass(frozen=True)
class RepostRelease:
    role: str; file: str; line: int; finding_id: int
    comment_id: str; reason: str
    def line_text(self) -> str: ...

@dataclass(frozen=True)
class RepostSplit:
    to_post: list[ReviewComment]; skipped: list[RepostSkip]
    released: list[RepostRelease]

def split_already_threaded(
    db_path: Path, *, forge_name: str, pr_number: int, role: BotRole, head_sha: str,
    comments: Sequence[ReviewComment],
    release_reason: Callable[[FindingPost], str | None],
) -> RepostSplit: ...

# src/repoach/review/finding_post_threads.py
class RepostThreadCheck:
    def __init__(self, forge: Forge, *, pr_number: int) -> None: ...
    def release_reason(self, post: FindingPost) -> str | None: ...

# src/repoach/review/orchestrator.py (changed)
TeamOutcome.repost_skipped: list[dict[str, object]]
TeamOutcome.repost_lines: list[str]
ReviewTeamOrchestrator._hold_back_reposts(...)   # called per outcome in _publish_all
```

Outputs: JSON `repost_skipped`; stderr `repost skipped: …` /
`repost released: …` / `repost check unreadable for …`; log events
`review_team.repost_skipped`, `review_team.repost_released`,
`review_team.repost_check_failed`,
`review_team.repost_threads_unreadable`,
`review_team.repost_resolver_unreadable`.

Errors: none raised; `SQLAlchemyError` from the ledger read is D4; a
`ForgeError` from the threads or permission read releases the comment
(D6).

## Behavior

### Nominal

PR #389 at `H = 46fc2dc`: the first posting run posts the tester's
thread on `tests/unit/test_job_proxy_provider_env.py:306` and records
its root post at `H`. A maintainer answers and resolves it. `rp-merge
389` replays the run at `H`: `_publish_all` joins the stored comment to
the same finding, finds its root post at `H`, reads the thread resolved
by a maintainer, holds the comment back and prints `repost skipped:
tester tests/unit/test_job_proxy_provider_env.py:306 = #<id>, thread
<comment> already at 46fc2dc`. No thread is opened; the gate reads 0
unresolved threads for it.

### Edge cases

- The thread is still open → held back too; the count stays 1.
- The thread was resolved by the PR author (not a maintainer) → posted
  again and `repost released: … thread resolved by <login>, neither the
  bot nor a maintainer` is printed.
- A digest row for the finding at `H` → not a thread, the comment is posted.
- A root post at an older head only → posted at `H` (D2).
- A root post recorded on another forge (`finding_posts.forge` is not the run's) → holds nothing back.
- The comment joins no finding (off the diff, F4) → posted as today.
- `head_sha` unknown (per-comment fallback path) → nothing held back.
- The finding's only root at `H` is a `backfill` row → posted, no thread
  read (D9); a `posted` root at `H` beside it still holds.
- Two reviewers raise the same finding in one run → both posted (NG6).
- Two root posts at `H` after a release: one released, the newer one
  open or resolved by a maintainer → held back (D7); both release →
  posted, one released line per thread.

### Failure scenarios

- The ledger read fails → posted as today, the failure is named (D4).
- The resolver's permission, or the forge threads, cannot be read →
  posted as today, the reason is named (D6).

## Architecture Impact

- Adds dependency: SP-REVIEW-NO-REPOST-REFUTED -> SP-FINDING-THREAD-IDS (`finding_posts`, `posted_finding_id`, `_resolver_counts`; the new helpers live in its `finding_post_record.py` and `finding_post_threads.py`).
- Adds dependency: -> SP-FINDINGS-BRIDGE-DOCFIX (`finding_fingerprint` through `posted_finding_id`).
- Adds dependency: -> SP-ORCH-DOCSTRING (`_publish_all`, `TeamOutcome`).
- Adds dependency: -> SP-OPEN-THREADS-BLOCK-THE-MERGE (the test reads `review_threads.unresolved`).
- Adds dependency: -> SP-UNIVERSAL-FORGE (the test drives `GitHubForge`; `Forge.review_threads`, `Forge.is_maintainer`).
- Adds dependency: -> SP-RETRY-BACKOFF-DEDUP (owner of `review/reviewer.py`; the test builds `ReviewerOutcome` / `ReviewComment`).
- Amends SP-UNIVERSAL-FORGE (0.6, D8): `GitHubForge._list_review_id_comments` reads `pulls/<N>/comments` and filters on `pull_request_review_id`; the synthetic recording `tests/fixtures/forge/github/post_review.json` follows. No protocol change.
- Amends SP-RECORDER-REDACTS-BY-CLASS (0.6, D8): `pull_request_review_id` joins `RECORDED_FIELDS` (`src/repoach/forge/fixture_reading.py`), the keys a forge reads, so a recording keeps it.
- No new table, column or enum value: `LEDGER_FORMAT` unchanged.
- Amends nothing in SP-REVIEW-SETTLED-STAYS-SETTLED (0.1's NG1 narrowing is withdrawn with 0.1 D1-D8).

## Diagram

```mermaid
flowchart TD
    C[thread-opening comment at H] --> J{joins a finding at H?}
    J -->|no| P[posted as today]
    J -->|yes| R{finding has a posted, not backfilled, root at H? D9}
    R -->|no| P
    R -->|yes| T{each root's thread on the forge, D7}
    T -->|any one open| S[held back: JSON, stderr, log; no write]
    T -->|any one resolved by the bot or a maintainer| S
    T -->|every one resolved by anyone else, or unreadable| L[posted, one released line per thread]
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
- [x] AC7 (G6, D6): a thread at `H` resolved by the PR author, not a
  maintainer → the replay at `H` posts the finding again,
  `repost_skipped` is empty and the `repost released` line names the
  resolver —
  `pytest -q tests/integration/test_no_repost_at_same_head.py::test_a_thread_resolved_by_a_non_maintainer_does_not_hold_the_finding_back`.
- [x] AC8 (G6, D6): the resolver's permission cannot be read → the
  finding is posted and the reason named —
  `pytest -q tests/integration/test_no_repost_at_same_head.py::test_an_unreadable_resolver_permission_posts_the_finding_and_names_it`.
- [x] AC9 (D4): the ledger read of the repost check fails → the comment
  is posted, `repost_skipped` is empty and `repost check unreadable for
  tester: OperationalError` is printed —
  `pytest -q tests/integration/test_no_repost_at_same_head.py::test_an_unreadable_ledger_posts_the_comment_and_names_the_failure`.
- [x] AC10 (D6): the split holds back on a maintainer's resolution and
  on the bot's, and releases, named, on a non-maintainer's, an
  unreported resolver login, an unreadable permission, a thread the
  forge no longer lists or unreadable threads; a comment joining no
  finding keeps its order —
  `pytest -q tests/unit/test_finding_posts.py -k "resolved_by_a_maintainer or resolved_by_the_bot or resolved_by_a_non_maintainer or unreported_login or unreadable_resolver_permission or no_longer_lists or unreadable_review_threads or mixed_list"`.
- [x] AC11 (G1, D7): post at `H`, the PR author resolves → the replay
  at `H` posts a second thread; a maintainer resolves that one → a
  third run at `H` posts nothing, `repost_skipped` names the second
  thread and unresolved stays 0 —
  `pytest -q tests/integration/test_no_repost_at_same_head.py::test_a_third_run_after_a_release_does_not_repost_while_the_new_thread_holds`.
- [x] AC12 (G1, D8): a replayed review records its root posts like a
  fresh review. A dry run stores the run at `H` and posts nothing; the
  posting replay at `H` opens the thread and records it
  (`finding_posts == 1`, the row names its comment and `H`); a
  maintainer resolves it; a second replay at `H` posts nothing
  (`finding_posts == 0`, `repost_skipped` names the thread, unresolved
  0). The test forge omits `line` on the per-review listing, as
  GitHub does; AC1-AC3 and AC6-AC11 run on the same forge —
  `pytest -q tests/integration/test_no_repost_at_same_head.py::test_a_replay_that_posted_the_threads_records_them_and_the_next_replay_posts_nothing`.
- [x] AC13 (D8): `GitHubForge.post_review` returns the created comments
  of its own review only, with their lines, from the paged
  `pulls/<N>/comments` listing, whichever page lists them; a listing
  that fails or does not decode leaves the review posted with no
  comments and a logged warning —
  `pytest -q "tests/unit/test_forge_conformance.py::test_post_review[github]"`,
  `pytest -q tests/unit/test_forge_conformance.py::test_post_review_pairs_comments_listed_on_a_later_page`,
  `pytest -q tests/unit/test_forge_conformance.py::test_post_review_returns_no_comments_and_logs_when_the_listing_fails`.
- [x] AC14 (G7, D9): a thread opened at an older head, linked by
  `backfill_finding_posts` to the finding at `H` and still open on the
  forge → the comment at `H` is posted, nothing is held back or released
  and no thread is read; a `posted` root at `H` beside the backfill row
  still holds the comment back —
  `pytest -q tests/unit/test_finding_posts.py -k "backfilled_thread"`.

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
- 0.3 (2026-12-07): approved (owner authorized the fix 2026-12-07
  21:17; approved by the owner's delegate). A resolution holds a repost
  back only when the bot or a maintainer resolved the thread (D6, the
  `detect_closed_threads` rule): with 0.2 any resolver, the PR author
  included, could silence a finding at its head. Fail-safe on an
  unreadable resolver. D4 gets a test (AC9). Wording narrowed to
  "across runs at one head"; a same-run duplicate is NG6. The backfill
  head is a known limitation (L1).
- 0.4 (2026-12-07): a root post holds a repost back only on the forge of
  the current run, so one ledger serving two forges never silences a post.
- 0.5 (2026-12-07): every root post of a finding at `H` is judged, not
  only the first recorded one (D7, AC11). A release leaves two roots at
  `H`; with 0.4 the old released thread hid a newer holding one and
  each later run posted the finding again. AC10 also covers the bot's
  own resolution, an unreported resolver login and an unlisted thread.
- 0.6 (2026-12-08): approved (owner pre-approved the fix 2026-12-07
  23:59). The merge gate's replays of PR #408 at `d5cb918` reposted the
  same three threads on every run: no batched GitHub review had ever
  recorded its root posts (F9), so D1 found no root and posted by
  fail-safe. The cause is the forge read-back, not the replay path: a
  fresh run lost its rows the same way. D8 reads the created comments
  from the listing that carries their line (AC12, AC13); the test forge
  now answers as GitHub does.
- 0.7 (2026-12-08): issue #409, fix ordered by the owner 2026-12-08. A
  backfilled root no longer holds a repost back (D9, F10, AC14): its
  head is the finding's, not the thread's, so an older thread silenced a
  post at a new head, against D2. Point 2 of the issue (same finding,
  two reviewers, one run) is kept as a follow-up (D10). L1 closed.
