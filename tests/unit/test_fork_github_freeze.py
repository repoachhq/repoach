"""Acceptance tests for the fork `.github/**` freeze in the pure gate."""

from __future__ import annotations

from pathlib import Path

from repoach.forge import Diff, ForgeError
from repoach.review.auto_merge import decide_at_head
from repoach.review.findings import record_review_integrity
from repoach.review.merge_gate import MergeDecision, MergeFacts

_HEAD = "fork_head_sha"


class _DiffForge:
    """Minimal read-only forge boundary for the shared gate decision."""

    def __init__(self, diff: str | ForgeError) -> None:
        self._diff = diff
        self.diff_calls = 0

    def diff(self, number: int) -> Diff:
        """Return the configured diff or raise its configured forge error."""
        self.diff_calls += 1
        if isinstance(self._diff, ForgeError):
            raise self._diff
        return Diff(text=self._diff)

    def unresolved_threads(self, number: int) -> list[object]:
        """Report no open review threads."""
        return []


def _diff(*headers: str) -> str:
    """Build the smallest git diff carrying the supplied headers."""
    return "\n".join(headers) + "\n"


def _decide(
    tmp_path: Path,
    forge: _DiffForge,
    *,
    cross_repository: bool,
) -> tuple[str, MergeFacts, MergeDecision]:
    """Decide a complete, green review at the supplied head."""
    db = tmp_path / "findings.db"
    record_review_integrity(db, pr_number=1, head_sha=_HEAD, n_reviewers=4, n_unparsed=0)
    result: tuple[str, MergeFacts, MergeDecision] = decide_at_head(
        1,
        forge=forge,
        db=db,
        ci_green=True,
        cross_repository=cross_repository,
        repo_root=tmp_path,
        head_sha=_HEAD,
    )
    return result


def test_fork_pr_touching_github_workflow_or_affected_table_is_refused(
    tmp_path: Path,
) -> None:
    forge = _DiffForge(
        _diff(
            "diff --git a/.github/workflows/ci.yml b/.github/workflows/ci.yml",
            "diff --git a/.github/affected-jobs.toml b/.github/affected-jobs.toml",
            "diff --git a/.github/workflows/evil.yml b/.github/workflows/evil.yml",
        )
    )

    _, facts, decision = _decide(tmp_path, forge, cross_repository=True)

    assert decision.merge is False
    assert all(path in " ".join(decision.reasons) for path in facts.fork_protected_paths_touched)
    assert facts.fork_protected_paths_touched == [
        ".github/workflows/ci.yml",
        ".github/affected-jobs.toml",
        ".github/workflows/evil.yml",
    ]


def test_fork_pr_renaming_or_deleting_under_github_is_refused(tmp_path: Path) -> None:
    forge = _DiffForge(
        _diff(
            "diff --git a/.github/affected-jobs.toml b/other.toml",
            "diff --git a/.github/workflows/removed.yml b/.github/workflows/removed.yml",
        )
    )

    _, _, decision = _decide(tmp_path, forge, cross_repository=True)

    assert decision.merge is False
    assert any(".github/affected-jobs.toml" in reason for reason in decision.reasons)
    assert any(".github/workflows/removed.yml" in reason for reason in decision.reasons)


def test_fork_pr_with_unreadable_diff_fails_closed(tmp_path: Path) -> None:
    forge = _DiffForge(ForgeError("diff endpoint unavailable"))

    _, facts, decision = _decide(tmp_path, forge, cross_repository=True)

    assert decision.merge is False
    assert facts.fork_protected_paths_checked is False
    assert any("fork pull request diff unreadable" in reason for reason in decision.reasons)


def test_fork_pr_outside_github_is_admitted(tmp_path: Path) -> None:
    forge = _DiffForge(
        _diff(
            "diff --git a/tests/unit/test_feature.py b/tests/unit/test_feature.py",
            "diff --git a/docs/feature.md b/docs/feature.md",
        )
    )

    _, facts, decision = _decide(tmp_path, forge, cross_repository=True)

    assert decision.merge is True
    assert facts.fork_protected_paths_checked is True
    assert facts.fork_protected_paths_touched == []


def test_same_repo_pr_touching_github_is_not_refused_by_fork_freeze(tmp_path: Path) -> None:
    forge = _DiffForge(_diff("diff --git a/.github/workflows/ci.yml b/.github/workflows/ci.yml"))

    _, facts, decision = _decide(tmp_path, forge, cross_repository=False)

    assert decision.merge is True
    assert facts.fork_protected_paths_checked is True
    assert forge.diff_calls == 0
