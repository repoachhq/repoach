---
id: SP-REVIEW-DISMISS-STALE-BOT-REVIEWS
title: A non-blocking verdict at a head dismisses the bot's own change requests on older heads
version: 0.4
status: approved
author: agent
created: 2026-12-08
updated: 2026-12-08

owns:
  code: [tests/unit/test_dismiss_stale_bot_reviews.py, tests/integration/test_dismiss_stale_bot_reviews_end_to_end.py]
  resources: []

depends_on: [SP-UNIVERSAL-FORGE, SP-ORCH-DOCSTRING, SP-REVIEW-POST-BATCH, SP-DRY-RUN-NEVER-POSTS, SP-RETRY-BACKOFF-DEDUP, SP-UNIVERSAL-PROVIDERS, SP-PRECISION-MEASUREMENT]
provides_to: []

constraints: {}
---

# A non-blocking verdict dismisses the bot's own stale change requests

## Intent

When the review bot posts a non-blocking verdict (`APPROVE` or
`COMMENT`) on head `H`, it dismisses every earlier `REQUEST_CHANGES`
review it posted itself on another commit of the same pull request. A
change request the bot no longer stands behind stops blocking the merge
without a human dismissing it by hand; human reviews and other bots'
reviews are never touched.

## Context

Measured 2026-12-08 on `ad28e4f` (`origin/develop`). Issue #393.

