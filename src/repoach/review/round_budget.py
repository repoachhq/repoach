"""The round budget of a pull request (SP-REVIEW-ROUND-BUDGET).

A review bot can raise a new finding on every push, so a pull request can
loop through review and fix rounds without end. This module bounds that
loop with ``[review].max_rounds``.

A fix round is a push that a review then reviewed. The count is never
kept in memory: it is the distinct reviewed heads, plus the head under
review, minus the opening review. The reviewed heads are the union of two
durable sources (0.3 D1b): the ledger's completed review runs
(``pr_review_runs``), and the ``round_budget.reviewed_heads`` the bot's
archive comment carries. A CI job starts from an empty ledger, so the
archive is what carries the count from one workflow run to the next; it
is read only when the trusted bot identity wrote it, and every JSON fence
of it is united, so text quoted into the comment can only add heads
(spend the budget sooner), never refund one. The list written back is
bounded at :data:`ARCHIVE_HEADS_MAX`, the most recent heads; since
``max_rounds`` is at most :data:`~repoach.project.config.MAX_ROUNDS_CEILING`,
a truncated list still counts at least ``max_rounds``: once spent, always
spent.

Both values the budget depends on come from the one trusted seam,
:mod:`repoach.review.base_config` (0.4 D2b): ``max_rounds`` and the bot
identity the archive is trusted with are read from ``repoach.toml`` at
the pull request's base, never from its checkout, since in CI the review
runs from the PR's own tree and a pull request must neither raise its
budget nor rename the bot to hide the archive. For the same reason the
archive is read from the conversation comments and filtered here, not
through ``find_marked_comment``, whose filter is the identity the forge
was built with from the checkout. An empty identity reads no archive and
says so (0.4 D9).

The budget is *spent* once the rounds used reach ``max_rounds`` or cannot
be counted: the Coder then refuses to push. It is *exhausted* when it is
spent on a known count and the review still leaves blocking findings: the
review then escalates through its dossier seam. Firing the dossier is the
caller's job; this module reads and decides only.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from pydantic import BaseModel, ConfigDict
from sqlalchemy import create_engine, select

from ..core.logging import get_logger
from ..forge import ARCHIVE_MARKER, Forge
from ..forge.protocol import carries_marker, trusted
from ..project.config import DEFAULT_MAX_ROUNDS
from .base_config import trusted_base_config, trusted_bot_username
from .findings import init_findings_schema, pr_review_runs

_log = get_logger(__name__)

__all__ = [
    "ARCHIVE_HEADS_MAX",
    "DEFAULT_MAX_ROUNDS",
    "DOSSIER_KIND",
    "ForeignArchiveError",
    "RoundBudget",
    "archive_heads",
    "assess_round_budget",
    "fetch_reviewed_heads",
    "heads_in_archive",
    "read_max_rounds",
    "read_round_budget",
    "round_budget_dossier",
]

SETTING = "[review].max_rounds"
"""How every operator-facing line names the setting."""

DOSSIER_KIND = "round_budget_exhausted"
"""The ``kind`` of the escalation dossier, beside ``proposed_escalation``."""

ARCHIVE_HEADS_MAX = 101
"""How many reviewed heads the archive keeps, the most recent: one more than the ``max_rounds`` ceiling."""

SOURCE_ARCHIVE = "archive+ledger"
"""The count's source when the archive is trusted: the archive's heads united with the ledger's."""

SOURCE_LEDGER = "ledger"
"""The count's source when no bot identity is known: the ledger alone (0.4 D9)."""

NO_IDENTITY_LINE = (
    "round budget: counted from the ledger alone: no bot identity to trust the archive "
    "with (set [review].bot_username in repoach.toml on the base branch)"
)
"""The line naming a count that could not read the archive for want of an identity."""


ARCHIVE_UNCOUNTED = "the archive comment could not be counted"
"""The published reason of an archive failure, in place of the exception's message."""

