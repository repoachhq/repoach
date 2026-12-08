"""SP-REVIEW-DISMISS-STALE-BOT-REVIEWS: a non-blocking verdict dismisses the bot's own stale change requests.

The selection is :func:`~repoach.forge.protocol.stale_change_requests`;
the GitHub surface (``commit_id`` on every listed page, the dismissal
endpoint, the write barrier) runs through :class:`GitHubForge` with a
scripted ``gh``; the posting path runs ``_publish_all`` against
:class:`ReviewsForge`, an in-memory forge holding the pull request's
reviews, whose list of dismissals is the oracle.
"""

from __future__ import annotations

import itertools
import json
from pathlib import Path

import pytest
from structlog.testing import capture_logs

from repoach.forge.github import GhResult, GitHubForge
from repoach.forge.protocol import (
    Comment,
    ForgeError,
    ForgeWriteBarrier,
    ForgeWriteRefusedError,
    PullRequest,
    Review,
    ReviewDraft,
    ReviewThread,
    carries_marker,
    marked_body,
    stale_change_requests,
)
from repoach.providers.usage import usage_run
from repoach.review import orchestrator
from repoach.review.orchestrator import ReviewTeamOrchestrator, TeamOutcome
from repoach.review.reviewer import BotRole, ReviewerOutcome, ReviewVerdict

PR = 7
BOT = "github-actions[bot]"
HUMAN = "maintainer"
OTHER_BOT = "dependabot[bot]"
HEAD_A = "a" * 40
HEAD_B = "b" * 40


def _review(
    review_id: int, *, author: str = BOT, state: str = "CHANGES_REQUESTED", commit: str = HEAD_A
) -> Review:
    return Review(id=review_id, author=author, state=state, commit_sha=commit)


def test_selects_the_bots_change_request_on_an_older_head() -> None:
    """D2: the bot's own ``CHANGES_REQUESTED`` on a commit other than H is selected."""
    stale = _review(1)

    assert stale_change_requests([stale], author=BOT, head_sha=HEAD_B) == [stale]


def test_keeps_a_human_change_request() -> None:
    """G2: a human's change request is never selected."""
    assert stale_change_requests([_review(1, author=HUMAN)], author=BOT, head_sha=HEAD_B) == []


def test_keeps_another_bots_change_request() -> None:
    """G2: a change request from another bot is never selected."""
    assert stale_change_requests([_review(1, author=OTHER_BOT)], author=BOT, head_sha=HEAD_B) == []


def test_keeps_an_already_dismissed_review() -> None:
    """D2: a ``DISMISSED`` review is skipped, so no second dismissal is sent."""
    assert stale_change_requests([_review(1, state="DISMISSED")], author=BOT, head_sha=HEAD_B) == []


def test_keeps_a_change_request_on_the_head() -> None:
    """D2: the bot's change request on H itself still stands."""
    assert stale_change_requests([_review(1, commit=HEAD_B)], author=BOT, head_sha=HEAD_B) == []


def test_keeps_a_review_whose_commit_or_id_is_unreported() -> None:
    """D2: no commit or no id means the review cannot be shown stale: kept."""
    reviews = [_review(1, commit=""), _review(0)]

    assert stale_change_requests(reviews, author=BOT, head_sha=HEAD_B) == []


def test_keeps_everything_without_a_bot_identity_or_a_head() -> None:
    """D2: an empty ``bot_username`` or head selects nothing."""
    reviews = [_review(1, author="")]

    assert stale_change_requests(reviews, author="", head_sha=HEAD_B) == []
    assert stale_change_requests([_review(1)], author=BOT, head_sha="") == []


def test_selects_only_the_stale_ones_of_a_mixed_listing() -> None:
    """D2: of a mixed listing only the bot's change requests on older heads remain, in order."""
    reviews = [
        _review(1),
        _review(2, author=HUMAN),
        _review(3, state="APPROVED"),
        _review(4, commit=HEAD_B),
        _review(5, commit="c" * 40),
        _review(6, state="DISMISSED"),
    ]

    assert [r.id for r in stale_change_requests(reviews, author=BOT, head_sha=HEAD_B)] == [1, 5]


