"""Acceptance tests for the fork `.github/**` freeze in the pure gate."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
import typer

from repoach.cli import review_cmds
from repoach.core import config
from repoach.forge import (
    Diff,
    ForgeError,
    ForgeWriteBarrier,
    MergeResult,
    PullRequest,
    WriteRefusal,
)
from repoach.forge import github as forge_github
from repoach.forge import gitlab as forge_gitlab
from repoach.forge import select as forge_select
from repoach.forge.protocol import diff_touched_paths
from repoach.forge.runner import CommandResult
from repoach.review import auto_merge
from repoach.review.auto_merge import (
    OUTCOME_MERGED,
    OUTCOME_SKIP_FORK_MANUAL_MERGE,
    OUTCOME_SKIP_GATE,
    AutoMergeResult,
    CIGateOutcome,
    GateEvaluation,
    decide_at_head,
    evaluate_merge_gate,
    run_auto_merge,
)
from repoach.review.findings import record_review_integrity
from repoach.review.merge_gate import (
    ForkContext,
    ForkFreezeError,
    MergeDecision,
    MergeFacts,
    compute_merge_decision,
)
from repoach.review.open_threads import OpenThreads
from tests.forge_fakes import NO_OPEN_THREADS, gh_ok, pr_view_stdout

_HEAD = "a" * 40


class _DiffForge:
    """Minimal read-only forge boundary for the shared gate decision."""

    name = "github"

    def __init__(
        self,
        diff: str | ForgeError = "",
        *,
        refusal: WriteRefusal = WriteRefusal.POSTING_DISABLED,
    ) -> None:
        self._barrier = ForgeWriteBarrier(refusal)
        self._diff = diff
        self.diff_calls = 0
        self.head_calls = 0

    @property
    def barrier(self) -> ForgeWriteBarrier:
        """The closed write barrier of this read-only forge."""
        return self._barrier

    @property
    def read_only(self) -> bool:
        """True when :attr:`barrier` refuses every write."""
        return self._barrier.read_only

    @property
    def refused_writes(self) -> list[str]:
        """Every write :attr:`barrier` refused, in order."""
        return self._barrier.refused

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


class _LocalGitForge(_DiffForge):
    """Offline forge backed by a real local git clone and bare origin remote."""

    def __init__(
        self,
        clone: Path,
        *,
        head_sha: str,
        base_ref: str = "develop",
        is_cross_repository: bool = True,
        diff: str | ForgeError = "",
    ) -> None:
        super().__init__(diff=diff)
        self._clone = clone
        self._head_sha = head_sha
        self._base_ref = base_ref
        self._is_cross_repository = is_cross_repository
        self.git_calls: list[list[str]] = []
        self.merge_calls = 0

    def pull_request(self, number: int) -> PullRequest:
        """Return the configured pull request metadata."""
        return PullRequest(
            number=number,
            head_ref="fork-branch",
            base_ref=self._base_ref,
            state="open",
            head_sha=self._head_sha,
            is_cross_repository=self._is_cross_repository,
        )

    def head_sha(self, number: int) -> str:
        """Return the configured PR head commit SHA."""
        self.head_calls += 1
        return self._head_sha

    def head_ref_spec(self, number: int) -> str:
        """Return the pull head ref spec on origin."""
        return f"refs/pull/{number}/head"

    def git(self, args: list[str]) -> CommandResult:
        """Execute git in the fixture clone."""
        self.git_calls.append(list(args))
        done = subprocess.run(
            ["git", *args],
            cwd=self._clone,
            capture_output=True,
            text=True,
            check=False,
        )
        return CommandResult(
            returncode=done.returncode,
            stdout=done.stdout,
            stderr=done.stderr,
            argv=["git", *args],
        )

    def fetch_head(self, number: int) -> str:
        """Fetch the PR head ref from the local bare origin."""
        ref = self.head_ref_spec(number)
        res = self.git(["fetch", "--quiet", "origin", ref])
        if not res.ok:
            raise ForgeError(res.stderr.strip() or f"fetch failed for {ref}")
        return ref

    def find_marked_comment(self, number: int, marker: str) -> None:
        """Report no existing marked comments."""
        _ = (number, marker)
        return None

    def upsert_marked_comment(self, number: int, marker: str, body: str) -> None:
        """Refuse marked-comment writes through the closed read-only barrier."""
        _ = (marker, body)
        self._barrier.refuse_if_closed(f"upsert_marked_comment #{number}")

    def merge(self, number: int, **_kwargs: object) -> object:
        """Track unexpected merge invocations."""
        self.merge_calls += 1
        raise AssertionError(f"fork PR #{number} must never be merged")


def _git(root: Path, *args: str) -> str:
    """Run one ordinary fixture git command and return trimmed stdout."""
    result = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True)
    return result.stdout.strip()


def _init_repo(root: Path, files: dict[str, str] | None = None, *, branch: str = "develop") -> str:
    """Create a fixture repository with an initial base commit and return its SHA."""
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", branch)
    _git(root, "config", "user.email", "fixture@example.test")
    _git(root, "config", "user.name", "fixture")
    if files:
        for rel, content in files.items():
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        _git(root, "add", ".")
        _git(root, "commit", "-q", "-m", "base")
    else:
        _git(root, "commit", "-q", "--allow-empty", "-m", "base")
    return _git(root, "rev-parse", "HEAD")


def _commit_files(root: Path, files: dict[str, str], *, message: str = "head") -> str:
    """Write and commit files in a fixture repository and return the new commit SHA."""
    for rel, content in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", message)
    return _git(root, "rev-parse", "HEAD")


def _seed_and_decide(
    tmp_path: Path,
    root: Path | None,
    *,
    head: str,
    base: str | None,
    fork_context: ForkContext | None = ForkContext.FORK,
    forge: _DiffForge | None = None,
) -> tuple[str, MergeFacts, MergeDecision, _DiffForge]:
    """Seed complete review integrity and run ``decide_at_head``."""
    active_forge = forge or _DiffForge()
    db = tmp_path / "findings.db"
    record_review_integrity(db, pr_number=1, head_sha=head, n_reviewers=4, n_unparsed=0)
    kwargs: dict[str, object] = {
        "forge": active_forge,
        "db": db,
        "ci_green": True,
        "repo_root": root,
        "head_sha": head,
        "trusted_base": base,
    }
    if fork_context is not None:
        kwargs["fork_context"] = fork_context
    resolved, facts, decision = decide_at_head(1, **kwargs)
    return resolved, facts, decision, active_forge


def _create_origin_and_clone(
    tmp_path: Path,
    *,
    base_files: dict[str, str],
    fork_files: dict[str, str],
    pr_number: int = 1,
) -> tuple[Path, Path, Path, str, str]:
    """Build a bare origin, a work repo pushing base + pull head, and a separate clone."""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    work = tmp_path / "work"
    base_sha = _init_repo(work, base_files, branch="develop")
    _git(work, "remote", "add", "origin", str(origin))
    _git(work, "push", "-q", "origin", "develop")
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True)
    _git(work, "checkout", "-q", "-b", "fork-pr")
    head_sha = _commit_files(work, fork_files, message="fork change")
    _git(work, "push", "-q", "origin", f"HEAD:refs/pull/{pr_number}/head")
    return origin, work, clone, base_sha, head_sha


def _patch_green_ci(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub CI check resolution and polling for offline gate tests."""
    monkeypatch.setattr(auto_merge, "resolve_required_checks", lambda *_a, **_k: ([], {}))
    monkeypatch.setattr(
        auto_merge,
        "evaluate_ci_gate",
        lambda *_a, **_k: CIGateOutcome(green=True, outcome_tag="", reason=""),
    )


