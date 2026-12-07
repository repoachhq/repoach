---
id: SP-REVIEW-NO-REPOST-REFUTED
title: A finding a maintainer refuted is not reposted at the same head, nor at a later head whose cited code is unchanged
version: 0.1
status: draft
author: agent
created: 2026-12-07
updated: 2026-12-07

owns:
  code: [src/repoach/review/repost_guard.py, tests/unit/test_repost_guard.py, tests/integration/test_refuted_finding_not_reposted.py]
  resources: []

depends_on: [SP-REVIEW-SETTLED-STAYS-SETTLED, SP-OWNER-SETTLES-A-FINDING, SP-FINDING-THREAD-IDS, SP-FINDINGS-BRIDGE-DOCFIX, SP-REVIEW-REMEMBERS-EVERY-ROUND, SP-ORCH-DOCSTRING, SP-UNIVERSAL-FORGE]
provides_to: []

constraints:
  cited_region_margin_lines: 3
  claim_similarity_min: 0.85
---

# A finding a maintainer refuted is not reposted while the code it cites is unchanged

## Intent

When a maintainer has answered a finding's thread and closed it, or
settled the finding with `/resolve`, a later review run must not open a
new thread for the same claim on the same code. Today it does, at the
very head the maintainer answered, and every such repost costs the
author a correction round. This spec stops the repost and records it,
without changing what the gate counts.

## Context

Measured 2026-12-07 on `origin/develop` `4a0f8ac`. Trigger: PR #389,
rounds r3 to r7 (2026-12-07), where findings a maintainer had answered
and resolved on GitHub at a head came back as new threads at that head.

| # | Fact | Where |
|---|---|---|
| F1 | The posting step posts every comment that opens a thread, as the reviewers returned it; it reads neither the ledger nor the forge's threads before building the drafts | `src/repoach/review/orchestrator.py:1860-1872` (`_publish_all`), `:2134-2141` (`_publish_outcome` drafts) |
| F2 | A posting replay of a completed run at the same head posts the stored outcomes again | `orchestrator.py:1298-1299` (docstring), `:1380-1381`, `:1442-1449` |
| F3 | A fresh run at a head that already has one happens on `--force`, without a pinned head, or when no run at that head completed | `orchestrator.py:1224-1235` (`_completed_run`) |
| F4 | The bridge matches a comment to a row of the same head by `finding_fingerprint` only: claim type, file, `line_start // 5`, normalised claim; a reworded claim or a line across a 5-line boundary is a new row | `src/repoach/review/findings_bridge.py:182-202`, `:631-651` |
| F5 | A thread resolved on the forge by the bot or a maintainer is recorded on its `finding_posts` row (`thread_closed_at_head`, `thread_closed_by`) and moves no finding status: "a resolved thread is not a settled finding" | `src/repoach/review/finding_post_threads.py:1-11`, `:262-272`, `:328-329`; SP-FINDING-THREAD-IDS D2, D3 |
| F6 | Closures are detected after the findings are recorded (fresh path) and before posting | `orchestrator.py:997` (record), `:1173` (closures), `:1194` (post); replay `:1378`, `:1381` |
| F7 | `/resolve` from the bot's login is recorded and never applied; the bot login is `REPOACH_REVIEW_BOT_LOGIN` > `[review].bot_username` > the forge default | `src/repoach/review/owner_commands.py:503-505`; `src/repoach/forge/select.py:13-16` |
| F8 | `similarity` (SequenceMatcher ratio of normalised forms) and `REPEAT_SIMILARITY_THRESHOLD = 0.85` already decide "the same claim reworded" for refuted re-opens and auto-challenges | `src/repoach/review/thread_context.py:297`, `:341-346`; `findings_bridge.py:484` |
| F9 | A maintainer who closes a thread without `/resolve` leaves a blocking finding blocking; the thread-reply agent says so | SP-THREAD-REPLY-AGENT Behavior step 6 |
| F10 | The lens is told that a `maintainer` reply that resolved a thread settles the point; the suppression of a re-raise is SP-REVIEW-SETTLED-STAYS-SETTLED's | SP-REVIEW-REMEMBERS-EVERY-ROUND D4 |
| F11 | SP-REVIEW-SETTLED-STAYS-SETTLED (approved, no code at `4a0f8ac`: `src/repoach/review/settled.py` absent) suppresses re-raises of *settled* findings across heads only; its NG1 excludes the same head; a forge-closed thread is not one of its settled statuses (D1) | that spec, D1, D3, D4, D14, NG1 |
| F12 | SP-POSTING-REPLAY-DEDUPES (draft, no code) dedupes the bot's own comments by an exact fingerprint marker; it does not look at maintainer answers or reworded claims | that spec, G1, G4 |

