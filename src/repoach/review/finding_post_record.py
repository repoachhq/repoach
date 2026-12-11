"""Join the comments a review just posted to their findings and record them (SP-FINDING-THREAD-IDS).

The posting path of :mod:`repoach.review.orchestrator` hands over what
the forge answered; this module finds the finding each comment states
(:func:`posted_finding_id`, by fingerprint at the posted head), pairs a
batched review's created comments with their drafts (:func:`pair_posted`)
and writes the ``finding_posts`` rows (:func:`record_posted_comments`).
Before a post, :func:`split_already_threaded` holds back every comment
whose finding already opened a thread at the same head that is still
open or was resolved by the bot or a maintainer
(SP-REVIEW-NO-REPOST-REFUTED 0.3).
It is apart from :mod:`repoach.review.finding_posts` because it reads
the findings bridge, which imports :mod:`repoach.review.thread_context`,
itself a reader of ``finding_posts``.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy.exc import SQLAlchemyError

from ..core.logging import get_logger
from ..forge.protocol import Comment, InlineCommentDraft
from .finding_posts import (
    PROVENANCE_BACKFILL,
    FindingPost,
    FindingPostIntegrityError,
    fetch_finding_posts,
    forge_kind,
    record_finding_post,
    thread_id_of,
)
from .findings import Finding, fetch_findings
from .findings_bridge import comment_to_finding, finding_fingerprint
from .reviewer import BotRole, ReviewComment

_log = get_logger(__name__)


def posted_finding_id(
    rows: Sequence[Finding],
    comment: ReviewComment,
    *,
    role: BotRole,
    pr_number: int,
    head_sha: str,
) -> int | None:
    """The ledger row a posted comment states: same head and fingerprint, its reviewer's first.

    Args:
        rows: The pull request's findings at ``head_sha``.
        comment: The posted reviewer comment.
        role: The reviewer that raised it.
        pr_number: The pull request.
        head_sha: The head it was posted at.

    Returns:
        The newest matching finding id, or ``None`` when the comment was
        never recorded (off the diff).
    """
    probe = comment_to_finding(
        comment, role=role, pr_number=pr_number, head_sha=head_sha, round_n=1
    )
    fingerprint = finding_fingerprint(probe)
    matches = [row for row in rows if finding_fingerprint(row) == fingerprint]
    own = [row for row in matches if row.finder == probe.finder]
    ids = [row.id for row in own or matches if row.id is not None]
    return max(ids) if ids else None


def pair_posted(
    comments: Sequence[ReviewComment],
    drafts: Sequence[InlineCommentDraft],
    created: Sequence[Comment],
) -> list[tuple[ReviewComment, Comment]]:
    """Pair each reviewer comment with the forge comment a batched review created for it.

    ``comments`` and ``drafts`` run in step. A created comment is matched
    on its path, line and body; when the forge rewrote the body, on its
    path and line alone if exactly one unclaimed comment sits there. A
    draft matched by neither is left out, never guessed.

    Args:
        comments: The reviewer comments, in posting order.
        drafts: The drafts sent for them, in the same order.
        created: The comments the forge reports for the review.

    Returns:
        ``(reviewer comment, created comment)`` pairs.
    """
    unclaimed = list(created)
    pairs: list[tuple[ReviewComment, Comment]] = []
    for comment, draft in zip(comments, drafts, strict=False):
        exact = [
            c
            for c in unclaimed
            if c.path == draft.path and c.line == draft.line and c.body == draft.body
        ]
        placed = [c for c in unclaimed if c.path == draft.path and c.line == draft.line]
        chosen = exact[0] if exact else placed[0] if len(placed) == 1 else None
        if chosen is None:
            continue
        unclaimed.remove(chosen)
        pairs.append((comment, chosen))
    return pairs


@dataclass(frozen=True)
class RepostSkip:
    """A thread-opening comment not posted: its finding already has a thread at this head.

    SP-REVIEW-NO-REPOST-REFUTED 0.3 G3: the thread is open, or was
    resolved by the bot or a maintainer (D6).

    Attributes:
        role: The reviewer whose comment was held back.
        file: The comment's file.
        line: The comment's line.
        finding_id: The ``pr_findings`` row the comment states.
        comment_id: The root comment of the thread already on the forge.
        thread_id: Its forge thread handle, when recorded.
        head_sha: The head both the thread and the comment are at.
    """

    role: str
    file: str
    line: int
    finding_id: int
    comment_id: str
    thread_id: str | None
    head_sha: str

    def as_json(self) -> dict[str, object]:
        """The ``repost_skipped`` entry of the ``review pr`` JSON."""
        return {
            "role": self.role,
            "file": self.file,
            "line": self.line,
            "finding_id": self.finding_id,
            "comment_id": self.comment_id,
            "thread_id": self.thread_id,
            "head_sha": self.head_sha,
        }

    def line_text(self) -> str:
        """``repost skipped: <role> <file>:<line> = #<id>, thread <comment> already at <sha7>``."""
        return (
            f"repost skipped: {self.role} {self.file}:{self.line} = #{self.finding_id}, "
            f"thread {self.comment_id} already at {self.head_sha[:7]}"
        )