class ScriptedGh(GitHubForge):
    """A :class:`GitHubForge` whose ``gh`` answers from a script and records every call."""

    def __init__(self, tmp_path: Path, *, read_only: bool = False) -> None:
        super().__init__(
            cwd=tmp_path, gh_path="/nonexistent/gh", bot_login=BOT, read_only=read_only
        )
        self.calls: list[tuple[list[str], str | None]] = []
        self.review_pages: list[list[dict[str, object]]] = [[]]
        self.dismissal = GhResult(0, "{}", "", argv=[])
        self.created_review: dict[str, object] = {"id": 77, "user": {"login": BOT}}

    def _run(self, args: list[str], *, input_data: str | None = None) -> GhResult:
        self.calls.append((list(args), input_data))
        if args[:2] == ["pr", "view"]:
            payload = {"headRefName": "feat/x", "baseRefName": "develop", "state": "OPEN"}
            return GhResult(0, json.dumps(payload), "", argv=args)
        if args[:4] == ["api", "--method", "POST", f"repos/:owner/:repo/pulls/{PR}/reviews"]:
            return GhResult(0, json.dumps(self.created_review), "", argv=args)
        if args[:3] == ["api", "--paginate", "--slurp"] and args[3].endswith(
            f"/pulls/{PR}/reviews"
        ):
            return GhResult(0, json.dumps(self.review_pages), "", argv=args)
        if args[:3] == ["api", "--method", "PUT"]:
            return self.dismissal
        raise AssertionError(f"unexpected gh call: {args}")


def _github_review(review_id: int, *, login: str, state: str, commit: str) -> dict[str, object]:
    return {
        "id": review_id,
        "user": {"login": login},
        "state": state,
        "commit_id": commit,
        "body": "",
    }


def test_github_reviews_read_commit_id_on_page_two(tmp_path: Path) -> None:
    """D7, D6: a stale review listed on page 2 carries its commit and is selected."""
    forge = ScriptedGh(tmp_path)
    forge.review_pages = [
        [_github_review(i, login=HUMAN, state="COMMENTED", commit=HEAD_A) for i in range(1, 31)],
        [_github_review(31, login=BOT, state="CHANGES_REQUESTED", commit=HEAD_A)],
    ]

    reviews = forge.reviews(PR)

    assert len(reviews) == 31
    assert reviews[-1].commit_sha == HEAD_A
    assert [r.id for r in stale_change_requests(reviews, author=BOT, head_sha=HEAD_B)] == [31]


def test_github_dismissal_endpoint_sends_the_message_and_dismiss_event(tmp_path: Path) -> None:
    """D6: ``dismiss_review`` is ``PUT pulls/<N>/reviews/<id>/dismissals`` with the message."""
    forge = ScriptedGh(tmp_path)

    forge.dismiss_review(PR, 31, "Superseded at bbbbbbb")

    [(argv, stdin)] = [c for c in forge.calls if c[0][:3] == ["api", "--method", "PUT"]]
    assert argv == [
        "api",
        "--method",
        "PUT",
        f"repos/:owner/:repo/pulls/{PR}/reviews/31/dismissals",
        "--input",
        "-",
    ]
    assert json.loads(stdin or "") == {"message": "Superseded at bbbbbbb", "event": "DISMISS"}


def test_github_dismissal_rejected_raises_forge_error(tmp_path: Path) -> None:
    """D6: a rejected dismissal raises :class:`ForgeError` for the caller to log."""
    forge = ScriptedGh(tmp_path)
    forge.dismissal = GhResult(
        1, "", "gh: Resource not accessible by integration (HTTP 403)", argv=[]
    )

    with pytest.raises(ForgeError):
        forge.dismiss_review(PR, 31, "m")


def test_github_dismissal_is_refused_read_only_before_any_call(tmp_path: Path) -> None:
    """D6: the dismissal is a barrier-guarded write: a read-only forge spawns nothing."""
    forge = ScriptedGh(tmp_path, read_only=True)

    with pytest.raises(ForgeWriteRefusedError):
        forge.dismiss_review(PR, 31, "m")

    assert forge.calls == []
    assert forge.refused_writes == [f"dismiss_review #{PR}"]