Cause 1 of the brief is confirmed by F7: when the review runs under a
maintainer's own login, that maintainer's replies and `/resolve` read as
the bot's and are ignored. Cause 2 is confirmed by F1, F2, F4, F5: the
closure is recorded and nothing reads it before posting, and even an
exact repeat is posted again.

## Decisions (draft, 2026-12-07)

- D1. **Maintainer refutation.** A finding `r` of the pull request is
  *maintainer-refuted* when either holds:
  - (a) `r.status == owner_resolved` (an applied `/resolve`,
    SP-OWNER-SETTLES-A-FINDING G4), with the login and reason of
    `owner_settlements`; or
  - (b) a `finding_posts` root row of `r` has `thread_closed_by` set to
    a login that is not the bot (`is_bot_login` false), **and** the
    forge thread holds at least one reply (`Comment.in_reply_to` = the
    root id) that is not edited, whose author is not the bot and is a
    maintainer (`Forge.is_maintainer`); the first such reply is the
    reason. This is SP-REVIEW-REMEMBERS-EVERY-ROUND D4's "a maintainer
    reply that resolved the thread", made checkable.
  A thread closed by the bot's login, closed with no maintainer reply,
  or answered by a non-maintainer is not a refutation. A refuter verdict
  (`refuted`) is not a maintainer refutation (NG3).
- D2. **The same finding.** A thread-opening comment `c` of role `L`,
  reviewed at head `H`, matches a maintainer-refuted finding `r` raised
  at head `H_r = r.head_sha` when all hold:
  `classify_claim_type(c)` = `r.claim_type`; `c.file` = `r.file`
  (followed through renames of `git diff H_r..H` when `H ≠ H_r`, as
  SP-REVIEW-SETTLED-STAYS-SETTLED D2); `c.line`, mapped back to `H_r`
  numbering when `H ≠ H_r`, lies in
  `[r.line_start − 3, r.line_end + 3]` (`cited_region_margin_lines`);
  and `finding_fingerprint` is equal **or**
  `similarity(c.body claim, r.claim) ≥ claim_similarity_min` (0.85, the
  existing `REPEAT_SIMILARITY_THRESHOLD`). The lens that raises it does
  not matter.
- D3. **Same head.** `H = H_r`: the cited code is the code the
  maintainer answered about, so a match is always suppressed.
- D4. **Later head.** `H ≠ H_r`: a match is suppressed only when
  `cited_region_changed(H_r, H, r)` (SP-REVIEW-SETTLED-STAYS-SETTLED D3)
  is false. When it is true the comment is posted and recorded as today.
  For an `owner_resolved` `r` at a later head SP-REVIEW-SETTLED-STAYS-
  SETTLED applies unchanged (it stays suppressed even on a changed
  region, its edge case); this spec adds the later-head rule for D1(b)
  only.
- D5. **Suppressed.** A matching comment is removed from the outcomes
  before the ledger write and before posting: no `pr_findings` row is
  inserted, none is stamped, no thread, no auto-challenge. `r` keeps its
  status: the gate counts exactly what it counted before (SP-FINDING-
  THREAD-IDS D2, F9 stand).