def test_fork_pr_touching_github_workflow_or_affected_table_is_refused(
    tmp_path: Path,
) -> None:
    root = tmp_path / "repo"
    base = _init_repo(root, {"README.md": "base\n"})
    head = _commit_files(
        root,
        {
            ".github/workflows/ci.yml": "name: ci\n",
            ".github/affected-jobs.toml": "version = 1\n",
            ".github/workflows/extra.yml": "name: extra\n",
        },
    )

    _, facts, decision, forge = _seed_and_decide(
        tmp_path, root, head=head, base=base, fork_context=ForkContext.FORK
    )

    assert decision.merge is False
    assert facts.fork_protected_paths_checked is True
    assert decision.reasons == ["fork freeze protected path touched"]
    assert facts.fork_protected_paths_touched == [
        ".github/affected-jobs.toml",
        ".github/workflows/ci.yml",
        ".github/workflows/extra.yml",
    ]
    assert forge.diff_calls == 0


def test_fork_pr_renaming_or_deleting_under_github_is_refused(tmp_path: Path) -> None:
    rename_repo = tmp_path / "rename_repo"
    base_rename = _init_repo(
        rename_repo,
        {
            ".github/affected-jobs.toml": "rule = 'strict'\njobs = ['gate', 'test']\n",
        },
    )
    _git(rename_repo, "mv", ".github/affected-jobs.toml", "other.toml")
    _git(rename_repo, "commit", "-q", "-m", "rename protected file")
    head_rename = _git(rename_repo, "rev-parse", "HEAD")

    _, rename_facts, rename_decision, rename_forge = _seed_and_decide(
        tmp_path / "rename_db",
        rename_repo,
        head=head_rename,
        base=base_rename,
        fork_context=ForkContext.FORK,
    )

    assert rename_decision.merge is False
    assert rename_facts.fork_protected_paths_checked is True
    assert rename_facts.fork_protected_paths_touched == [".github/affected-jobs.toml"]
    assert rename_decision.reasons == ["fork freeze protected path touched"]
    assert rename_forge.diff_calls == 0

    delete_repo = tmp_path / "delete_repo"
    base_delete = _init_repo(
        delete_repo,
        {
            ".github/workflows/removed.yml": "name: removed\non: push\n",
        },
    )
    _git(delete_repo, "rm", "-q", ".github/workflows/removed.yml")
    _git(delete_repo, "commit", "-q", "-m", "delete protected workflow")
    head_delete = _git(delete_repo, "rev-parse", "HEAD")

    _, delete_facts, delete_decision, delete_forge = _seed_and_decide(
        tmp_path / "delete_db",
        delete_repo,
        head=head_delete,
        base=base_delete,
        fork_context=ForkContext.FORK,
    )

    assert delete_decision.merge is False
    assert delete_facts.fork_protected_paths_checked is True
    assert delete_facts.fork_protected_paths_touched == [".github/workflows/removed.yml"]
    assert delete_decision.reasons == ["fork freeze protected path touched"]
    assert delete_forge.diff_calls == 0