@dataclass(frozen=True)
class RepostRelease:
    """A comment posted again although its finding has a root post at this head.

    SP-REVIEW-NO-REPOST-REFUTED 0.3 D6: the recorded thread holds no
    repost back because it was resolved by someone who is neither the
    bot nor a maintainer, or because who resolved it could not be read.

    Attributes:
        role: The reviewer whose comment is posted.
        file: The comment's file.
        line: The comment's line.
        finding_id: The ``pr_findings`` row the comment states.
        comment_id: The root comment of the recorded thread.
        reason: Why that thread holds nothing back.
    """

    role: str
    file: str
    line: int
    finding_id: int
    comment_id: str
    reason: str

    def line_text(self) -> str:
        """``repost released: <role> <file>:<line> = #<id>, thread <comment>: <reason>``."""
        return (
            f"repost released: {self.role} {self.file}:{self.line} = #{self.finding_id}, "
            f"thread {self.comment_id}: {self.reason}"
        )


@dataclass(frozen=True)
class RepostSplit:
    """What :func:`split_already_threaded` decided for one reviewer's comments.

    Attributes:
        to_post: The comments to post, in order.
        skipped: One entry per comment held back.
        released: One entry per recorded root thread at the head that
            released a comment posted again; a comment released by
            several roots has one entry per root.
    """

    to_post: list[ReviewComment]
    skipped: list[RepostSkip]
    released: list[RepostRelease]


def split_already_threaded(
    db_path: Path,
    *,
    forge_name: str,
    pr_number: int,
    role: BotRole,
    head_sha: str,
    comments: Sequence[ReviewComment],
    release_reason: Callable[[FindingPost], str | None],
) -> RepostSplit:
    """Hold back every comment whose finding already has a holding thread at ``head_sha``.

    SP-REVIEW-NO-REPOST-REFUTED D1-D3, D6, D7. A comment is joined to its
    finding exactly as :func:`record_posted_comments` joins it after the
    post (:func:`posted_finding_id`). When that finding has a recorded
    root post (``finding_posts``, :attr:`~repoach.review.finding_posts.FindingPost.is_root`)
    whose ``head_sha`` is ``head_sha`` and whose ``forge`` is the kind of
    ``forge_name``, ``release_reason`` is asked about each such post:
    ``None`` means its thread holds the comment back (open, or resolved
    by the bot or a maintainer). A finding released once has two or more
    roots at one head, so the comment is held back when any of them
    holds, and posted again only when every one releases it, each named
    with its reason. A post at another head or on another forge does not
    hold a comment back, nor does a ``backfill`` row (0.7 D9): its
    ``head_sha`` is its finding's head, not the head its thread was
    opened at, so it cannot show the thread is already at ``head_sha``.

    Args:
        db_path: The ledger database.
        forge_name: :attr:`~repoach.forge.protocol.Forge.name` of the
            current run.
        pr_number: The pull / merge request.
        role: The reviewer that raised the comments.
        head_sha: The head the comments would be posted at.
        comments: The reviewer's thread-opening comments, in order.
        release_reason: Why a recorded root post holds nothing back, or
            ``None`` when it does.

    Returns:
        The comments to post, the ones held back and the ones released.

    Raises:
        sqlalchemy.exc.SQLAlchemyError: The findings or posts could not be read.
    """
    rows = [
        finding
        for finding in fetch_findings(db_path, pr_number)
        if finding.head_sha == head_sha and finding.id is not None
    ]
    forge = forge_kind(forge_name)
    roots: dict[int, list[FindingPost]] = {}
    for post in fetch_finding_posts(db_path, pr_number):
        if (
            post.forge == forge
            and post.head_sha == head_sha
            and post.is_root
            and post.provenance != PROVENANCE_BACKFILL
        ):
            roots.setdefault(post.finding_id, []).append(post)
    split = RepostSplit(to_post=[], skipped=[], released=[])
    for comment in comments:
        finding_id = posted_finding_id(
            rows, comment, role=role, pr_number=pr_number, head_sha=head_sha
        )
        threaded = roots.get(finding_id, []) if finding_id is not None else []
        if finding_id is None or not threaded:
            split.to_post.append(comment)
            continue
        judged = [(root, release_reason(root)) for root in threaded]
        holding = next((root for root, reason in judged if reason is None), None)
        if holding is None:
            split.to_post.append(comment)
            split.released.extend(
                RepostRelease(
                    role=role.value,
                    file=comment.file,
                    line=comment.line,
                    finding_id=finding_id,
                    comment_id=root.comment_id,
                    reason=reason,
                )
                for root, reason in judged
                if reason is not None
            )
            continue
        split.skipped.append(
            RepostSkip(
                role=role.value,
                file=comment.file,
                line=comment.line,
                finding_id=finding_id,
                comment_id=holding.comment_id,
                thread_id=holding.thread_id,
                head_sha=head_sha,
            )
        )
    return split