- D6. **Audit trail.** Each suppression writes a `finding_events` row
  (SP-REVIEW-SETTLED-STAYS-SETTLED D14) of kind `reraise_suppressed`,
  `finding_id = related_finding_id = r.id`, `head_sha = H`, `detail =
  "rule=maintainer-refuted how=<owner_resolve|thread_closed> by=<login>
  role=<L> line=<c.line> claim=<claim[:80]>"`. `TeamOutcome` carries
  `repost_suppressed`, the `review pr` JSON carries
  `repost_suppressed: [{finding_id, finding_key, refuted_head, head_sha,
  how, login, role, file, line, claim}]`, stderr prints one
  `repost suppressed: <role> <file>:<line> = #<id> <F-key>, refuted by
  @<login> (<how>) at <sha7>` per suppression, and the archive comment
  lists `n reposts suppressed (refuted by a maintainer)` with the same
  lines. Nothing is posted in the thread.
- D7. **Both paths.** The guard runs on a fresh run before
  `record_review_ledger` (so closures are detected before it, moving
  `_detect_thread_closures` ahead of the record, F6) and on a posting
  replay before `_publish_replayed`; the replay's stored outcomes and
  recount are left as they are, only what is posted is filtered, and the
  suppressions are reported the same way.
- D8. **Fail open, named.** When the maintainer replies or a permission
  cannot be read, the affected candidate refutations are dropped, the
  comment is posted as today, and one line names it:
  `repost guard: <n> refutation(s) unread: <why>`. Suppressing on no
  evidence would hide a finding (SP-REVIEW-SETTLED-STAYS-SETTLED Failure
  scenarios, same rule). A ledger read failure posts as today, named
  the same way.

## Goals

- G1: a comment matching a maintainer-refuted finding (D1, D2) at the same head is not posted and inserts no row.
- G2: at a later head the same holds only while the cited region is unchanged (D4).
- G3: every suppression is recorded and visible in the stderr lines, the JSON and the archive comment (D6).
- G4: only a maintainer can cause a suppression; the bot's login, a non-maintainer, an edited reply or an unread permission never does (D1, D8).
- G5: the gate counts the same findings with or without this spec (D5).

## Non-Goals

- NG1: separating the bot's identity from the maintainer's (cause 1, F7). That is a separate spec; until it lands, a run under a maintainer's own login sees that maintainer's replies, closures and `/resolve` as the bot's and suppresses nothing (G4). This spec is necessary, not sufficient, for PR #389's case.
- NG2: no finding status change; a forge-closed thread stays non-settling (SP-FINDING-THREAD-IDS D2). Making a maintainer's closure settle the finding is a separate decision.
- NG3: no suppression of a repost of a finding refuted by the refuter at the same head; the bridge's `refuted_earlier` stays as it is.
- NG4: no exact-marker dedupe of the bot's own comments (SP-POSTING-REPLAY-DEDUPES).
- NG5: no change to the prompt; the lens is already told (F10).

## Assumptions