LEDGER_UNREAD = "the ledger could not be read"
"""The published reason of a ledger failure, in place of the exception's message."""


class ForeignArchiveError(Exception):
    """A marked comment the forge would rewrite, written by an identity the base does not trust (0.5 D1b).

    The archive write edits, and deletes the extra copies of, the marked
    comments the forge's own identity trusts. When the base's identity
    does not trust one of them, its heads were never counted, so the
    count is unknown and the run must not rewrite the archive.
    """


_JSON_FENCE = re.compile(r"```json\s*(\{.*?\})\s*```", re.DOTALL)
_SHA = re.compile(r"[0-9a-f]{7,64}")


class RoundBudget(BaseModel):
    """The round budget of a pull request at one head.

    Attributes:
        max_rounds: The budget configured at the pull request's base.
        rounds_used: Fix rounds used, counting the head under review;
            None when the count could not be read.
        reviewed_heads: The distinct reviewed heads, oldest first, the
            head under review last when it is new; at most
            :data:`ARCHIVE_HEADS_MAX`, the most recent.
        head_is_new: True when no review of the pull request was recorded
            at the head before this one.
        blocking: True when the review leaves open blocking findings.
        archive_read: False when the archive comment could not be read:
            its heads are then missing here, so the caller must not
            rewrite it.
        bot_username: The identity the archive was trusted with, read at
            the base; empty when none is known and no archive was read.
        head_archived: True when the trusted archive already listed the
            head under review: a published run at that head escalated
            already, if it was due.
        error: Why the count is unknown; empty when it is known. It is
            published (review JSON, archive comment), so a read failure
            puts the exception's type and a fixed reason here, never its
            message, which may carry a path or SQL; the log has that.
    """

    model_config = ConfigDict(frozen=True)

    max_rounds: int
    rounds_used: int | None
    reviewed_heads: list[str]
    head_is_new: bool
    blocking: bool
    archive_read: bool = True
    bot_username: str = ""
    head_archived: bool = False
    error: str = ""

    @property
    def known(self) -> bool:
        """Whether the count was read."""
        return self.rounds_used is not None

    @property
    def source(self) -> str:
        """Where the reviewed heads came from: :data:`SOURCE_ARCHIVE` or :data:`SOURCE_LEDGER`."""
        return SOURCE_ARCHIVE if self.bot_username else SOURCE_LEDGER

    @property
    def escalation_due(self) -> bool:
        """Whether this head has not escalated yet (0.4 D5).

        With a known identity the key is the trusted archive: a head it
        does not list yet was never published by a run, so a run whose
        archive write failed leaves the fire to the next one. With none,
        the archive is not read and the key is the ledger's ``head_is_new``.
        """
        if self.bot_username:
            return not self.head_archived
        return self.head_is_new

    @property
    def spent(self) -> bool:
        """Whether the Coder must refuse to push: no round left, or no known count."""
        if self.rounds_used is None:
            return True
        return self.rounds_used >= self.max_rounds

    @property
    def exhausted(self) -> bool:
        """Whether the review escalates: a known count past the budget, still blocking."""
        return self.known and self.spent and self.blocking

    def exhausted_line(self) -> str:
        """Return the sentence naming an exhausted budget, or the unknown one.

        Returns:
            The line the Coder reports when it refuses to push.
        """
        if not self.known:
            return (
                f"round budget unknown ({self.error}); "
                "the Coder refuses to push without a known count"
            )
        return (
            f"round budget exhausted: {self.rounds_used} of {self.max_rounds} fix rounds used "
            f"({SETTING} = {self.max_rounds}); the Coder will not push again; "
            "a human decides the next step"
        )

    def lines(self) -> list[str]:
        """Return the operator lines: the count, then the exhaustion sentence when exhausted.

        Returns:
            The count line (``round budget: unknown (...)`` when the count
            could not be read), the exhaustion sentence when exhausted, and
            :data:`NO_IDENTITY_LINE` when the archive was not read for want
            of a bot identity.
        """
        if not self.known:
            lines = [f"round budget: unknown ({self.error})"]
        else:
            lines = [
                f"round budget: {self.rounds_used} of {self.max_rounds} fix rounds used ({SETTING})"
            ]
            if self.exhausted:
                lines.append(self.exhausted_line())
        if self.source == SOURCE_LEDGER:
            lines.append(NO_IDENTITY_LINE)
        return lines

    def section_lines(self) -> list[str]:
        """Return the lines of the archive's ``## Round budget`` section; empty for none.

        The section is written when the budget is exhausted, and whenever
        the count comes from the ledger alone, so a budget that cannot
        read its archive is never silent there.

        Returns:
            :meth:`lines`, or nothing.
        """
        if self.exhausted or self.source == SOURCE_LEDGER:
            return self.lines()
        return []

    def as_json(self) -> dict[str, object]:
        """Return the ``round_budget`` object of the review JSON and the archive.

        ``reviewed_heads`` is what the next run reads back from the
        archive (D1b), so it is written on every run.

        Returns:
            The budget, its count, its state, its source and its error.
        """
        return {
            "max_rounds": self.max_rounds,
            "rounds_used": self.rounds_used,
            "reviewed_heads": list(self.reviewed_heads),
            "spent": self.spent,
            "exhausted": self.exhausted,
            "source": self.source,
            "bot_username": self.bot_username,
            "error": self.error,
        }