def test_github_posted_review_identity_is_the_responses_user_login(tmp_path: Path) -> None:
    """D10: the batched review's author is the ``user.login`` GitHub answers, not ``bot_login``."""
    forge = ScriptedGh(tmp_path)
    forge._bot_login = HUMAN

    posted = forge.post_review(PR, ReviewDraft(verdict="APPROVE", body="ok", commit_sha=HEAD_B))

    assert (posted.id, posted.author) == (77, BOT)


def test_github_posted_review_without_user_has_no_posted_author(tmp_path: Path) -> None:
    """D10: a response with no ``user`` yields an empty author, never the configured login."""
    forge = ScriptedGh(tmp_path)
    forge.created_review = {"id": 77}

    posted = forge.post_review(PR, ReviewDraft(verdict="APPROVE", body="ok", commit_sha=HEAD_B))

    assert (posted.id, posted.author) == (77, "")


class ReviewsForge:
    """An in-memory forge holding the pull request's reviews.

    Attributes:
        listed: The reviews :meth:`reviews` answers with.
        dismissed: Every ``(review_id, message)`` dismissed, in order.
        refuse_dismissal: Review ids whose dismissal raises a 403.
        refuse_listing: When set, :meth:`reviews` raises.
        refuse_verdicts: Verdicts a batched review is rejected for, as
            GitHub rejects a ``GITHUB_TOKEN`` change request.
        bot_username: The configured bot login, which a PR-authored
            ``repoach.toml`` can set.
        posted_authors: The author the forge reports for each posted
            review, in turn; the last one repeats.
        listings: How many times :meth:`reviews` was called.
    """

    name = "github"

    def __init__(self, listed: list[Review]) -> None:
        self.barrier = ForgeWriteBarrier()
        self.bot_username = BOT
        self.posted_authors = [BOT]
        self.listings = 0
        self.listed = listed
        self.dismissed: list[tuple[int, str]] = []
        self.refuse_dismissal: set[int] = set()
        self.refuse_listing = False
        self.refuse_verdicts: set[str] = set()
        self.posted: list[ReviewDraft] = []
        self.conversation: dict[int, Comment] = {}
        self._ids = itertools.count(9000)

    def pull_request(self, number: int) -> PullRequest:
        return PullRequest(number=number)

    def post_review(self, number: int, review: ReviewDraft) -> Review:
        if review.verdict in self.refuse_verdicts:
            raise ForgeError("HTTP 422: GitHub Actions is not permitted to approve pull requests")
        self.posted.append(review)
        author = self.posted_authors[min(len(self.posted), len(self.posted_authors)) - 1]
        return Review(id=next(self._ids), author=author, state=review.verdict, body=review.body)

    def reviews(self, number: int) -> list[Review]:
        self.listings += 1
        if self.refuse_listing:
            raise ForgeError("HTTP 502: Bad Gateway")
        return list(self.listed)

    def dismiss_review(self, number: int, review_id: int, message: str) -> None:
        if review_id in self.refuse_dismissal:
            raise ForgeError("HTTP 403: Resource not accessible by integration")
        self.dismissed.append((review_id, message))

    def post_comment(
        self,
        number: int,
        body: str,
        *,
        path: str | None = None,
        line: int | None = None,
        commit_sha: str | None = None,
    ) -> Comment:
        comment = Comment(id=next(self._ids), author=BOT, body=body, path=path, line=line)
        self.conversation[comment.id] = comment
        return comment

    def find_marked_comment(self, number: int, marker: str) -> Comment | None:
        return next((c for c in self.conversation.values() if carries_marker(c.body, marker)), None)

    def upsert_marked_comment(self, number: int, marker: str, body: str) -> Comment:
        existing = self.find_marked_comment(number, marker)
        if existing is None:
            return self.post_comment(number, marked_body(marker, body))
        edited = existing.model_copy(update={"body": marked_body(marker, body)})
        self.conversation[existing.id] = edited
        return edited

    def comments(self, number: int) -> list[Comment]:
        return []

    def unresolved_threads(self, number: int) -> list[ReviewThread]:
        return []