- A1: the ledger the posting run reads is the one that recorded the thread's `finding_posts` row (SP-CI-LEDGER-PERSISTS for CI runs). A finding with no `finding_posts` row in this ledger has no D1(b) evidence and is not suppressed by it.
- A2: `Forge.comments` returns thread replies with `in_reply_to` = the root id on both forges (`src/repoach/forge/gitlab.py:310` sets it to the discussion's root note).
- A3: SP-REVIEW-SETTLED-STAYS-SETTLED lands first: `finding_events`, `finding_key`, `line_map` and `cited_region_changed` are its.

## Interface

```python
# src/repoach/review/repost_guard.py
class MaintainerRefutation(BaseModel):
    finding: Finding
    how: Literal["owner_resolve", "thread_closed"]
    login: str
    reason: str
    comment_id: str

class RepostSuppressed(BaseModel):
    finding_id: int; finding_key: str; refuted_head: str; head_sha: str
    how: str; login: str; role: str; file: str; line: int; claim: str
    def line(self) -> str: ...

@dataclass
class GuardRun:
    outcomes: list[ReviewerOutcome]        # the outcomes minus the suppressed comments
    suppressed: list[RepostSuppressed]
    errors: list[str]                      # D8 lines

def maintainer_refutations(forge: Forge, db_path: Path, *, pr_number: int) -> tuple[list[MaintainerRefutation], list[str]]: ...
def match_refutation(comment: ReviewComment, role: BotRole, *, head_sha: str, refutations: Sequence[MaintainerRefutation], line_maps: Mapping[str, LineMap]) -> MaintainerRefutation | None: ...
def guard_outcomes(forge: Forge, db_path: Path, *, pr_number: int, head_sha: str, outcomes: list[ReviewerOutcome], diff_reader: Callable[[str, str], str]) -> GuardRun: ...

# orchestrator.py (changed): fresh path calls _detect_thread_closures then guard_outcomes before record_review_ledger and posts GuardRun.outcomes; replay calls guard_outcomes before _publish_replayed; TeamOutcome.repost_suppressed
```

Outputs: `finding_events` rows (D6); `TeamOutcome.repost_suppressed`; JSON `repost_suppressed`; stderr and archive lines.

Errors: none raised for forge or ledger reads (D8); `ForgeStateRefusedError` propagates as everywhere in posting.

## Behavior

### Nominal

At head `H`, Sentinel's thread on `client.py:118-121` (finding #12) was
answered by maintainer `m` ("the lock is held by the caller, see
`pool.py:40`") and resolved by `m`. The next `review pr` at `H`
(`--force`, or a replay) gets from Sentinel "lock not held when
clearing credentials" at `client.py:120`, reworded, similarity 0.9.
`guard_outcomes` matches #12 (D2, D3), drops the comment, writes the
event, and the run prints `repost suppressed: sentinel client.py:120 =
#12 F-3a9c2d1, refuted by @m (thread_closed) at 1a2b3c4`. No thread is
opened; #12 still counts for the gate.

### Edge cases

- The comment cites `client.py:130` (outside 115-124) → not a match, posted.
- Same lines, different claim type or similarity 0.6 → posted.
- Thread resolved by `m`, no reply → not a refutation, posted.
- Reply by `m`, resolved by a non-maintainer → `thread_closed_by` is not recorded (F5) → posted.
- Run under `m`'s own login (bot login = `m`) → the closure's login is the bot's → not a refutation (NG1).
- `m`'s reply edited after posting → not counted.
- Later head, fix above the lines only → region unchanged → suppressed; fix inside the margin → posted.
- Two lenses re-raise #12 in one run → both suppressed, both listed, one event row (D14's unique key).

### Failure scenarios

- `forge.comments` fails → D1(b) refutations dropped, (a) kept, `repost guard: … unread`, posted.
- `is_maintainer` raises for the replier → that refutation dropped, named.
- `cited_region_changed` unavailable at a later head → not suppressed (SP-REVIEW-SETTLED-STAYS-SETTLED failure rule), named.

## Architecture Impact

- Adds dependency: SP-REVIEW-NO-REPOST-REFUTED -> SP-REVIEW-SETTLED-STAYS-SETTLED (`finding_events`, `finding_key`, `line_map`, `cited_region_changed`).
- Adds dependency: -> SP-OWNER-SETTLES-A-FINDING (`owner_resolved`, `owner_settlements`).
- Adds dependency: -> SP-FINDING-THREAD-IDS (`finding_posts` closure columns, `detect_closed_threads`).
- Adds dependency: -> SP-FINDINGS-BRIDGE-DOCFIX (`finding_fingerprint`, `classify_claim_type`).
- Adds dependency: -> SP-REVIEW-REMEMBERS-EVERY-ROUND (D4's definition of a maintainer answer, made checkable in D1(b)).
- Adds dependency: -> SP-ORCH-DOCSTRING (`orchestrator.py` calls the guard on both paths, D7).
- Adds dependency: -> SP-UNIVERSAL-FORGE (`comments`, `is_maintainer`).
- Amends (not edited here): SP-REVIEW-SETTLED-STAYS-SETTLED **NG1** ("no suppression at the same head") is narrowed: the same-head suppression of a maintainer-refuted finding is this spec's. Its D14 is used as written (kind `reraise_suppressed`, the rule in `detail`).
- No new table, column or enum value: `LEDGER_FORMAT` unchanged.

## Diagram

```mermaid
flowchart TD
    C[thread-opening comment at H] --> M{matches a maintainer-refuted finding? D1 D2}
    M -->|no| P[recorded and posted as today]
    M -->|yes, same head| S[suppressed: event, JSON, stderr, archive; no row, no thread]
    M -->|yes, later head| R{cited region changed?}
    R -->|no| S
    R -->|yes or unknown| P
```

## Acceptance Criteria

- [ ] AC1 (D1, D3, D5): a reworded re-raise at the same head of a finding whose thread a maintainer answered and resolved is not posted, inserts no row, and the finding keeps its status — `pytest -q tests/unit/test_repost_guard.py::test_same_head_reworded_reraise_of_a_maintainer_answered_thread_is_suppressed`.
- [ ] AC2 (D1a): the same for an `owner_resolved` finding, including an exact-fingerprint repeat — `pytest -q tests/unit/test_repost_guard.py::test_same_head_reraise_of_an_owner_resolved_finding_is_suppressed`.
- [ ] AC3 (D2): outside the margin, another claim type, or similarity under 0.85 → posted — `pytest -q tests/unit/test_repost_guard.py -k not_the_same_finding`.
- [ ] AC4 (D1, G4): a thread closed by the bot's login, closed with no reply, answered by a non-maintainer, or answered in an edited reply suppresses nothing — `pytest -q tests/unit/test_repost_guard.py -k not_a_maintainer_refutation`.
- [ ] AC5 (D4): at a later head, a fix outside the cited region → suppressed; a fix inside it → posted — `pytest -q tests/unit/test_repost_guard.py -k later_head`.
- [ ] AC6 (D6): the `finding_events` row, the JSON entry, the stderr line and the archive line name the finding, its key, the maintainer and how — `pytest -q tests/unit/test_repost_guard.py::test_suppression_is_recorded_and_reported`; the documented `review pr` JSON schema carries `repost_suppressed` — `pytest -q tests/unit/test_review_ci_mode.py::test_review_pr_json_payload_matches_documented_schema`.
- [ ] AC7 (D8): unreadable replies or permission → posted, one named line — `pytest -q tests/unit/test_repost_guard.py -k unread`.
- [ ] AC8 (D7, G5, end to end): `review pr` through the GitHub forge with a stubbed `gh`: a maintainer answers and resolves a finding's thread; a forced re-review and a posting replay at the same head each post no new inline comment for it, report it in `repost_suppressed`, and the gate's blocking count is unchanged — `pytest -q tests/integration/test_refuted_finding_not_reposted.py`.
- [ ] AC9: `docs/finding_threads.md` describes the suppression and its archive line; `repoach arch check --base origin/develop` → `edge-honesty: ok`.

## Open Questions

- Q1: Order. This spec needs SP-REVIEW-SETTLED-STAYS-SETTLED's table and region rule (A3), which have no code at `4a0f8ac`. Option: land the same-head half first (D3, D5-D8 with its own audit in the JSON and the log only) and the later-head half (D4) after SETTLED. Owner to decide; the draft assumes SETTLED first.
- Q2: Is a maintainer's resolve plus reply enough, or must a maintainer use `/resolve`? D1(b) suppresses only the repost and leaves the finding blocking (F9), which keeps the PR held by a finding the maintainer considers answered. Whether a closure should also settle is NG2, a separate decision.
- Q3: Is `0.85` enough for the rewordings seen on PR #389? Not measured: the r3–r7 thread texts were not read for this draft. Measure on #389's threads before approval.
- Q4: On #389, did the reposting run read the same ledger as the run that posted the threads (A1), local `rp-merge` against CI's? Not verified in code; if not, D1(b) has no evidence locally and only the forge could provide it.