def fetch_reviewed_heads(db_path: Path, pr_number: int) -> list[str]:
    """Return the distinct heads of a pull request's completed review runs, oldest first.

    Args:
        db_path: The findings ledger database.
        pr_number: The pull request.

    Returns:
        Each head once, in the order its first completed run was stored.
    """
    init_findings_schema(db_path)
    engine = create_engine(f"sqlite:///{db_path}")
    stmt = (
        select(pr_review_runs.c.head_sha)
        .where(pr_review_runs.c.pr_number == pr_number)
        .order_by(pr_review_runs.c.id)
    )
    try:
        with engine.connect() as conn:
            rows = conn.execute(stmt).scalars().all()
    finally:
        engine.dispose()
    return list(dict.fromkeys(str(head) for head in rows if head))


def heads_in_archive(body: str) -> list[str]:
    """Return the reviewed heads an archive comment's JSON fences carry, each once, in order.

    Every fence is read and united, and a value that is not a lowercase
    hexadecimal SHA is dropped: quoted text can only add heads. A fence
    that is not JSON, or carries no ``round_budget.reviewed_heads`` list,
    adds nothing.

    Args:
        body: The archive comment's body.

    Returns:
        The heads, oldest first as the archive listed them.
    """
    heads: list[str] = []
    for match in _JSON_FENCE.finditer(body):
        try:
            payload = json.loads(match.group(1))
        except json.JSONDecodeError as exc:
            _log.info("round_budget.archive_fence_not_json", error=str(exc)[:120])
            continue
        budget = payload.get("round_budget") if isinstance(payload, dict) else None
        listed = budget.get("reviewed_heads") if isinstance(budget, dict) else None
        if isinstance(listed, list):
            heads.extend(h for h in listed if isinstance(h, str) and _SHA.fullmatch(h))
    return list(dict.fromkeys(heads))


