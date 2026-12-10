"""Acceptance tests for the fork `.github/**` freeze in the pure gate."""

from __future__ import annotations

from pathlib import Path

from repoach.forge import Diff, ForgeError
from repoach.review import auto_merge
from repoach.review.auto_merge import CIGateOutcome, decide_at_head, evaluate_merge_gate
from repoach.review.findings import record_review_integrity
from repoach.review.merge_gate import MergeDecision, MergeFacts, compute_merge_decision
from repoach.review.open_threads import OpenThreads

_HEAD = "fork_head_sha"


class _DiffForge:
    """Minimal read-only forge boundary for the shared gate decision."""

    def __init__(self, diff: str | ForgeError) -> None:
        self._diff = diff
        self.diff_calls = 0
        self.head_calls = 0

    def diff(self, number: int) -> Diff:
        """Return the configured diff or raise its configured forge error."""
        self.diff_calls += 1
        if isinstance(self._diff, ForgeError):
            raise self._diff
        return Diff(text=self._diff)

    def head_sha(self, number: int) -> str:
        """Return the head the diff is expected to describe."""
        self.head_calls += 1
        return _HEAD

    def unresolved_threads(self, number: int) -> list[object]:
        """Report no open review threads."""
        return []


class _MetadataUnavailableForge(_DiffForge):
    """Minimal forge whose pull request metadata cannot be read."""

    def pull_request(self, number: int) -> None:
        """Raise the same boundary error as an unavailable PR endpoint."""
        raise ForgeError("pull request metadata unavailable")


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


def test_missing_pr_metadata_fails_closed_for_fork_freeze(monkeypatch, tmp_path: Path) -> None:
    db = tmp_path / "findings.db"
    record_review_integrity(db, pr_number=1, head_sha=_HEAD, n_reviewers=4, n_unparsed=0)
    forge = _MetadataUnavailableForge(_diff("diff --git a/src/feature.py b/src/feature.py"))

    def verified_head(*args: object, **kwargs: object) -> tuple[str, str]:
        """Return a stable head so the test reaches the pure gate."""
        return _HEAD, ""

    def green_ci(*args: object, **kwargs: object) -> CIGateOutcome:
        """Return green CI without exercising unrelated forge methods."""
        return CIGateOutcome(green=True, outcome_tag="", reason="")

    monkeypatch.setattr(auto_merge, "resolve_verified_head", verified_head)
    monkeypatch.setattr(auto_merge, "resolve_required_checks", lambda *args, **kwargs: ([], {}))
    monkeypatch.setattr(auto_merge, "evaluate_ci_gate", green_ci)

    evaluation = evaluate_merge_gate(1, forge=forge, db_path=db, repo_root=tmp_path)

    assert evaluation.decision.merge is False
    assert evaluation.facts.cross_repository is True
    assert evaluation.facts.fork_protected_paths_checked is False
    assert forge.diff_calls == 0
    assert any(
        "pull request metadata unavailable" in reason for reason in evaluation.decision.reasons
    )


def test_fork_pr_with_headerless_diff_fails_closed(tmp_path: Path) -> None:
    forge = _DiffForge("diff output was empty or truncated\n")

    _, facts, decision = _decide(tmp_path, forge, cross_repository=True)

    assert decision.merge is False
    assert facts.fork_protected_paths_checked is False
    assert any("no diff --git headers" in reason for reason in decision.reasons)


def test_fork_pr_with_malformed_diff_header_fails_closed(tmp_path: Path) -> None:
    forge = _DiffForge("diff --git a/x\n")

    _, facts, decision = _decide(tmp_path, forge, cross_repository=True)

    assert decision.merge is False
    assert facts.fork_protected_paths_checked is False
    assert any("malformed diff header" in reason for reason in decision.reasons)


class _HeadChangesAfterDiffForge(_DiffForge):
    """Forge whose head changes between the diff read and the decision."""

    def head_sha(self, number: int) -> str:
        """Expose a new head when the protected-path reader re-checks it."""
        self.head_calls += 1
        return "new_head_sha"


def test_fork_pr_head_change_between_diff_and_decision_is_refused(tmp_path: Path) -> None:
    forge = _HeadChangesAfterDiffForge(_diff("diff --git a/src/feature.py b/src/feature.py"))

    _, facts, decision = _decide(tmp_path, forge, cross_repository=True)

    assert decision.merge is False
    assert facts.fork_protected_paths_checked is False
    assert any("head changed while reading fork diff" in reason for reason in decision.reasons)


def test_pure_gate_refuses_unchecked_fork_facts() -> None:
    facts = MergeFacts(
        head_sha=_HEAD,
        ci_green=True,
        open_blocking_findings=0,
        spec_covered=True,
        spec_coverage_known=True,
        review_complete=True,
        review_integrity_known=True,
        cross_repository=True,
        open_threads=OpenThreads(read=True),
    )

    decision = compute_merge_decision(facts)

    assert decision.merge is False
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