- R1 (operator reproduction, three times: #385, #408 with five reviews,
  #389 with review `6224734996` at `0323972`): a `REQUEST_CHANGES`
  review from `github-actions[bot]` on an older head kept
  `reviewDecision=CHANGES_REQUESTED` and `mergeStateStatus=BLOCKED`, so
  `gh pr merge` failed with "the base branch policy prohibits the
  merge" while every check was green and no thread was open. It was
  dismissed by hand each time.

| # | Fact (at `ad28e4f`) | Where |
|---|---|---|
| F1 | Each reviewer's verdict and inline comments go out as one review anchored to the run's head (`commit_id = head_sha`); a rejected `APPROVE` / `REQUEST_CHANGES` is retried once as `COMMENT` | `src/repoach/review/orchestrator.py:2213-2307` (`_publish_batched_review`) |
| F2 | With no head resolved, or a batched review rejected twice, the verdict is posted bare through `gh pr review`, which anchors to whatever the PR's head is at that moment | `orchestrator.py:2309-2405` (`_publish_per_comment`), `src/repoach/forge/github.py:964-996` |
| F3 | `_publish_all` posts every reviewer, then the auto-challenges, the nit digest and the archive; nothing in it reads or touches the bot's earlier reviews. This is the root cause | `orchestrator.py:1931-1990` |
| F4 | `Forge.reviews` exists; `GitHubForge.reviews` reads `pulls/<N>/reviews` through `_paginated` (`gh api --paginate --slurp`, every page flattened) but drops each review's `commit_id` | `src/repoach/forge/protocol.py:758`, `src/repoach/forge/github.py:1464-1476`, `:1087-1096` |
| F5 | `Review` carries no commit, so a listed review cannot say which head it was posted on | `src/repoach/forge/protocol.py:574-590` |
| F6 | The bot's own identity is one setting, `review_bot_login` (`REPOACH_REVIEW_BOT_LOGIN`, default `github-actions[bot]`), resolved once into the forge and exposed as `Forge.bot_username`; `post_review` stamps it as the posted review's author | `src/repoach/core/config.py:445`, `src/repoach/forge/select.py:137`, `src/repoach/forge/github.py:613`, `:1590`, `:1611` |
| F7 | The forge has no dismissal write; every numbered write passes `write_barrier` (read-only refusal, then the PR state) | `src/repoach/forge/protocol.py:425-450` |
| F8 | GitLab's `reviews` lists only approvals, as `APPROVED`; its `post_review` posts a note and never a change request, so GitLab has nothing to dismiss | `src/repoach/forge/gitlab.py:741-758`, `:856-899` |
| F9 | `review pr` runs inside `usage_run`, so `current_run_id()` names the run while it publishes | `src/repoach/cli/review_cmds.py:460`, `src/repoach/providers/usage.py:255` |
| F10 | In CI the review runs from a checkout of the PR head, so the `repoach.toml` it reads is written by the PR author; `effective_bot_username` honours `[review].bot_username` from that file over the forge default | `.github/workflows/auto-review.yml:245-250`, `:633`; `src/repoach/project/resolve.py` (`effective_bot_username`, `bot_username_precedence`) |
| F11 | The batched review `POST pulls/<N>/reviews` answers with the created review, whose `user.login` is the account the token belongs to | GitHub REST "Create a review for a pull request" response; `src/repoach/forge/github.py:1592-1616` |

## Decisions (0.1, 2026-12-08)

- D1. **Trigger.** After every reviewer is published, when at least one
  reviewer whose own verdict is `APPROVE` or `COMMENT` posted its
  batched review at `H` (F1), the run dismisses the stale change
  requests once. The reviewer's verdict counts, not the event the forge
  accepted: a `REQUEST_CHANGES` downgraded to `COMMENT` on retry (F1)
  triggers nothing. A run where every posted verdict is
  `REQUEST_CHANGES` dismisses nothing.
- D2. **Selection.** A review is dismissed when all hold: its author is
  the dismissing identity (D10), its body carries the repoach review
  signature (D12), its state is `CHANGES_REQUESTED`, its
  commit is known and differs from `H`, and its id is known. A review on
  `H` itself, a `DISMISSED` review (already dismissed), a human's review
  and another bot's review are kept. An empty identity selects nothing.
- D3. **Batched path only.** The bare verdict of the per-comment path
  (F2) is not anchored to `H`, so it triggers nothing: dismissing on it
  could clear a change request posted on a newer head by a concurrent
  run. The stale review then keeps blocking, which is the safe side.
- D4. **Message.** `Superseded: repoach review posted a non-blocking
  verdict at <H7> (run <run>).` `<H7>` is the head's first 7 characters;
  `<run>` is `current_run_id()` (F9), `unrecorded` outside a run.
- D5. **Fail-open for the dismissal only.** A listing that fails, or a
  dismissal the forge rejects (403, 422, network), is logged at error
  level (`review_team.stale_reviews_unreadable`,
  `review_team.stale_review_dismiss_failed`, with the review id, its
  commit and the error) and the run goes on: the next stale review is
  still tried, the verdict, the posted reviews and the exit code do not
  change. A `ForgeStateRefusedError` (the PR is no longer open)
  propagates, as for every other write of `_publish_all`.
- D6. **Forge surface.** `Review.commit_sha` carries GitHub's
  `commit_id` (`""` when unreported; GitLab reports none, F8).
  `Forge.dismiss_review(number, review_id, message)` is a numbered write
  behind `write_barrier`. GitHub: `PUT
  pulls/<N>/reviews/<id>/dismissals` with `{"message", "event":
  "DISMISS"}`. GitLab: raises `ForgeError` (nothing to dismiss, F8);
  never reached because D2 selects no GitLab review. The bench's local
  forge refuses it like every other write.
- D7. **Pagination.** The listing is `Forge.reviews`, which already
  reads every page (F4); a stale review on page 2 is dismissed.
- D8. **Per-reviewer verdict, not the team verdict.** GitHub blocks on
  the reviews it holds, which are the per-reviewer reviews; the team
  verdict is computed from the findings ledger and is not a forge
  review. The trigger is therefore a reviewer's posted verdict (D1). A
  finding still open in the ledger keeps the team verdict
  `REQUEST_CHANGES` and keeps the evidence-first merge gate refusing:
  the dismissal removes only the forge's stale block, never the gate's.
- D9. **Recorded field.** `commit_id` joins the recorder's
  `RECORDED_FIELDS` (`src/repoach/forge/fixture_reading.py`), the keys
  a forge reads, so a new recording keeps it. The committed `reviews`
  and `post_review` fixtures were recorded without it: their expected
  results gain `"commit_sha": ""`, which is what the forge returns on
  that stdout.

## Decisions (0.2, 2026-12-08)

- D10. **The dismissing identity is the author of the review posted in
  this run, never a configured value.** It is the `user.login` the forge
  returns for the batched review a non-blocking reviewer posted at `H`
  in this run (F11), which the credential determines.
  `GitHubForge.post_review` reads it from that response on the batched
  path; the bare `gh pr review` path returns no review, so its author is
  `""`. `Forge.bot_username` and `[review].bot_username` are not read
  for the dismissal (F10): a `repoach.toml` that names another login
  dismisses nothing of that login. When a clearing review's author is
  missing or empty, or two clearing reviews of the run report different
  authors, nothing is listed or dismissed and
  `review_team.stale_reviews_no_posted_author` is logged at error level.
  `Forge.bot_username` keeps its other uses (marker trust).

## Decisions (0.3, 2026-12-08)

- D11. **A newer head owns the dismissal.** `commit != H` means
  "another commit", not "an older one": a slow run at `H1` finishing
  after a run at `H2` would otherwise dismiss the change request `H2`'s
  run posted. Just before the first dismissal, the run re-reads the PR
  head through the forge (`Forge.head_sha`). When it is no longer `H`,
  nothing is dismissed and `review_team.stale_reviews_head_moved` is
  logged at info level with both heads: the run at the newer head owns
  the decision. A head read that fails dismisses nothing and logs
  `review_team.stale_reviews_head_unreadable` at error level (D5). The
  read happens only when at least one review is selected.
- D12. **The review must carry the repoach signature.** Every workflow
  that runs on `GITHUB_TOKEN` posts as `github-actions[bot]`, so the
  author alone (D10) cannot tell a repoach review from a lint or policy
  workflow's. A review is selected only when the last non-empty line of
  its body (its footer) also opens with `REVIEW_BODY_SIGNATURE`
  (`_— Repoach review bot, `), the footer `_render_review_body` already
  writes as the last line of every reviewer's review on both the batched
  and the per-comment path. The literal is hoisted into that constant,
  which `_render_review_body` itself uses, so the writer and the
  selector cannot drift. Author and signature are both required; an
  empty signature selects nothing. Amended in 0.4: the match is
  `startswith` on the footer line, not a substring of the whole body, so
  a same-login workflow that quotes PR-author text containing the
  signature, under a last line of its own, is kept.

## Decisions (0.4, 2026-12-08)

- D13. **`post_review`'s `author` is forge-reported, never configured.**
  `Forge.post_review` returns the poster the forge reported in its
  answer to that write, or `""` when the answer names none; never a
  configured login such as `bot_username`. The protocol docstring states
  it. GitHub: the created review's `user.login` on the batched path, `""`
  on the bare `gh pr review` path (D10). GitLab already conforms: its
  returned author is the `author.username` of the verdict note GitLab
  answers to the `POST .../notes` (`note_to_comment`, `_username`); the
  committed GitLab fixtures show `repoach-bot` there because the
  synthetic note author equals the configured login, not because the
  configured login is stamped. GitLab never dismisses anyway (D6, NG2).

## Security

The review job reads its project configuration from the PR head (F10),
so any configured identity is writable by the PR author. Selecting the
reviews to dismiss by a configured login would let a contributor set
`[review].bot_username` to a maintainer's login and have the bot dismiss
that maintainer's `CHANGES_REQUESTED` on an older head. D10 takes the
identity from the forge's answer to the bot's own write in the same run:
the PR author cannot change which account the token posts as. The trust
the marker checks place in a file-sourced `bot_username` predates this
spec and is out of its scope.

## Goals

- G1: a non-blocking verdict at `H` leaves no bot `REQUEST_CHANGES` review on another head undismissed (D1, D2).
- G2: human reviews, other bots' reviews, reviews another workflow posted under the same login, reviews on `H` and already dismissed reviews are never written to (D2, D12); a run whose head was superseded writes nothing (D11).
- G3: a failed listing or dismissal is named in the log and changes nothing else in the run (D5).
- G4: the dismissing identity comes from the forge's answer to the review posted in this run, never from configuration a PR can change; no login literal is added (D10).

## Non-Goals

- NG1: no dismissal of a stale `REQUEST_CHANGES` when the run itself
  requests changes, nor of the run's own reviews at `H` (D1, D2).
- NG2: no GitLab equivalent (F8): GitLab never posts a change request.
- NG3: no new field in the `review pr` JSON or the archive; the log is
  the audit trail.
- NG4: no retry of a rejected dismissal; the next non-blocking run tries
  again.

## Assumptions

- A1: the token the bot posts with may dismiss a review (`pull-requests:
  write`). When it may not, D5 names the 403 and the review is dismissed
  by hand, as today.
- A2: GitHub reports the same login (`github-actions[bot]` under the
  Actions `GITHUB_TOKEN`) for the review the bot posts in this run and
  for the older reviews it posted with the same credential, so the
  posted review's `user.login` (D10) names them.

## Interface

```python
# src/repoach/forge/protocol.py
class Review(_Model):
    ...
    commit_sha: str = ""

def stale_change_requests(
    reviews: Sequence[Review], *, author: str, head_sha: str, signature: str
) -> list[Review]: ...

class Forge(Protocol):
    def dismiss_review(self, number: int, review_id: int, message: str) -> None: ...

# src/repoach/forge/github.py, gitlab.py, src/repoach/bench/local_forge.py
def dismiss_review(self, number: int, review_id: int, message: str) -> None: ...

# src/repoach/review/orchestrator.py (changed)
REVIEW_BODY_SIGNATURE = "_— Repoach review bot, "
ReviewTeamOrchestrator._dismiss_stale_reviews(
    pr_number: int, *, head_sha: str, authors: set[str]
) -> None
```

Outputs: log events `review_team.stale_review_dismissed` (info),
`review_team.stale_review_dismiss_failed` (error),
`review_team.stale_reviews_unreadable` (error),
`review_team.stale_reviews_no_posted_author` (error),
`review_team.stale_reviews_head_moved` (info),
`review_team.stale_reviews_head_unreadable` (error).

Errors: none raised from the dismissal pass but `ForgeStateRefusedError`
(D5).

## Behavior

### Nominal

PR #389: the Tester requested changes at `0323972`; the author pushed
`H`; the next run's four reviewers post `APPROVE` / `COMMENT` at `H`.
After publishing, the run lists the PR's reviews, selects review
`6224734996` (bot, `CHANGES_REQUESTED`, commit `0323972` ≠ `H`) and
dismisses it with `Superseded: repoach review posted a non-blocking
verdict at <H7> (run <id>).` `reviewDecision` no longer reads
`CHANGES_REQUESTED` from it.

### Edge cases

- Bot `REQUEST_CHANGES` on `H` → kept.
- Human `REQUEST_CHANGES` on any head → kept.
- Another bot's `REQUEST_CHANGES` → kept.
- An already `DISMISSED` review → skipped, no write.
- A review whose commit is unreported → kept.
- The stale review is on page 2 of the listing → dismissed.
- Every reviewer requests changes at `H` → nothing is listed or dismissed.
- A `REQUEST_CHANGES` downgraded to `COMMENT` on retry → triggers nothing.
- Per-comment path (no head, or batched review rejected) → nothing dismissed (D3).
- The posted review's author is missing or empty, or two clearing
  reviews report different authors → nothing listed or dismissed, error
  logged (D10).
- `repoach.toml` sets `bot_username` to a maintainer's login → that
  maintainer's change requests are kept; the posting account's stale
  ones are dismissed (D10).
- A change request by the same login without the repoach signature
  (another `GITHUB_TOKEN` workflow) → kept (D12).
- A change request by the same login that quotes the signature mid-body
  but ends on another last line → kept (D12).
- The PR head moved past `H` while the run published → nothing
  dismissed, info logged; the newer run decides (D11).

### Failure scenarios

- The listing fails → error logged, nothing dismissed, run continues.
- One dismissal fails (403/422/network) → error logged, the remaining
  stale reviews are still tried, run continues with its verdict.
- The PR closed meanwhile → `ForgeStateRefusedError` propagates, the run
  ends `SKIP_STATE` as for any write.

## Architecture Impact

- Adds dependency: SP-REVIEW-DISMISS-STALE-BOT-REVIEWS -> SP-UNIVERSAL-FORGE (`Review.commit_sha`, `stale_change_requests`, `Forge.dismiss_review` live in its `forge/`).
- Adds dependency: -> SP-ORCH-DOCSTRING (`_publish_all`, `_dismiss_stale_reviews`).
- Adds dependency: -> SP-REVIEW-POST-BATCH (the batched path is the trigger).
- Adds dependency: -> SP-DRY-RUN-NEVER-POSTS (the dismissal is a barrier-guarded write).
- Adds dependency: -> SP-RETRY-BACKOFF-DEDUP (owner of `review/reviewer.py`; the tests build `ReviewerOutcome`).
- Adds dependency: -> SP-UNIVERSAL-PROVIDERS (owner of `providers/usage.py`; the message names `current_run_id()` and the unit test opens a real `usage_run`).
- Adds dependency: -> SP-PRECISION-MEASUREMENT (owner of `bench/local_forge.py`; the unit test drives `LocalDiffForge.dismiss_review`, AC2).
- Amends SP-UNIVERSAL-FORGE: one protocol method (`dismiss_review`) and one `Review` field (`commit_sha`); `fixture_pipeline.WRITE_METHODS` lists the new write; the `reviews` / `post_review` fixtures' results carry `commit_sha` (D9).
- Amends SP-RECORDER-REDACTS-BY-CLASS: `commit_id` joins `RECORDED_FIELDS` (D9); its redaction test expects the new field.
- Amends SP-REVIEW-NITS-ONE-COMMENT: its in-memory test forge implements `reviews` / `dismiss_review`, as the protocol now requires.
- No new table, column or enum value.

## Diagram

```mermaid
flowchart TD
    P[every reviewer published at H] --> T{any APPROVE/COMMENT batched at H?}
    T -->|no| N[nothing dismissed]
    T -->|yes| L[list reviews, every page]
    L --> S[select: posted author, repoach signature, CHANGES_REQUESTED, commit known and not H]
    S --> R{PR head still H?}
    R -->|no| M[nothing dismissed, newer run owns it]
    R -->|yes| D[dismiss each, message names H and run]
    D -->|failure| E[error logged, next review, run continues]
```

## Acceptance Criteria

- [ ] AC1 (G1, G2, D2): selection keeps a human's, another bot's, an
  `H` and a dismissed review, and one with no commit; selects the bot's
  change request on an older head —
  `pytest -q tests/unit/test_dismiss_stale_bot_reviews.py -k "selects or keeps"`.
- [ ] AC2 (D7, D6): `GitHubForge.reviews` reads `commit_id` from every
  page of the listing; `GitHubForge.dismiss_review` sends `PUT
  .../reviews/<id>/dismissals` with the message and `DISMISS`, and is
  refused by a read-only barrier before any process starts —
  `pytest -q tests/unit/test_dismiss_stale_bot_reviews.py -k "page_two or dismissal_endpoint or read_only"`;
  `GitLabForge.dismiss_review` raises `ForgeError` naming the MR and the
  review id —
  `pytest -q tests/unit/test_dismiss_stale_bot_reviews.py -k "gitlab_dismiss_review"`;
  the bench's `LocalDiffForge.dismiss_review` refuses like every other
  write —
  `pytest -q tests/unit/test_dismiss_stale_bot_reviews.py -k "local_forge_refuses_dismiss_review"`.
- [ ] AC3 (D1, D4): an `APPROVE` at `H` dismisses the bot's older change
  request with a message naming `H` and the run; a `REQUEST_CHANGES` at
  `H`, and a `REQUEST_CHANGES` downgraded to `COMMENT`, dismiss nothing;
  a run whose only non-blocking verdict is `COMMENT` dismisses; four
  reviewers list the reviews once; a batched review rejected for every
  event with a head set dismisses nothing (D3); a
  `ForgeStateRefusedError` on a dismissal propagates and no later review
  is dismissed (D5); published outside a `usage_run`, the message ends
  `(run unrecorded).` (D4) —
  `pytest -q tests/unit/test_dismiss_stale_bot_reviews.py -k "orchestrator"`.
- [ ] AC4 (G3, D5): a rejected dismissal and a failed listing are
  logged at error level, the next stale review is still dismissed, and
  the run's posted review count is unchanged —
  `pytest -q tests/unit/test_dismiss_stale_bot_reviews.py -k "fails"`.
- [ ] AC5 (G1, G2): end to end through `review pr` and `GitHubForge`
  with a stubbed `gh`: the bot requests changes at head A, a human
  requests changes too, head B is pushed, every reviewer approves at B →
  the bot's review at A is dismissed with a message naming B and the
  run, the human's stays `CHANGES_REQUESTED`; the finding raised at A
  stays open in the ledger, so the team verdict and exit code are still
  `REQUEST_CHANGES` / 2 (D8) —
  `pytest -q tests/integration/test_dismiss_stale_bot_reviews_end_to_end.py`.
- [ ] AC6 (G4, D10): the dismissing identity is the author of the review
  posted in this run, never a configured value; a `repoach.toml` that
  sets `bot_username` to another login dismisses nothing of that login.
  With `bot_username = "maintainer"` and the posted review authored by
  `github-actions[bot]`, the maintainer's change request on an older
  head is kept and the bot's is dismissed; a batched-review response
  without `user` dismisses nothing and logs
  `review_team.stale_reviews_no_posted_author` at error level; the
  GitHub forge reads the posted review's author from that response, and
  the GitLab forge from the created note's `author.username`, `""` when
  absent, never `bot_username` (D13) —
  `pytest -q tests/unit/test_dismiss_stale_bot_reviews.py -k "identity or posted_author"`.
- [ ] AC7 (G2, D11): when the PR head read just before dismissing is no
  longer `H`, nothing is dismissed and
  `review_team.stale_reviews_head_moved` is logged at info level with
  both heads; a head read that fails dismisses nothing and logs
  `review_team.stale_reviews_head_unreadable` at error level —
  `pytest -q tests/unit/test_dismiss_stale_bot_reviews.py -k "newer_head or head_unreadable"`.
- [ ] AC8 (G2, D12): a change request by the posting login whose body
  lacks `REVIEW_BODY_SIGNATURE` is kept, at the selection and through
  `_publish_all`; one that quotes the signature mid-body under another
  last line is kept; the body `_render_review_body` writes carries it —
  `pytest -q tests/unit/test_dismiss_stale_bot_reviews.py -k "signature"`.

## Open Questions

(none)

## History

- 0.1 (2026-12-08): approved (owner pre-approved this backlog item
  2026-12-08). Issue #393.
- 0.2 (2026-12-08): D10, Security, AC6, F10-F11. Independent
  verification found that the configured `bot_username` is read from the
  PR-authored `repoach.toml` in CI, so selecting by it let a PR dismiss a
  maintainer's change request. The orchestrator decided the identity is
  the author the forge reports for the review posted in the run.
- 0.3 (2026-12-08): D11, D12, G2, AC7-AC8, AC2-AC3 widened. Review of
  PR #413 at `17f5bc7`: a slow run at an older head could dismiss a
  newer head's change request (architect), and every `GITHUB_TOKEN`
  workflow posts as `github-actions[bot]`, so the author alone could
  select another workflow's review (sentinel). The orchestrator accepted
  both: re-read the head before dismissing, and require the repoach
  review signature alongside the author.
- 0.4 (2026-12-08): D12 amended (footer `startswith`, not substring),
  D13, A2 restated, AC2/AC3/AC6/AC8 widened. Review of PR #413 at
  `fb62140`/`79101b0`: a quoted signature could spoof D12 (sentinel),
  and `post_review`'s `author` had no stated contract across forges
  (architect, scribe). The orchestrator accepted both.