def _outcome(role: BotRole, verdict: ReviewVerdict) -> ReviewerOutcome:
    return ReviewerOutcome(role=role, verdict=verdict, summary="s", comments=[])


def _publish(
    forge: ReviewsForge, tmp_path: Path, head: str | None, outcomes: list[ReviewerOutcome]
) -> tuple[TeamOutcome, str]:
    """Run the posting path of a review at ``head`` on ``forge``, inside a recorded run.

    Returns:
        The team outcome and the id of the run it was published in.
    """
    db = tmp_path / "review.db"
    orch = ReviewTeamOrchestrator(forge=forge, db_path=db, post_to_github=True, repo_root=tmp_path)
    team = TeamOutcome(
        pr_number=PR, final_verdict=ReviewVerdict.APPROVE, n_blockers=0, n_majors=0, head_sha=head
    )
    with usage_run("review pr", PR) as run:
        orch._publish_all(
            pr_number=PR, outcomes=outcomes, head_sha=head, team=team, resolved_per_role={}
        )
    return team, run.run_id


@pytest.fixture(autouse=True)
def _no_routine(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(orchestrator, "fire_review_routine", lambda *_a, **_k: None)


def test_orchestrator_approve_at_head_dismisses_the_bots_older_change_request(
    tmp_path: Path,
) -> None:
    """D1, D4: APPROVE at B dismisses the bot's change request at A, naming B and the run."""
    forge = ReviewsForge([_review(11), _review(12, author=HUMAN), _review(13, author=OTHER_BOT)])

    _team, run_id = _publish(
        forge, tmp_path, HEAD_B, [_outcome(BotRole.ARCHITECT, ReviewVerdict.APPROVE)]
    )

    assert forge.dismissed == [
        (
            11,
            f"Superseded: repoach review posted a non-blocking verdict at {HEAD_B[:7]} "
            f"(run {run_id}).",
        )
    ]


def test_orchestrator_comment_at_head_dismisses_once_for_the_whole_run(tmp_path: Path) -> None:
    """D1: COMMENT counts as non-blocking; four reviewers list and dismiss once, not four times."""
    forge = ReviewsForge([_review(11)])
    outcomes = [
        _outcome(BotRole.ARCHITECT, ReviewVerdict.COMMENT),
        _outcome(BotRole.SENTINEL, ReviewVerdict.APPROVE),
        _outcome(BotRole.TESTER, ReviewVerdict.REQUEST_CHANGES),
        _outcome(BotRole.SCRIBE, ReviewVerdict.APPROVE),
    ]

    _publish(forge, tmp_path, HEAD_B, outcomes)

    assert [review_id for review_id, _ in forge.dismissed] == [11]


def test_orchestrator_request_changes_at_head_dismisses_nothing(tmp_path: Path) -> None:
    """NG1: a run whose every verdict requests changes dismisses nothing."""
    forge = ReviewsForge([_review(11)])

    _publish(forge, tmp_path, HEAD_B, [_outcome(BotRole.TESTER, ReviewVerdict.REQUEST_CHANGES)])

    assert forge.dismissed == []


def test_orchestrator_request_changes_downgraded_to_comment_dismisses_nothing(
    tmp_path: Path,
) -> None:
    """D1: the reviewer's verdict counts, not the COMMENT event the forge accepted on retry."""
    forge = ReviewsForge([_review(11)])
    forge.refuse_verdicts = {ReviewVerdict.REQUEST_CHANGES.value}

    _publish(forge, tmp_path, HEAD_B, [_outcome(BotRole.TESTER, ReviewVerdict.REQUEST_CHANGES)])

    assert [d.verdict for d in forge.posted] == [ReviewVerdict.COMMENT.value]
    assert forge.dismissed == []


def test_orchestrator_with_no_head_dismisses_nothing(tmp_path: Path) -> None:
    """D3: the per-comment path is not anchored to a head, so it dismisses nothing."""
    forge = ReviewsForge([_review(11)])

    _publish(forge, tmp_path, None, [_outcome(BotRole.ARCHITECT, ReviewVerdict.APPROVE)])

    assert forge.posted and forge.posted[0].commit_sha is None
    assert forge.dismissed == []


def test_orchestrator_dismissal_that_fails_is_logged_and_the_next_one_still_goes(
    tmp_path: Path,
) -> None:
    """D5: a 403 on one dismissal is logged at error level; the next is dismissed; the run goes on."""
    forge = ReviewsForge([_review(11), _review(12, commit="c" * 40)])
    forge.refuse_dismissal = {11}

    with capture_logs() as logs:
        team, _run_id = _publish(
            forge, tmp_path, HEAD_B, [_outcome(BotRole.ARCHITECT, ReviewVerdict.APPROVE)]
        )

    assert [review_id for review_id, _ in forge.dismissed] == [12]
    [failed] = [e for e in logs if e["event"] == "review_team.stale_review_dismiss_failed"]
    assert failed["log_level"] == "error"
    assert (failed["review_id"], failed["commit_sha"]) == (11, HEAD_A)
    assert "HTTP 403" in failed["error"]
    assert team.posted_reviews == 1
    assert team.final_verdict is ReviewVerdict.APPROVE


def test_orchestrator_listing_that_fails_is_logged_and_the_run_goes_on(tmp_path: Path) -> None:
    """D5: an unreadable listing dismisses nothing, is logged at error level, posts as before."""
    forge = ReviewsForge([_review(11)])
    forge.refuse_listing = True

    with capture_logs() as logs:
        team, _run_id = _publish(
            forge, tmp_path, HEAD_B, [_outcome(BotRole.ARCHITECT, ReviewVerdict.APPROVE)]
        )

    assert forge.dismissed == []
    [failed] = [e for e in logs if e["event"] == "review_team.stale_reviews_unreadable"]
    assert failed["log_level"] == "error"
    assert "HTTP 502" in failed["error"]
    assert team.posted_reviews == 1


def test_orchestrator_identity_is_the_posted_reviews_author_not_the_configured_login(
    tmp_path: Path,
) -> None:
    """D10, Security: ``bot_username = "maintainer"`` keeps the maintainer's RC, dismisses the bot's."""
    forge = ReviewsForge([_review(11, author=HUMAN), _review(12)])
    forge.bot_username = HUMAN
    forge.posted_authors = [BOT]

    _publish(forge, tmp_path, HEAD_B, [_outcome(BotRole.ARCHITECT, ReviewVerdict.APPROVE)])

    assert [review_id for review_id, _ in forge.dismissed] == [12]


def test_orchestrator_without_a_posted_author_dismisses_nothing_and_logs_an_error(
    tmp_path: Path,
) -> None:
    """D10: a posted review whose response lacks ``user`` lists and dismisses nothing; error logged."""
    forge = ReviewsForge([_review(11), _review(12, author=HUMAN)])
    forge.bot_username = HUMAN
    forge.posted_authors = [""]

    with capture_logs() as logs:
        team, _run_id = _publish(
            forge, tmp_path, HEAD_B, [_outcome(BotRole.ARCHITECT, ReviewVerdict.APPROVE)]
        )

    assert forge.dismissed == []
    assert forge.listings == 0
    [gap] = [e for e in logs if e["event"] == "review_team.stale_reviews_no_posted_author"]
    assert gap["log_level"] == "error"
    assert gap["authors"] == [""]
    assert team.posted_reviews == 1


def test_orchestrator_with_two_posted_authors_dismisses_nothing(tmp_path: Path) -> None:
    """D10: two clearing reviews reporting different authors leave the identity ambiguous."""
    forge = ReviewsForge([_review(11), _review(12, author=OTHER_BOT)])
    forge.posted_authors = [BOT, OTHER_BOT]
    outcomes = [
        _outcome(BotRole.ARCHITECT, ReviewVerdict.APPROVE),
        _outcome(BotRole.SCRIBE, ReviewVerdict.COMMENT),
    ]

    with capture_logs() as logs:
        _publish(forge, tmp_path, HEAD_B, outcomes)

    assert forge.dismissed == []
    assert forge.listings == 0
    [gap] = [e for e in logs if e["event"] == "review_team.stale_reviews_no_posted_author"]
    assert gap["authors"] == [OTHER_BOT, BOT]