def test_fork_pr_with_unreadable_diff_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, facts_non_git, decision_non_git, forge_non_git = _seed_and_decide(
        tmp_path / "non_git",
        tmp_path,
        head=_HEAD,
        base="b" * 40,
        fork_context=ForkContext.FORK,
    )
    assert decision_non_git.merge is False
    assert facts_non_git.fork_protected_paths_checked is False
    assert facts_non_git.fork_diff_error is ForkFreezeError.HEAD_UNAVAILABLE
    assert decision_non_git.reasons == ["fork freeze evidence unavailable: head_unavailable"]
    assert forge_non_git.diff_calls == 0

    _, facts_no_root, decision_no_root, _ = _seed_and_decide(
        tmp_path / "no_root",
        None,
        head=_HEAD,
        base="b" * 40,
        fork_context=ForkContext.FORK,
    )
    assert decision_no_root.merge is False
    assert facts_no_root.fork_protected_paths_checked is False
    assert facts_no_root.fork_diff_error is ForkFreezeError.HEAD_UNAVAILABLE
    assert decision_no_root.reasons == ["fork freeze evidence unavailable: head_unavailable"]

    repo = tmp_path / "git_fail_repo"
    base = _init_repo(repo, {"src/app.py": "v = 1\n"})
    head = _commit_files(repo, {"src/app.py": "v = 2\n"})
    real_run_git = auto_merge.run_git

    def _failing_diff(root: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
        if args and args[0] == "diff":
            return subprocess.CompletedProcess(
                ["git", *args], returncode=128, stdout=b"", stderr=b"fatal: diff failed"
            )
        return real_run_git(root, *args)

    monkeypatch.setattr(auto_merge, "run_git", _failing_diff)
    _, facts_diff_fail, decision_diff_fail, forge_diff_fail = _seed_and_decide(
        tmp_path / "diff_fail",
        repo,
        head=head,
        base=base,
        fork_context=ForkContext.FORK,
    )
    assert decision_diff_fail.merge is False
    assert facts_diff_fail.fork_protected_paths_checked is False
    assert facts_diff_fail.fork_diff_error is ForkFreezeError.PATHS_UNAVAILABLE
    assert decision_diff_fail.reasons == ["fork freeze evidence unavailable: paths_unavailable"]
    assert forge_diff_fail.diff_calls == 0


def test_missing_pr_metadata_fails_closed_for_fork_freeze(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db = tmp_path / "findings.db"
    record_review_integrity(db, pr_number=1, head_sha=_HEAD, n_reviewers=4, n_unparsed=0)
    forge = _MetadataUnavailableForge("diff --git a/src/feature.py b/src/feature.py\n")

    monkeypatch.setattr(auto_merge, "resolve_verified_head", lambda *_a, **_k: (_HEAD, ""))
    _patch_green_ci(monkeypatch)

    evaluation = evaluate_merge_gate(1, forge=forge, db_path=db, repo_root=tmp_path)

    assert evaluation.decision.merge is False
    assert evaluation.facts.fork_context is ForkContext.UNKNOWN
    assert evaluation.facts.fork_protected_paths_checked is False
    assert evaluation.facts.fork_diff_error is ForkFreezeError.CONTEXT_UNKNOWN
    assert forge.diff_calls == 0
    assert evaluation.decision.reasons == ["fork context unknown"]


def test_fork_pr_with_headerless_diff_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with pytest.raises(ValueError, match=r"^diff contains no diff --git headers$"):
        diff_touched_paths("diff output was empty or truncated\n")

    repo = tmp_path / "truncated_repo"
    base = _init_repo(repo, {"src/app.py": "v = 1\n"})
    head = _commit_files(repo, {"src/app.py": "v = 2\n"})
    real_run_git = auto_merge.run_git

    def _truncated_diff(root: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
        if args and args[0] == "diff":
            return subprocess.CompletedProcess(
                ["git", *args], returncode=0, stdout=b"src/app.py", stderr=b""
            )
        return real_run_git(root, *args)

    monkeypatch.setattr(auto_merge, "run_git", _truncated_diff)
    _, facts, decision, forge = _seed_and_decide(
        tmp_path / "truncated_db",
        repo,
        head=head,
        base=base,
        fork_context=ForkContext.FORK,
    )

    assert decision.merge is False
    assert facts.fork_protected_paths_checked is False
    assert facts.fork_diff_error is ForkFreezeError.PATHS_INCOMPLETE
    assert decision.reasons == ["fork freeze evidence unavailable: paths_incomplete"]
    assert forge.diff_calls == 0


def test_fork_pr_with_malformed_diff_header_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with pytest.raises(ValueError, match=r"^malformed diff header$"):
        diff_touched_paths("diff --git a/x\n")
    with pytest.raises(ValueError, match=r"^diff header lacks a/ and b/ paths$"):
        diff_touched_paths("diff --git old/x b/y\n")

    repo = tmp_path / "invalid_utf8_repo"
    base = _init_repo(repo, {"src/app.py": "v = 1\n"})
    head = _commit_files(repo, {"src/app.py": "v = 2\n"})
    real_run_git = auto_merge.run_git

    def _invalid_utf8_diff(root: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
        if args and args[0] == "diff":
            return subprocess.CompletedProcess(
                ["git", *args], returncode=0, stdout=b"\xff\xfe\x00", stderr=b""
            )
        return real_run_git(root, *args)

    monkeypatch.setattr(auto_merge, "run_git", _invalid_utf8_diff)
    _, facts, decision, forge = _seed_and_decide(
        tmp_path / "invalid_utf8_db",
        repo,
        head=head,
        base=base,
        fork_context=ForkContext.FORK,
    )

    assert decision.merge is False
    assert facts.fork_protected_paths_checked is False
    assert facts.fork_diff_error is ForkFreezeError.PATHS_INCOMPLETE
    assert decision.reasons == ["fork freeze evidence unavailable: paths_incomplete"]
    assert forge.diff_calls == 0


def test_fork_pr_head_change_between_diff_and_decision_is_refused(tmp_path: Path) -> None:
    repo = tmp_path / "moved_head_repo"
    base = _init_repo(repo, {"src/feature.py": "v = 1\n"})
    verified_head = _commit_files(repo, {"src/feature.py": "v = 2\n"}, message="verified")
    _commit_files(repo, {"src/feature.py": "v = 3\n"}, message="later commit")

    _, facts, decision, forge = _seed_and_decide(
        tmp_path / "moved_head_db",
        repo,
        head=verified_head,
        base=base,
        fork_context=ForkContext.FORK,
    )

    assert decision.merge is False
    assert facts.fork_protected_paths_checked is False
    assert facts.fork_diff_error is ForkFreezeError.HEAD_UNAVAILABLE
    assert decision.reasons == ["fork freeze evidence unavailable: head_unavailable"]
    assert forge.diff_calls == 0


def test_pure_gate_refuses_unchecked_fork_facts() -> None:
    facts = MergeFacts(
        head_sha=_HEAD,
        ci_green=True,
        open_blocking_findings=0,
        spec_covered=True,
        spec_coverage_known=True,
        review_complete=True,
        review_integrity_known=True,
        fork_context=ForkContext.FORK,
        open_threads=OpenThreads(read=True),
    )

    decision = compute_merge_decision(facts)

    assert decision.merge is False
    assert decision.reasons == ["fork freeze evidence unavailable: paths_unavailable"]


def test_fork_pr_outside_github_is_admitted(tmp_path: Path) -> None:
    repo = tmp_path / "clean_fork_repo"
    base = _init_repo(repo, {"README.md": "base\n"})
    head = _commit_files(
        repo,
        {
            "tests/unit/test_feature.py": "def test_ok():\n    assert True\n",
            "docs/feature.md": "# Feature\n",
        },
    )

    _, facts, decision, forge = _seed_and_decide(
        tmp_path / "clean_fork_db",
        repo,
        head=head,
        base=base,
        fork_context=ForkContext.FORK,
    )

    assert decision.merge is True
    assert facts.fork_protected_paths_checked is True
    assert facts.fork_protected_paths_touched == []
    assert forge.diff_calls == 0


def test_same_repo_pr_touching_github_is_not_refused_by_fork_freeze(tmp_path: Path) -> None:
    repo = tmp_path / "same_repo"
    base = _init_repo(repo, {"README.md": "base\n"})
    head = _commit_files(repo, {".github/workflows/ci.yml": "name: ci\n"})

    _, facts, decision, forge = _seed_and_decide(
        tmp_path / "same_repo_db",
        repo,
        head=head,
        base=base,
        fork_context=ForkContext.SAME_REPO,
    )

    assert decision.merge is True
    assert facts.fork_protected_paths_checked is True
    assert forge.diff_calls == 0


def test_unknown_fork_context_is_refused_without_diff_read(tmp_path: Path) -> None:
    repo = tmp_path / "unknown_repo"
    base = _init_repo(repo, {"src/feature.py": "v = 1\n"})
    head = _commit_files(repo, {"src/feature.py": "v = 2\n"})

    _, default_facts, default_decision, default_forge = _seed_and_decide(
        tmp_path / "default_db",
        repo,
        head=head,
        base=base,
        fork_context=None,
    )
    assert default_decision.merge is False
    assert default_facts.fork_context is ForkContext.UNKNOWN
    assert default_facts.fork_protected_paths_checked is False
    assert default_facts.fork_diff_error is ForkFreezeError.CONTEXT_UNKNOWN
    assert default_decision.reasons == ["fork context unknown"]
    assert default_forge.diff_calls == 0

    _, explicit_facts, explicit_decision, explicit_forge = _seed_and_decide(
        tmp_path / "explicit_db",
        repo,
        head=head,
        base=base,
        fork_context=ForkContext.UNKNOWN,
    )
    assert explicit_decision.merge is False
    assert explicit_facts.fork_context is ForkContext.UNKNOWN
    assert explicit_facts.fork_diff_error is ForkFreezeError.CONTEXT_UNKNOWN
    assert explicit_decision.reasons == ["fork context unknown"]
    assert explicit_forge.diff_calls == 0

    checked_unknown = MergeFacts(
        head_sha=head,
        ci_green=True,
        open_blocking_findings=0,
        spec_covered=True,
        spec_coverage_known=True,
        review_complete=True,
        review_integrity_known=True,
        fork_context=ForkContext.UNKNOWN,
        fork_protected_paths_checked=True,
        open_threads=OpenThreads(read=True),
    )
    assert compute_merge_decision(checked_unknown).reasons == ["fork context unknown"]


def test_fork_freeze_uses_verified_head_and_trusted_base_paths(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_green_ci(monkeypatch)

    _, _, protected_clone, _, protected_head = _create_origin_and_clone(
        tmp_path / "protected",
        base_files={"README.md": "base\n"},
        fork_files={".github/workflows/ci.yml": "name: ci\n"},
        pr_number=1,
    )
    protected_db = tmp_path / "protected" / "findings.db"
    record_review_integrity(
        protected_db, pr_number=1, head_sha=protected_head, n_reviewers=4, n_unparsed=0
    )
    protected_forge = _LocalGitForge(
        protected_clone,
        head_sha=protected_head,
        diff="diff --git a/src/clean.py b/src/clean.py\n",
    )

    evaluation = evaluate_merge_gate(
        1,
        forge=protected_forge,
        db_path=protected_db,
        repo_root=protected_clone,
        pin_tree=True,
    )

    assert evaluation.decision.merge is False
    assert evaluation.facts.fork_protected_paths_checked is True
    assert evaluation.facts.fork_protected_paths_touched == [".github/workflows/ci.yml"]
    assert evaluation.decision.reasons == ["fork freeze protected path touched"]
    assert protected_forge.diff_calls == 0

    merge_refused = run_auto_merge(
        1,
        forge=protected_forge,
        db_path=protected_db,
        repo_root=protected_clone,
        pin_tree=True,
        wait_seconds=0,
    )
    assert merge_refused.outcome == OUTCOME_SKIP_GATE
    assert "fork freeze protected path touched" in merge_refused.notes
    assert protected_forge.merge_calls == 0
    assert protected_forge.diff_calls == 0

    origin, work, stale_clone, _, _ = _create_origin_and_clone(
        tmp_path / "stale_base",
        base_files={"README.md": "base\n"},
        fork_files={"src/unused.py": "x = 1\n"},
        pr_number=2,
    )
    _git(work, "checkout", "-q", "develop")
    _commit_files(work, {".github/workflows/ci.yml": "name: upstream\n"}, message="upstream ci")
    _git(work, "push", "-q", "origin", "develop")
    _git(work, "checkout", "-q", "-b", "clean-fork-from-new-base")
    clean_head = _commit_files(work, {"src/clean.py": "ok = True\n"}, message="clean fork")
    _git(work, "push", "-q", "origin", "HEAD:refs/pull/3/head")
    _ = origin

    clean_db = tmp_path / "stale_base" / "findings.db"
    record_review_integrity(clean_db, pr_number=3, head_sha=clean_head, n_reviewers=4, n_unparsed=0)
    clean_forge = _LocalGitForge(
        stale_clone,
        head_sha=clean_head,
        diff=ForgeError("mutable forge diff unavailable"),
    )

    clean_eval = evaluate_merge_gate(
        3,
        forge=clean_forge,
        db_path=clean_db,
        repo_root=stale_clone,
        pin_tree=True,
    )
    assert clean_eval.decision.merge is True
    assert clean_eval.facts.fork_protected_paths_checked is True
    assert clean_eval.facts.fork_protected_paths_touched == []
    assert clean_forge.diff_calls == 0

    clean_merge = run_auto_merge(
        3,
        forge=clean_forge,
        db_path=clean_db,
        repo_root=stale_clone,
        pin_tree=True,
        wait_seconds=0,
    )
    assert clean_merge.outcome == OUTCOME_SKIP_FORK_MANUAL_MERGE
    assert clean_forge.merge_calls == 0
    assert clean_forge.diff_calls == 0


def test_fork_freeze_rejects_unavailable_local_path_evidence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo = tmp_path / "base_checks_repo"
    _init_repo(repo, {"src/app.py": "v = 1\n"})
    head = _commit_files(repo, {"src/app.py": "v = 2\n"})

    for invalid_base in (None, "develop", "0" * 40):
        _, facts, decision, forge = _seed_and_decide(
            tmp_path / f"invalid_{invalid_base}",
            repo,
            head=head,
            base=invalid_base,
            fork_context=ForkContext.FORK,
        )
        assert decision.merge is False
        assert facts.fork_protected_paths_checked is False
        assert facts.fork_diff_error is ForkFreezeError.BASE_UNAVAILABLE
        assert decision.reasons == ["fork freeze evidence unavailable: base_unavailable"]
        assert forge.diff_calls == 0

    _git(repo, "checkout", "-q", "--orphan", "unrelated")
    _git(repo, "rm", "-rf", "-q", ".")
    (repo / "other.txt").write_text("unrelated\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "unrelated commit")
    unrelated_sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", head)

    _, non_anc_facts, non_anc_decision, _ = _seed_and_decide(
        tmp_path / "non_ancestor",
        repo,
        head=head,
        base=unrelated_sha,
        fork_context=ForkContext.FORK,
    )
    assert non_anc_decision.merge is False
    assert non_anc_facts.fork_protected_paths_checked is False
    assert non_anc_facts.fork_diff_error is ForkFreezeError.BASE_UNAVAILABLE
    assert non_anc_decision.reasons == ["fork freeze evidence unavailable: base_unavailable"]

    _patch_green_ci(monkeypatch)
    origin, _, local_only_clone, _, fork_head = _create_origin_and_clone(
        tmp_path / "local_only",
        base_files={"README.md": "base\n"},
        fork_files={"src/feature.py": "v = 1\n"},
        pr_number=4,
    )
    _git(origin, "branch", "-D", "develop")
    local_only_db = tmp_path / "local_only" / "findings.db"
    record_review_integrity(
        local_only_db, pr_number=4, head_sha=fork_head, n_reviewers=4, n_unparsed=0
    )
    local_only_forge = _LocalGitForge(local_only_clone, head_sha=fork_head)

    local_eval = evaluate_merge_gate(
        4,
        forge=local_only_forge,
        db_path=local_only_db,
        repo_root=local_only_clone,
        pin_tree=True,
    )
    assert local_eval.decision.merge is False
    assert local_eval.facts.fork_diff_error is ForkFreezeError.BASE_UNAVAILABLE
    assert local_eval.decision.reasons == ["fork freeze evidence unavailable: base_unavailable"]

    local_merge = run_auto_merge(
        4,
        forge=local_only_forge,
        db_path=local_only_db,
        repo_root=local_only_clone,
        pin_tree=True,
        wait_seconds=0,
    )
    assert local_merge.outcome == OUTCOME_SKIP_GATE
    assert "fork freeze evidence unavailable: base_unavailable" in local_merge.notes
    assert local_only_forge.merge_calls == 0

    shallow_origin, shallow_work, _, _, shallow_head = _create_origin_and_clone(
        tmp_path / "shallow",
        base_files={"README.md": "base\n"},
        fork_files={"src/c1.py": "v = 1\n"},
        pr_number=5,
    )
    _commit_files(shallow_work, {"src/c2.py": "v = 2\n"}, message="c2")
    shallow_head = _commit_files(shallow_work, {"src/c3.py": "v = 3\n"}, message="c3")
    _git(shallow_work, "push", "-q", "-f", "origin", "HEAD:refs/pull/5/head")
    shallow_clone = tmp_path / "shallow" / "shallow_clone"
    subprocess.run(
        [
            "git",
            "clone",
            "-q",
            "--depth=1",
            "--no-single-branch",
            f"file://{shallow_origin}",
            str(shallow_clone),
        ],
        check=True,
    )
    shallow_db = tmp_path / "shallow" / "findings.db"
    record_review_integrity(
        shallow_db, pr_number=5, head_sha=shallow_head, n_reviewers=4, n_unparsed=0
    )

    class _ShallowForge(_LocalGitForge):
        """Offline forge that fetches the PR head at depth 1 so merge-base is absent."""

        def fetch_head(self, number: int) -> str:
            ref = self.head_ref_spec(number)
            res = self.git(["fetch", "--quiet", "--depth=1", "origin", ref])
            if not res.ok:
                raise ForgeError(res.stderr.strip() or f"fetch failed for {ref}")
            return ref

    shallow_forge = _ShallowForge(shallow_clone, head_sha=shallow_head)
    shallow_merge = run_auto_merge(
        5,
        forge=shallow_forge,
        db_path=shallow_db,
        repo_root=shallow_clone,
        pin_tree=True,
        wait_seconds=0,
    )
    assert shallow_merge.outcome == OUTCOME_SKIP_GATE
    assert "fork freeze evidence unavailable: base_unavailable" in shallow_merge.notes
    assert shallow_forge.merge_calls == 0


def test_decision_uses_fixed_fork_freeze_categories(tmp_path: Path) -> None:
    special_path = ".github/workflows/ci @team [note] `tick` <!--mark-->.yml"
    repo = tmp_path / "special_path_repo"
    base = _init_repo(repo, {"README.md": "base\n"})
    head = _commit_files(repo, {special_path: "name: ci\n"})

    _, facts, decision, _ = _seed_and_decide(
        tmp_path / "special_db",
        repo,
        head=head,
        base=base,
        fork_context=ForkContext.FORK,
    )

    assert decision.merge is False
    assert facts.fork_protected_paths_touched == [special_path]
    assert decision.reasons == ["fork freeze protected path touched"]
    joined = " ".join(decision.reasons)
    for forbidden_fragment in ("@team", "[note]", "`tick`", "<!--", "-->", "\n", ".github"):
        assert forbidden_fragment not in joined

    for category in ForkFreezeError:
        err_facts = MergeFacts(
            head_sha=head,
            ci_green=True,
            open_blocking_findings=0,
            spec_covered=True,
            spec_coverage_known=True,
            review_complete=True,
            review_integrity_known=True,
            fork_context=ForkContext.FORK,
            fork_protected_paths_checked=False,
            fork_diff_error=category,
            open_threads=OpenThreads(read=True),
        )
        err_decision = compute_merge_decision(err_facts)
        assert err_decision.merge is False
        assert err_decision.reasons == [f"fork freeze evidence unavailable: {category.value}"]

    newline_facts = MergeFacts(
        head_sha=head,
        ci_green=True,
        open_blocking_findings=0,
        spec_covered=True,
        spec_coverage_known=True,
        review_complete=True,
        review_integrity_known=True,
        fork_context=ForkContext.FORK,
        fork_protected_paths_checked=True,
        fork_protected_paths_touched=[".github/workflows/line1\n@mention\n<!--tag-->.yml"],
        open_threads=OpenThreads(read=True),
    )
    newline_decision = compute_merge_decision(newline_facts)
    assert newline_decision.reasons == ["fork freeze protected path touched"]

    with pytest.raises(ValueError) as missing_b_prefix_exc:
        diff_touched_paths("diff --git a/@mention <!--mark-->\n")
    assert str(missing_b_prefix_exc.value) == "diff header lacks a/ and b/ paths"

    with pytest.raises(ValueError) as prefix_exc:
        diff_touched_paths("diff --git x/@mention y/<!--mark-->\n")
    assert str(prefix_exc.value) == "diff header lacks a/ and b/ paths"

    with pytest.raises(ValueError) as malformed_exc:
        diff_touched_paths("diff --git a/@mention<!--mark-->\n")
    assert str(malformed_exc.value) == "malformed diff header"


def test_known_fork_without_repo_root_refuses_before_head_cwd_or_git(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    expected_reason = "fork freeze evidence unavailable: head_unavailable"

    class _NoSideEffectForkForge(_DiffForge):
        """Fork forge that fails if head resolution, git, diff, CI, or merge runs."""

        def pull_request(self, number: int) -> PullRequest:
            return PullRequest(
                number=number,
                head_ref="fork-branch",
                base_ref="develop",
                state="open",
                head_sha=_HEAD,
                is_cross_repository=True,
            )

        def head_sha(self, number: int) -> str:
            raise AssertionError(f"head_sha must not be resolved for #{number}")

        def git(self, args: list[str]) -> CommandResult:
            raise AssertionError(f"git must not run: {args}")

        def diff(self, number: int) -> Diff:
            raise AssertionError(f"diff must not be read for #{number}")

        def unresolved_threads(self, number: int) -> list[object]:
            raise AssertionError(f"open threads must not be read for #{number}")

        def ci_status(self, number: int, **_kwargs: object) -> object:
            raise AssertionError(f"ci_status must not run for #{number}")

        def merge(self, number: int, **_kwargs: object) -> object:
            raise AssertionError(f"fork PR #{number} must never be merged")

    def _forbid(name: str) -> object:
        def _fail(*_args: object, **_kwargs: object) -> object:
            raise AssertionError(f"{name} must not be called")

        return _fail

    db = tmp_path / "findings.db"
    forge = _NoSideEffectForkForge()

    monkeypatch.setattr(Path, "cwd", _forbid("Path.cwd"))
    monkeypatch.setattr(auto_merge, "resolve_verified_head", _forbid("resolve_verified_head"))
    monkeypatch.setattr(auto_merge, "run_git", _forbid("run_git"))
    monkeypatch.setattr(auto_merge, "resolve_commit", _forbid("resolve_commit"))
    monkeypatch.setattr(auto_merge, "materialise_head", _forbid("materialise_head"))
    monkeypatch.setattr(auto_merge, "merge_preferences", _forbid("merge_preferences"))
    monkeypatch.setattr(auto_merge, "resolve_required_checks", _forbid("resolve_required_checks"))
    monkeypatch.setattr(auto_merge, "evaluate_ci_gate", _forbid("evaluate_ci_gate"))

    resolved_unset, facts_unset, decision_unset = decide_at_head(
        1,
        forge=forge,
        db=db,
        ci_green=True,
        repo_root=None,
        head_sha=None,
        fork_context=ForkContext.FORK,
    )
    assert resolved_unset == ""
    assert isinstance(facts_unset, MergeFacts)
    assert isinstance(decision_unset, MergeDecision)
    assert decision_unset.merge is False
    assert decision_unset.reasons == [expected_reason]
    assert facts_unset.head_sha == ""
    assert facts_unset.fork_context is ForkContext.FORK
    assert facts_unset.fork_protected_paths_checked is False
    assert facts_unset.fork_protected_paths_touched == []
    assert facts_unset.fork_diff_error is ForkFreezeError.HEAD_UNAVAILABLE

    resolved_given, facts_given, decision_given = decide_at_head(
        1,
        forge=forge,
        db=db,
        ci_green=True,
        repo_root=None,
        head_sha=_HEAD,
        head_tree=True,
        fork_context=ForkContext.FORK,
    )
    assert resolved_given == _HEAD
    assert decision_given.merge is False
    assert decision_given.reasons == [expected_reason]
    assert facts_given.head_sha == _HEAD
    assert facts_given.fork_context is ForkContext.FORK
    assert facts_given.fork_protected_paths_checked is False
    assert facts_given.fork_diff_error is ForkFreezeError.HEAD_UNAVAILABLE

    for pin_tree in (False, True):
        evaluation = evaluate_merge_gate(
            1,
            forge=forge,
            db_path=db,
            repo_root=None,
            pin_tree=pin_tree,
        )
        assert isinstance(evaluation, GateEvaluation)
        assert evaluation.head_sha == ""
        assert evaluation.ci_gate.green is False
        assert evaluation.ci_gate.outcome_tag == OUTCOME_SKIP_GATE
        assert evaluation.ci_gate.reason == expected_reason
        assert evaluation.decision.merge is False
        assert evaluation.decision.reasons == [expected_reason]
        assert evaluation.facts.fork_context is ForkContext.FORK
        assert evaluation.facts.fork_protected_paths_checked is False
        assert evaluation.facts.fork_protected_paths_touched == []
        assert evaluation.facts.fork_diff_error is ForkFreezeError.HEAD_UNAVAILABLE
        assert evaluation.tree is None
        assert evaluation.read_changed_files is None

    for pin_tree in (False, True):
        for candidate_db in (db, None):
            merge_result = run_auto_merge(
                1,
                forge=forge,
                db_path=candidate_db,
                repo_root=None,
                pin_tree=pin_tree,
                wait_seconds=0,
            )
            assert isinstance(merge_result, AutoMergeResult)
            assert merge_result.pr_number == 1
            assert merge_result.outcome == OUTCOME_SKIP_GATE
            assert merge_result.merged_sha is None
            assert merge_result.notes == f"pure gate refused: {expected_reason}"


def test_same_repo_without_repo_root_keeps_cwd_behavior(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_green_ci(monkeypatch)
    _, work, clone, _, head_sha = _create_origin_and_clone(
        tmp_path / "same_repo_cwd",
        base_files={"README.md": "base\n"},
        fork_files={".github/workflows/ci.yml": "name: ci\n"},
        pr_number=1,
    )
    _git(work, "push", "-q", "origin", "HEAD:refs/heads/feat-same-repo")

    db = tmp_path / "same_repo_cwd" / "findings.db"
    record_review_integrity(db, pr_number=1, head_sha=head_sha, n_reviewers=4, n_unparsed=0)

    class _SameRepoLocalForge(_LocalGitForge):
        """Same-repository local git forge that supports merging."""

        def pull_request(self, number: int) -> PullRequest:
            return PullRequest(
                number=number,
                head_ref="feat-same-repo",
                base_ref=self._base_ref,
                state="open",
                head_sha=self._head_sha,
                is_cross_repository=False,
            )

        def merge(self, number: int, **_kwargs: object) -> MergeResult:
            self.merge_calls += 1
            return MergeResult(merged=True, sha=self._head_sha, message=f"merged #{number}")

    forge = _SameRepoLocalForge(clone, head_sha=head_sha, is_cross_repository=False)
    monkeypatch.chdir(clone)

    resolved_head, facts, decision = decide_at_head(
        1,
        forge=forge,
        db=db,
        ci_green=True,
        repo_root=None,
        fork_context=ForkContext.SAME_REPO,
    )
    assert resolved_head == head_sha
    assert decision.merge is True
    assert facts.fork_context is ForkContext.SAME_REPO
    assert facts.fork_protected_paths_checked is True

    for pin_tree in (False, True):
        evaluation = evaluate_merge_gate(
            1,
            forge=forge,
            db_path=db,
            repo_root=None,
            pin_tree=pin_tree,
        )
        assert evaluation.head_sha == head_sha
        assert evaluation.decision.merge is True
        assert evaluation.facts.fork_context is ForkContext.SAME_REPO
        assert evaluation.facts.fork_protected_paths_checked is True

    for expected_merges, pin_tree in enumerate((False, True), start=1):
        merge_result = run_auto_merge(
            1,
            forge=forge,
            db_path=db,
            repo_root=None,
            pin_tree=pin_tree,
            wait_seconds=0,
        )
        assert merge_result.outcome == OUTCOME_MERGED
        assert merge_result.merged_sha == head_sha
        assert forge.merge_calls == expected_merges


def test_missing_forge_and_repo_root_refuses_before_default_selector(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    expected_reason = "fork context unknown"

    def _forbid(name: str) -> object:
        def _fail(*_args: object, **_kwargs: object) -> object:
            raise AssertionError(f"{name} must not be called")

        return _fail

    db = tmp_path / "findings.db"

    monkeypatch.setattr(Path, "cwd", _forbid("Path.cwd"))
    monkeypatch.setattr(forge_select, "_resolved", _forbid("forge_select._resolved"))
    monkeypatch.setattr(forge_select, "GitHubForge", _forbid("GitHubForge"))
    monkeypatch.setattr(forge_select, "GitLabForge", _forbid("GitLabForge"))
    monkeypatch.setattr(auto_merge, "get_settings", _forbid("get_settings"))
    monkeypatch.setattr(auto_merge, "merge_preferences", _forbid("merge_preferences"))
    monkeypatch.setattr(auto_merge, "resolve_verified_head", _forbid("resolve_verified_head"))
    monkeypatch.setattr(auto_merge, "run_git", _forbid("run_git"))
    monkeypatch.setattr(auto_merge, "resolve_commit", _forbid("resolve_commit"))
    monkeypatch.setattr(auto_merge, "materialise_head", _forbid("materialise_head"))
    monkeypatch.setattr(auto_merge, "resolve_required_checks", _forbid("resolve_required_checks"))
    monkeypatch.setattr(auto_merge, "evaluate_ci_gate", _forbid("evaluate_ci_gate"))

    for pin_tree in (False, True):
        for candidate_db in (db, None):
            evaluation = evaluate_merge_gate(
                1,
                forge=None,
                db_path=candidate_db,
                repo_root=None,
                pin_tree=pin_tree,
            )
            assert isinstance(evaluation, GateEvaluation)
            assert evaluation.head_sha == ""
            assert evaluation.ci_gate.green is False
            assert evaluation.ci_gate.outcome_tag == OUTCOME_SKIP_GATE
            assert evaluation.ci_gate.reason == expected_reason
            assert evaluation.decision.merge is False
            assert evaluation.decision.reasons == [expected_reason]
            assert evaluation.facts.fork_context is ForkContext.UNKNOWN
            assert evaluation.facts.fork_protected_paths_checked is False
            assert evaluation.facts.fork_protected_paths_touched == []
            assert evaluation.facts.fork_diff_error is ForkFreezeError.CONTEXT_UNKNOWN
            assert evaluation.pull_request is None
            assert evaluation.tree is None
            assert evaluation.read_changed_files is None

            merge_result = run_auto_merge(
                1,
                forge=None,
                db_path=candidate_db,
                repo_root=None,
                pin_tree=pin_tree,
                wait_seconds=0,
            )
            assert isinstance(merge_result, AutoMergeResult)
            assert merge_result.pr_number == 1
            assert merge_result.outcome == OUTCOME_SKIP_GATE
            assert merge_result.merged_sha is None
            assert merge_result.notes == f"pure gate refused: {expected_reason}"

    unknown_forge = _MetadataUnavailableForge()
    for pin_tree in (False, True):
        unknown_eval = evaluate_merge_gate(
            1,
            forge=unknown_forge,
            db_path=db,
            repo_root=None,
            pin_tree=pin_tree,
        )
        assert unknown_eval.ci_gate.outcome_tag == OUTCOME_SKIP_GATE
        assert unknown_eval.decision.merge is False
        assert unknown_eval.decision.reasons == [expected_reason]
        assert unknown_eval.facts.fork_context is ForkContext.UNKNOWN
        assert unknown_eval.facts.fork_diff_error is ForkFreezeError.CONTEXT_UNKNOWN
        assert unknown_eval.pull_request is None

        for candidate_db in (db, None):
            unknown_merge = run_auto_merge(
                1,
                forge=unknown_forge,
                db_path=candidate_db,
                repo_root=None,
                pin_tree=pin_tree,
                wait_seconds=0,
            )
            assert unknown_merge.outcome == OUTCOME_SKIP_GATE
            assert unknown_merge.notes == f"pure gate refused: {expected_reason}"


def test_default_selector_uses_explicit_repo_root_instead_of_ambient_cwd(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    wrong_repo = tmp_path / "wrong_repo"
    _init_repo(
        wrong_repo,
        {"repoach.toml": '[repoach]\nschema = 1\nforge = "gitlab"\n'},
        branch="develop",
    )
    _git(wrong_repo, "remote", "add", "origin", "git@gitlab.com:wrong/repo.git")

    _, _, target_clone, _, protected_head = _create_origin_and_clone(
        tmp_path / "target",
        base_files={
            "README.md": "base\n",
            "repoach.toml": '[repoach]\nschema = 1\nforge = "github"\n',
        },
        fork_files={".github/workflows/ci.yml": "name: ci\n"},
        pr_number=1,
    )
    db = tmp_path / "target" / "findings.db"
    record_review_integrity(db, pr_number=1, head_sha=protected_head, n_reviewers=4, n_unparsed=0)

    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake_gh = bindir / "gh"
    fake_gh.write_text("", encoding="utf-8")
    real_which = shutil.which

    def _which(name: str) -> str | None:
        if name == "gh" or Path(name).name == "gh":
            return str(fake_gh)
        if name == "glab" or Path(name).name == "glab":
            return None
        return real_which(name)

    spawn_cwds: list[Path] = []
    gh_calls: list[list[str]] = []

    def _spawn(
        argv: list[str],
        *,
        cwd: Path,
        timeout_s: int,
        input_data: str | None = None,
    ) -> CommandResult:
        _ = (timeout_s, input_data)
        spawn_cwds.append(cwd)
        binary = Path(argv[0]).name
        if binary == "git":
            done = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, check=False)
            return CommandResult(done.returncode, done.stdout, done.stderr, argv)
        assert binary == "gh", argv
        args = argv[1:]
        gh_calls.append(args)
        if args[:2] == ["pr", "merge"]:
            raise AssertionError(f"fork PR must never be merged: {args}")
        if args[:2] == ["pr", "view"] and args[-1] == "headRefOid":
            return gh_ok(json.dumps({"headRefOid": protected_head}), argv=argv)
        if args[:2] == ["pr", "view"] and args[-1] == "state":
            return gh_ok(json.dumps({"state": "OPEN"}), argv=argv)
        if args[:2] == ["pr", "view"]:
            return gh_ok(
                pr_view_stdout(
                    number=1,
                    head_ref="fork-branch",
                    base_ref="develop",
                    state="OPEN",
                    head_sha=protected_head,
                    is_cross_repository=True,
                ),
                argv=argv,
            )
        if args[:2] == ["api", "graphql"] and "reviewThreads" in args[-1]:
            return gh_ok(NO_OPEN_THREADS, argv=argv)
        if args[:3] == ["api", "--paginate", "--slurp"]:
            return gh_ok("[[]]", argv=argv)
        if args[:1] == ["api"] and any("/comments" in part for part in args):
            return gh_ok(json.dumps({"id": 99}), argv=argv)
        raise AssertionError(f"unexpected gh argv: {args}")

    monkeypatch.delenv("REPOACH_FORGE", raising=False)
    monkeypatch.delenv("REPOACH_INTEGRATION_BRANCH", raising=False)
    monkeypatch.delenv("INTEGRATION_BRANCH", raising=False)
    monkeypatch.setattr(config, "_settings", None)
    monkeypatch.setattr(forge_github.shutil, "which", _which)
    monkeypatch.setattr(forge_gitlab.shutil, "which", _which)
    monkeypatch.setattr(forge_github, "spawn", _spawn)
    _patch_green_ci(monkeypatch)
    monkeypatch.chdir(wrong_repo)

    evaluation = evaluate_merge_gate(
        1,
        forge=None,
        db_path=db,
        repo_root=target_clone,
        pin_tree=True,
    )
    assert evaluation.decision.merge is False
    assert evaluation.facts.fork_context is ForkContext.FORK
    assert evaluation.facts.fork_protected_paths_checked is True
    assert evaluation.facts.fork_protected_paths_touched == [".github/workflows/ci.yml"]
    assert evaluation.decision.reasons == ["fork freeze protected path touched"]

    merge_result = run_auto_merge(
        1,
        forge=None,
        db_path=db,
        repo_root=target_clone,
        pin_tree=True,
        wait_seconds=0,
    )
    assert merge_result.outcome == OUTCOME_SKIP_GATE
    assert "fork freeze protected path touched" in merge_result.notes
    assert spawn_cwds
    assert set(spawn_cwds) == {target_clone.resolve()}
    assert not any(args[:2] == ["pr", "merge"] for args in gh_calls)


def test_cli_gate_and_merge_establish_explicit_checkout_and_fail_closed_outside_repo(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    plain = tmp_path / "plain"
    plain.mkdir()
    monkeypatch.chdir(plain)

    def _forbid(name: str) -> object:
        def _fail(*_args: object, **_kwargs: object) -> object:
            raise AssertionError(f"{name} must not be called")

        return _fail

    with monkeypatch.context() as ctx:
        ctx.setattr(review_cmds, "evaluate_merge_gate", _forbid("evaluate_merge_gate"))
        ctx.setattr(review_cmds, "run_auto_merge", _forbid("run_auto_merge"))
        ctx.setattr(review_cmds, "select_forge", _forbid("review_cmds.select_forge"))
        ctx.setattr(auto_merge, "select_forge", _forbid("auto_merge.select_forge"))

        with pytest.raises(typer.Exit) as gate_exit:
            review_cmds.review_gate(1, forge_name=None, spec=None, provider=None, keep_tree=False)
        assert gate_exit.value.exit_code == 2

        with pytest.raises(typer.Exit) as merge_exit:
            review_cmds.review_merge(1, forge_name=None)
        assert merge_exit.value.exit_code == 2

    _, _, clone, _, fork_head = _create_origin_and_clone(
        tmp_path / "cli_fork",
        base_files={"README.md": "base\n"},
        fork_files={".github/workflows/ci.yml": "name: ci\n"},
        pr_number=1,
    )
    db = tmp_path / "cli_fork" / "findings.db"
    record_review_integrity(db, pr_number=1, head_sha=fork_head, n_reviewers=4, n_unparsed=0)
    nested = clone / "nested" / "subdir"
    nested.mkdir(parents=True)
    monkeypatch.chdir(nested)
    monkeypatch.delenv("REPOACH_INTEGRATION_BRANCH", raising=False)
    monkeypatch.delenv("INTEGRATION_BRANCH", raising=False)
    monkeypatch.setenv("REPOACH_DB_PATH", str(db))
    monkeypatch.setattr(config, "_settings", None)
    _patch_green_ci(monkeypatch)

    forge = _LocalGitForge(clone, head_sha=fork_head)
    auto_select_cwds: list[Path | None] = []
    cli_select_calls: list[tuple[str | None, Path | None]] = []

    def _auto_select(*, cwd: Path | None = None, **_kwargs: object) -> _LocalGitForge:
        auto_select_cwds.append(cwd)
        return forge

    def _cli_select(
        *, override: str | None = None, cwd: Path | None = None, **_kwargs: object
    ) -> _LocalGitForge:
        cli_select_calls.append((override, cwd))
        return forge

    monkeypatch.setattr(auto_merge, "select_forge", _auto_select)
    monkeypatch.setattr(review_cmds, "select_forge", _cli_select)

    capsys.readouterr()
    with pytest.raises(typer.Exit) as cli_gate_exit:
        review_cmds.review_gate(1, forge_name=None, spec=None, provider=None, keep_tree=False)
    gate_out, _ = capsys.readouterr()
    assert cli_gate_exit.value.exit_code == 5
    gate_payload = json.loads(gate_out)
    assert gate_payload["merge"] is False
    assert gate_payload["reasons"] == ["fork freeze protected path touched"]

    capsys.readouterr()
    with pytest.raises(typer.Exit) as cli_merge_exit:
        review_cmds.review_merge(1, forge_name=None)
    merge_out, _ = capsys.readouterr()
    assert cli_merge_exit.value.exit_code == 5
    merge_payload = json.loads(merge_out)
    assert merge_payload["outcome"] == OUTCOME_SKIP_GATE
    assert "fork freeze protected path touched" in merge_payload["notes"]
    assert auto_select_cwds == [clone.resolve(), clone.resolve()]

    capsys.readouterr()
    with pytest.raises(typer.Exit) as override_gate_exit:
        review_cmds.review_gate(1, forge_name="github", spec=None, provider=None, keep_tree=False)
    assert override_gate_exit.value.exit_code == 5

    capsys.readouterr()
    with pytest.raises(typer.Exit) as override_merge_exit:
        review_cmds.review_merge(1, forge_name="github")
    assert override_merge_exit.value.exit_code == 5
    assert cli_select_calls == [
        ("github", clone.resolve()),
        ("github", clone.resolve()),
    ]
    assert forge.merge_calls == 0