def archive_heads(forge: Forge, pr_number: int, *, bot_username: str) -> list[str]:
    """Return the reviewed heads of the bot's archive comments on a pull request.

    The conversation comments are listed and filtered here, never through
    ``find_marked_comment``: that one keeps the comments of the identity
    the forge was built with, which in CI is the PR checkout's (0.4 D2b).
    A comment counts when ``ARCHIVE_MARKER`` opens it and ``bot_username``
    wrote it. Another author is ignored (and logged) unless the forge's
    own identity trusts it: the archive write would then edit or delete a
    comment whose heads were never counted, so it raises instead (0.5
    D1b). Every such
    comment is united, oldest first: a forge built with another identity
    posts a new copy instead of editing the old one, and the oldest copy
    alone would miss the newest heads.

    Args:
        forge: The forge hosting the pull request.
        pr_number: The pull request.
        bot_username: The trusted identity, read at the base; empty trusts
            nobody and lists nothing.

    Returns:
        The heads, oldest first; empty when there is no trusted archive.

    Raises:
        ForgeError: The comments could not be listed.
        ForeignArchiveError: A marked comment the forge trusts was written
            by an identity the base does not trust.
    """
    if not bot_username:
        return []
    heads: list[str] = []
    marked = [
        c for c in forge.conversation_comments(pr_number) if carries_marker(c.body, ARCHIVE_MARKER)
    ]
    for comment in sorted(marked, key=lambda c: c.id):
        if not trusted(bot_username, comment.author):
            if forge.is_trusted_author(comment):
                raise ForeignArchiveError(
                    f"marked comment {comment.id} by {comment.author[:80]!r} is one the archive "
                    f"write would replace, but the base trusts {bot_username!r}"
                )
            _log.warning(
                "round_budget.archive_untrusted_author",
                pr_number=pr_number,
                author=comment.author[:80],
                consequence="its heads are ignored",
            )
            continue
        heads.extend(heads_in_archive(comment.body))
    return list(dict.fromkeys(heads))


def read_max_rounds(root: Path, base: str | None) -> int:
    """Read ``[review].max_rounds`` at the base revision, through the trusted seam; never raises.

    Never reads the checkout: the pull request's own file would let it
    raise its own budget. No base, no file at the base, or a file that
    does not parse there is :data:`DEFAULT_MAX_ROUNDS`, logged with why
    (:func:`~repoach.review.base_config.trusted_base_config`).

    Args:
        root: Any checkout of the repository.
        base: The base revision (the resolved base tip); None when unknown.

    Returns:
        The budget.
    """
    return trusted_base_config(root, base).config.review.max_rounds


def assess_round_budget(
    reviewed_heads: list[str],
    *,
    head_sha: str,
    max_rounds: int,
    blocking: bool,
    bot_username: str = "",
    archived_heads: list[str] | None = None,
) -> RoundBudget:
    """Count the fix rounds at ``head_sha`` and judge them against ``max_rounds``.

    Args:
        reviewed_heads: The distinct heads already reviewed, oldest first.
        head_sha: The head under review; empty when it must not be counted.
        max_rounds: The configured budget.
        blocking: Whether the review leaves open blocking findings.
        bot_username: The identity the archive was trusted with; empty
            when no archive was read.
        archived_heads: The heads the trusted archive listed.

    Returns:
        The :class:`RoundBudget` at the head; its ``reviewed_heads`` keep
        the :data:`ARCHIVE_HEADS_MAX` most recent, the count is taken first.
    """
    heads = list(dict.fromkeys(reviewed_heads))
    head_is_new = bool(head_sha) and head_sha not in heads
    if head_is_new:
        heads.append(head_sha)
    return RoundBudget(
        max_rounds=max_rounds,
        rounds_used=max(0, len(heads) - 1),
        reviewed_heads=heads[-ARCHIVE_HEADS_MAX:],
        head_is_new=head_is_new,
        blocking=blocking,
        bot_username=bot_username,
        head_archived=bool(head_sha) and head_sha in (archived_heads or []),
    )


