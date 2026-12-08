"""The round budget of a pull request (SP-REVIEW-ROUND-BUDGET).

A review bot can raise a new finding on every push, so a pull request can
loop through review and fix rounds without end. This module bounds that
loop with ``[review].max_rounds``.

A fix round is a push that a review then reviewed. The count is read from
the ledger, never kept in memory: the distinct heads of the pull request's
completed review runs (``pr_review_runs``), plus the head under review,
minus the opening review. The rows survive restarts, travel with the
ledger and carry no forge vocabulary, so the count is the same whichever
forge hosts the pull request and whoever pushed the head.

The budget is *spent* once the rounds used reach ``max_rounds`` or cannot
be counted: the Coder then refuses to push. It is *exhausted* when it is
spent on a known count and the review still leaves blocking findings: the
review then escalates through its dossier seam. Firing the dossier is the
caller's job; this module reads and decides only.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, ConfigDict
from sqlalchemy import create_engine, select

from ..core.logging import get_logger
from ..core.paths import project_root
from ..project.config import DEFAULT_MAX_ROUNDS, load_project_config
from .findings import init_findings_schema, pr_review_runs

_log = get_logger(__name__)

__all__ = [
    "DEFAULT_MAX_ROUNDS",
    "DOSSIER_KIND",
    "RoundBudget",
    "assess_round_budget",
    "fetch_reviewed_heads",
    "read_round_budget",
    "round_budget_dossier",
]

SETTING = "[review].max_rounds"
"""How every operator-facing line names the setting."""

DOSSIER_KIND = "round_budget_exhausted"
"""The ``kind`` of the escalation dossier, beside ``proposed_escalation``."""


class RoundBudget(BaseModel):
    """The round budget of a pull request at one head.

    Attributes:
        max_rounds: The configured budget; None when the configuration
            could not be read.
        rounds_used: Fix rounds used, counting the head under review;
            None when the count could not be read.
        reviewed_heads: The distinct reviewed heads, oldest first, the
            head under review last when it is new.
        head_is_new: True when no completed run of the pull request was
            stored at the head before this one.
        blocking: True when the review leaves open blocking findings.
        error: Why the budget is unknown; empty when it is known.
    """

    model_config = ConfigDict(frozen=True)

    max_rounds: int | None
    rounds_used: int | None
    reviewed_heads: list[str]
    head_is_new: bool
    blocking: bool
    error: str = ""

    @property
    def known(self) -> bool:
        """Whether both the budget and the count were read."""
        return self.max_rounds is not None and self.rounds_used is not None

    @property
    def spent(self) -> bool:
        """Whether the Coder must refuse to push: no round left, or no known count."""
        if self.max_rounds is None or self.rounds_used is None:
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
            when the budget could not be read.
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


def assess_round_budget(
    reviewed_heads: list[str], *, head_sha: str, max_rounds: int, blocking: bool
) -> RoundBudget:
    """Count the fix rounds at ``head_sha`` and judge them against ``max_rounds``.

    Args:
        reviewed_heads: The distinct heads already reviewed, oldest first.
        head_sha: The head under review; empty when unknown, then not counted.
        max_rounds: The configured budget.
        blocking: Whether the review leaves open blocking findings.

    Returns:
        The :class:`RoundBudget` at the head.
    """
    heads = list(dict.fromkeys(reviewed_heads))
    head_is_new = bool(head_sha) and head_sha not in heads
    if head_is_new:
        heads.append(head_sha)
    return RoundBudget(
        max_rounds=max_rounds,
        rounds_used=max(0, len(heads) - 1),
        reviewed_heads=heads,
        head_is_new=head_is_new,
        blocking=blocking,
    )


def read_round_budget(
    db_path: Path, pr_number: int, *, head_sha: str, config_root: Path, blocking: bool
) -> RoundBudget:
    """Read the budget from ``repoach.toml`` and the count from the ledger; never raises.

    A configuration or ledger failure is logged with its exception and
    returns an unknown budget, which is spent (the Coder refuses) but not
    exhausted (the review fires nothing): an unknown count is never a
    free round.

    Args:
        db_path: The findings ledger database.
        pr_number: The pull request.
        head_sha: The head under review.
        config_root: Where ``repoach.toml`` is read from (the trusted checkout).
        blocking: Whether the review leaves open blocking findings.

    Returns:
        The :class:`RoundBudget` at the head.
    """
    try:
        max_rounds = load_project_config(project_root(config_root)).review.max_rounds
        heads = fetch_reviewed_heads(db_path, pr_number)
    except Exception as exc:
        _log.warning(
            "round_budget.unreadable",
            pr_number=pr_number,
            exc=type(exc).__name__,
            message=str(exc)[:200],
        )
        return RoundBudget(
            max_rounds=None,
            rounds_used=None,
            reviewed_heads=[],
            head_is_new=False,
            blocking=blocking,
            error=f"{type(exc).__name__}: {str(exc)[:160]}",
        )
    return assess_round_budget(heads, head_sha=head_sha, max_rounds=max_rounds, blocking=blocking)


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