def record_posted_comments(
    db_path: Path,
    *,
    forge_name: str,
    pr_number: int,
    role: BotRole,
    head_sha: str,
    posted: Sequence[tuple[ReviewComment, Comment]],
    review_id: int | None,
) -> int:
    """Write one ``posted`` row per posted comment that states a recorded finding.

    A comment with no finding at ``head_sha`` (off the diff) is skipped;
    one whose forge answer carried no id is skipped and logged
    (``finding_posts.id_unparseable``); a refused or failed write is
    logged (``finding_posts.write_failed``) and the next one is tried.

    Args:
        db_path: The ledger database.
        forge_name: ``github`` or ``gitlab``.
        pr_number: The pull / merge request.
        role: The reviewer that posted the comments.
        head_sha: The head they were posted at.
        posted: ``(reviewer comment, created comment)`` pairs.
        review_id: The GitHub batched review id, when any.

    Returns:
        The number of rows written.

    Raises:
        sqlalchemy.exc.SQLAlchemyError: The findings could not be read.
            Only that read propagates: a failed row write is logged and
            not counted, and the next comment is tried.
    """
    forge = forge_kind(forge_name)
    if forge is None:
        _log.warning("finding_posts.forge_unrecorded", pr_number=pr_number, forge=forge_name)
        return 0
    rows = [
        finding
        for finding in fetch_findings(db_path, pr_number)
        if finding.head_sha == head_sha and finding.id is not None
    ]
    written = 0
    for comment, created in posted:
        finding_id = posted_finding_id(
            rows, comment, role=role, pr_number=pr_number, head_sha=head_sha
        )
        if finding_id is None:
            continue
        if created.id <= 0:
            _log.warning(
                "finding_posts.id_unparseable",
                pr_number=pr_number,
                finding_id=finding_id,
                file=comment.file,
                line=comment.line,
            )
            continue
        post = FindingPost(
            finding_id=finding_id,
            pr_number=pr_number,
            forge=forge,
            head_sha=head_sha,
            comment_id=str(created.id),
            thread_id=thread_id_of(forge, created),
            review_id=str(review_id) if review_id and forge == "github" else None,
            in_reply_to=str(created.in_reply_to) if created.in_reply_to else None,
        )
        try:
            record_finding_post(db_path, post)
        except (FindingPostIntegrityError, SQLAlchemyError) as exc:
            _log.warning(
                "finding_posts.write_failed",
                pr_number=pr_number,
                finding_id=finding_id,
                comment_id=post.comment_id,
                error=str(exc)[:200],
            )
            continue
        written += 1
    return written