def read_round_budget(
    db_path: Path,
    pr_number: int,
    *,
    head_sha: str,
    forge: Forge,
    root: Path,
    base: str | None,
    blocking: bool,
) -> RoundBudget:
    """Read the budget at the base and the reviewed heads from the archive and the ledger; never raises.

    A ledger or archive read failure is logged with its exception's full
    message (the budget's ``error`` names only its type) and
    returns an unknown count, which is spent (the Coder refuses) but not
    exhausted (the review fires nothing): an unknown count is never a
    free round. The heads that could be read are kept, so a run that
    rewrites the archive never erases the ones it holds; when the archive
    itself could not be read, ``archive_read`` is False and the caller
    does not rewrite it.

    The base is read once, through the trusted seam, for both values it
    controls: ``max_rounds`` and the bot identity the archive is trusted
    with (0.4 D2b). With no identity the archive is not read, and the
    budget says so (0.4 D9). An unknown base (none, unresolvable, or an
    unparsable ``repoach.toml``) knows neither value: the count is
    unknown and the archive neither read nor rewritten (0.5 D2b), since
    the default identity could miss the base's real archive and the
    write would then replace it with fewer heads.

    Args:
        db_path: The findings ledger database.
        pr_number: The pull request.
        head_sha: The head under review; empty when it must not be counted.
        forge: The forge hosting the pull request (its archive comment).
        root: Any checkout of the repository, to read the base from.
        base: The pull request's base revision; None when unknown.
        blocking: Whether the review leaves open blocking findings.

    Returns:
        The :class:`RoundBudget` at the head.
    """
    base_config = trusted_base_config(root, base)
    max_rounds = base_config.config.review.max_rounds
    bot_username = trusted_bot_username(base_config, forge_name=forge.name, root=root)
    if not bot_username:
        _log.warning(
            "round_budget.no_bot_identity",
            pr_number=pr_number,
            forge=forge.name,
            consequence="the archive is not read; the count is the ledger alone",
        )
    errors: list[str] = []
    archived: list[str] = []
    archive_read = True
    if not base_config.known:
        archive_read = False
        errors.append(f"base: {base_config.reason}")
        _log.warning(
            "round_budget.base_unknown",
            pr_number=pr_number,
            reason=base_config.reason,
            consequence="the count is unknown; the archive is neither read nor rewritten",
        )
    else:
        try:
            archived = archive_heads(forge, pr_number, bot_username=bot_username)
        except Exception as exc:
            archive_read = False
            errors.append(f"archive: {type(exc).__name__}: {ARCHIVE_UNCOUNTED}")
            _log.warning(
                "round_budget.archive_unreadable",
                pr_number=pr_number,
                exc=type(exc).__name__,
                message=str(exc),
            )
    ledger: list[str] = []
    try:
        ledger = fetch_reviewed_heads(db_path, pr_number)
    except Exception as exc:
        errors.append(f"ledger: {type(exc).__name__}: {LEDGER_UNREAD}")
        _log.warning(
            "round_budget.ledger_unreadable",
            pr_number=pr_number,
            exc=type(exc).__name__,
            message=str(exc),
        )
    budget = assess_round_budget(
        [*archived, *ledger],
        head_sha=head_sha,
        max_rounds=max_rounds,
        blocking=blocking,
        bot_username=bot_username,
        archived_heads=archived,
    )
    if not errors:
        return budget
    return budget.model_copy(
        update={"rounds_used": None, "archive_read": archive_read, "error": "; ".join(errors)}
    )


def round_budget_dossier(
    budget: RoundBudget, *, pr_number: int, head_sha: str, open_blocking_ids: list[int]
) -> dict[str, object]:
    """Assemble the escalation payload of an exhausted budget.

    Args:
        budget: The exhausted budget.
        pr_number: The pull request.
        head_sha: The head whose review found it exhausted.
        open_blocking_ids: The findings still blocking at that head.

    Returns:
        A JSON-serialisable dict; ``kind`` is :data:`DOSSIER_KIND`.
    """
    return {
        "kind": DOSSIER_KIND,
        "pr_number": pr_number,
        "head_sha": head_sha,
        "max_rounds": budget.max_rounds,
        "rounds_used": budget.rounds_used,
        "reviewed_heads": list(budget.reviewed_heads),
        "open_blocking_ids": list(open_blocking_ids),
        "message": budget.exhausted_line(),
    }
