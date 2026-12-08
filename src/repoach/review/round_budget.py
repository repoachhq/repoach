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
is read only when the forge's configured bot identity wrote it, and every
JSON fence of it is united, so text quoted into the comment can only add
heads (spend the budget sooner), never refund one. The list written back
is bounded at :data:`ARCHIVE_HEADS_MAX`, the most recent heads; since
``max_rounds`` is at most :data:`~repoach.project.config.MAX_ROUNDS_CEILING`,
a truncated list still counts at least ``max_rounds``: once spent, always
spent.

``max_rounds`` is read from ``repoach.toml`` at the pull request's base
(0.3 D2b), never from its checkout: in CI the review runs from the PR's
own tree, and a pull request must not raise its own budget. No base, no
file there, or a file that does not parse is the default, never the PR's
value.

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
from ..project.config import DEFAULT_MAX_ROUNDS, ConfigError, parse_project_config
from .findings import init_findings_schema, pr_review_runs
from .generated_git import blob_at

_log = get_logger(__name__)

__all__ = [
    "ARCHIVE_HEADS_MAX",
    "DEFAULT_MAX_ROUNDS",
    "DOSSIER_KIND",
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

CONFIG_FILE = "repoach.toml"
"""The project configuration, read at the base revision."""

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
        error: Why the count is unknown; empty when it is known.
    """

    model_config = ConfigDict(frozen=True)

    max_rounds: int
    rounds_used: int | None
    reviewed_heads: list[str]
    head_is_new: bool
    blocking: bool
    archive_read: bool = True
    error: str = ""

    @property
    def known(self) -> bool:
        """Whether the count was read."""
        return self.rounds_used is not None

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
            One or two lines; one ``round budget: unknown (...)`` line
            when the count could not be read.
        """
        if not self.known:
            return [f"round budget: unknown ({self.error})"]
        lines = [
            f"round budget: {self.rounds_used} of {self.max_rounds} fix rounds used ({SETTING})"
        ]
        if self.exhausted:
            lines.append(self.exhausted_line())
        return lines

    def as_json(self) -> dict[str, object]:
        """Return the ``round_budget`` object of the review JSON and the archive.

        ``reviewed_heads`` is what the next run reads back from the
        archive (D1b), so it is written on every run.

        Returns:
            The budget, its count, its state and its error.
        """
        return {
            "max_rounds": self.max_rounds,
            "rounds_used": self.rounds_used,
            "reviewed_heads": list(self.reviewed_heads),
            "spent": self.spent,
            "exhausted": self.exhausted,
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


def archive_heads(forge: Forge, pr_number: int) -> list[str]:
    """Return the reviewed heads of the bot's archive comment on a pull request.

    The comment counts only when ``forge.is_trusted_author`` holds: the
    configured bot identity wrote it. Any other author is ignored (and
    logged), as is a missing comment.

    Args:
        forge: The forge hosting the pull request.
        pr_number: The pull request.

    Returns:
        The heads, oldest first; empty when there is no trusted archive.

    Raises:
        ForgeError: The comments could not be listed.
    """
    comment = forge.find_marked_comment(pr_number, ARCHIVE_MARKER)
    if comment is None:
        return []
    if not forge.is_trusted_author(comment):
        _log.warning(
            "round_budget.archive_untrusted_author",
            pr_number=pr_number,
            author=comment.author[:80],
            consequence="its heads are ignored",
        )
        return []
    return heads_in_archive(comment.body)


def read_max_rounds(root: Path, base: str | None) -> int:
    """Read ``[review].max_rounds`` from ``repoach.toml`` at the base revision; never raises.

    Never reads the checkout: the pull request's own file would let it
    raise its own budget. No base, no file at the base, or a file that
    does not parse there is :data:`DEFAULT_MAX_ROUNDS`, logged with why.

    Args:
        root: Any checkout of the repository.
        base: The base revision (the resolved base tip); None when unknown.

    Returns:
        The budget.
    """
    if not base:
        _log.info("round_budget.max_rounds_default", reason="no base revision")
        return DEFAULT_MAX_ROUNDS
    blob = blob_at(root, base, CONFIG_FILE)
    if blob is None:
        _log.info("round_budget.max_rounds_default", base=base[:40], reason="no file at the base")
        return DEFAULT_MAX_ROUNDS
    try:
        config = parse_project_config(blob.decode("utf-8"), Path(f"{base}:{CONFIG_FILE}"))
    except (ConfigError, UnicodeDecodeError) as exc:
        _log.warning(
            "round_budget.max_rounds_default",
            base=base[:40],
            reason="the base file does not parse",
            exc=type(exc).__name__,
            message=str(exc)[:200],
        )
        return DEFAULT_MAX_ROUNDS
    return config.review.max_rounds


def assess_round_budget(
    reviewed_heads: list[str], *, head_sha: str, max_rounds: int, blocking: bool
) -> RoundBudget:
    """Count the fix rounds at ``head_sha`` and judge them against ``max_rounds``.

    Args:
        reviewed_heads: The distinct heads already reviewed, oldest first.
        head_sha: The head under review; empty when it must not be counted.
        max_rounds: The configured budget.
        blocking: Whether the review leaves open blocking findings.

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

    A ledger or archive read failure is logged with its exception and
    returns an unknown count, which is spent (the Coder refuses) but not
    exhausted (the review fires nothing): an unknown count is never a
    free round. The heads that could be read are kept, so a run that
    rewrites the archive never erases the ones it holds; when the archive
    itself could not be read, ``archive_read`` is False and the caller
    does not rewrite it.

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
    max_rounds = read_max_rounds(root, base)
    errors: list[str] = []
    archived: list[str] = []
    archive_read = True
    try:
        archived = archive_heads(forge, pr_number)
    except Exception as exc:
        archive_read = False
        errors.append(f"archive: {type(exc).__name__}: {str(exc)[:120]}")
        _log.warning(
            "round_budget.archive_unreadable",
            pr_number=pr_number,
            exc=type(exc).__name__,
            message=str(exc)[:200],
        )
    ledger: list[str] = []
    try:
        ledger = fetch_reviewed_heads(db_path, pr_number)
    except Exception as exc:
        errors.append(f"ledger: {type(exc).__name__}: {str(exc)[:120]}")
        _log.warning(
            "round_budget.ledger_unreadable",
            pr_number=pr_number,
            exc=type(exc).__name__,
            message=str(exc)[:200],
        )
    budget = assess_round_budget(
        [*archived, *ledger], head_sha=head_sha, max_rounds=max_rounds, blocking=blocking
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
