"""Tests for ``repoach ci approve-fork`` (SP-FORK-CI-SHA-BOUND-APPROVAL)."""

from __future__ import annotations

import json
from collections.abc import Callable

import pytest

from repoach.ci_entry.approve_fork import (
    _HEAD_SHA_RE,
    _gh_json,
    _gh_list,
    _is_rest_fork_pr,
    _touches_github_dir,
    run_approval,
)
from repoach.forge.runner import CommandResult


def gh_ok(stdout: str = "", *, argv: list[str] | None = None) -> CommandResult:
    return CommandResult(returncode=0, stdout=stdout, stderr="", argv=argv or ["gh"])


def gh_fail(stderr: str = "boom", *, returncode: int = 1) -> CommandResult:
    return CommandResult(returncode=returncode, stdout="", stderr=stderr, argv=["gh"])


class ScriptedSeams:
    """Boundary fake: scripted ``gh``/``git`` answers at the process seam."""

    def __init__(self) -> None:
        self.gh_calls: list[list[str]] = []
        self.git_calls: list[list[str]] = []
        self._gh_handler: Callable[[list[str]], CommandResult] = lambda a: gh_ok("{}", argv=a)
        self._git_handler: Callable[[list[str]], CommandResult] = lambda a: gh_ok("", argv=a)

    def run_gh(self, args: list[str]) -> CommandResult:
        self.gh_calls.append(list(args))
        return self._gh_handler(args)

    def run_git(self, args: list[str]) -> CommandResult:
        self.git_calls.append(list(args))
        return self._git_handler(args)

    @property
    def posts(self) -> list[list[str]]:
        return [a for a in self.gh_calls if "--method" in a and "POST" in a]


def _make_happy_seams(
    head: str = "a" * 40,
    merge_sha: str = "b" * 40,
    merge_blob_sha: str = "c" * 40,
    develop_blob_sha: str = "c" * 40,
    changed_files: int = 1,
) -> ScriptedSeams:
    seams = ScriptedSeams()

    def gh_dispatch(args: list[str]) -> CommandResult:
        # PR view
        if args == ["api", "repos/:owner/:repo/pulls/42"]:
            return gh_ok(
                json.dumps(
                    {
                        "number": 42,
                        "state": "open",
                        "base": {
                            "ref": "develop",
                            "repo": {"id": 1001, "full_name": "repoachhq/repoach"},
                        },
                        "head": {
                            "sha": head,
                            "repo": {"id": 2002, "full_name": "outside/repoach"},
                        },
                        "merge_commit_sha": merge_sha,
                        "changed_files": changed_files,
                    }
                ),
                argv=args,
            )
        # PR files
        if args[:3] == ["api", "--paginate", "--slurp"] and "pulls/42/files" in args[3]:
            return gh_ok(
                json.dumps([[{"filename": "src/example.py", "previous_filename": None}]]),
                argv=args,
            )
        # Workflow runs - GitHub returns objects with 'workflow_runs' key
        if args[:3] == ["api", "--paginate", "--slurp"] and "actions/runs" in args[3]:
            return gh_ok(
                json.dumps(
                    [
                        [
                            {
                                "total_count": 3,
                                "workflow_runs": [
                                    {
                                        "id": 100,
                                        "head_sha": head,
                                        "status": "action_required",
                                        "path": ".github/workflows/ci.yml",
                                    },
                                    {
                                        "id": 101,
                                        "head_sha": head,
                                        "status": "action_required",
                                        "path": ".github/workflows/shellcheck.yml",
                                    },
                                    {
                                        "id": 102,
                                        "head_sha": head,
                                        "status": "action_required",
                                        "path": ".github/workflows/auto-review.yml",
                                    },
                                ],
                            }
                        ]
                    ]
                ),
                argv=args,
            )
        # Blob SHAs at merge_commit_sha
        if args == ["api", f"repos/:owner/:repo/contents/.github/workflows/ci.yml?ref={merge_sha}"]:
            return gh_ok(json.dumps({"sha": merge_blob_sha}), argv=args)
        if args == [
            "api",
            f"repos/:owner/:repo/contents/.github/workflows/shellcheck.yml?ref={merge_sha}",
        ]:
            return gh_ok(json.dumps({"sha": merge_blob_sha}), argv=args)
        if args == [
            "api",
            f"repos/:owner/:repo/contents/.github/affected-jobs.toml?ref={merge_sha}",
        ]:
            return gh_ok(json.dumps({"sha": merge_blob_sha}), argv=args)
        # POST approve
        if args[:3] == ["api", "--method", "POST"] and "approve" in args[-1]:
            return gh_ok("{}", argv=args)
        return gh_fail(f"unexpected gh args: {args}")

    def git_dispatch(args: list[str]) -> CommandResult:
        if args == ["ls-remote", "origin", "refs/pull/42/head"]:
            return gh_ok(f"{head}\trefs/pull/42/head", argv=args)
        if args[:3] == ["ls-tree", "origin/develop", "--"]:
            path = args[3]
            return gh_ok(f"100644 blob {develop_blob_sha}\t{path}", argv=args)
        return gh_fail(f"unexpected git args: {args}")

    seams._gh_handler = gh_dispatch
    seams._git_handler = git_dispatch
    return seams


def _seams_with_pr_view(
    *,
    state: str = "open",
    base_ref: str = "develop",
    head_sha: str = "a" * 40,
    merge_sha: str = "b" * 40,
    changed_files: int = 1,
    is_cross_repository: bool = True,
) -> ScriptedSeams:
    seams = ScriptedSeams()

    def gh_dispatch(args: list[str]) -> CommandResult:
        if args == ["api", "repos/:owner/:repo/pulls/42"]:
            head_repo = (
                {"id": 2002, "full_name": "outside/repoach"}
                if is_cross_repository
                else {"id": 1001, "full_name": "repoachhq/repoach"}
            )
            return gh_ok(
                json.dumps(
                    {
                        "number": 42,
                        "state": state,
                        "base": {
                            "ref": base_ref,
                            "repo": {"id": 1001, "full_name": "repoachhq/repoach"},
                        },
                        "head": {"sha": head_sha, "repo": head_repo},
                        "merge_commit_sha": merge_sha,
                        "changed_files": changed_files,
                    }
                ),
                argv=args,
            )
        # PR files
        if args[:3] == ["api", "--paginate", "--slurp"] and "pulls/42/files" in args[3]:
            return gh_ok(json.dumps([[]]), argv=args)
        # Workflow runs
        if args[:3] == ["api", "--paginate", "--slurp"] and "actions/runs" in args[3]:
            return gh_ok(json.dumps([{"total_count": 0, "workflow_runs": []}]), argv=args)
        # Blob SHAs at merge_commit_sha (only if merge_sha provided)
        if merge_sha and args == [
            "api",
            f"repos/:owner/:repo/contents/.github/workflows/ci.yml?ref={merge_sha}",
        ]:
            return gh_ok(json.dumps({"sha": "c" * 40}), argv=args)
        if merge_sha and args == [
            "api",
            f"repos/:owner/:repo/contents/.github/workflows/shellcheck.yml?ref={merge_sha}",
        ]:
            return gh_ok(json.dumps({"sha": "c" * 40}), argv=args)
        if merge_sha and args == [
            "api",
            f"repos/:owner/:repo/contents/.github/affected-jobs.toml?ref={merge_sha}",
        ]:
            return gh_ok(json.dumps({"sha": "c" * 40}), argv=args)
        return gh_fail(f"unexpected gh args: {args}")

    def git_dispatch(args: list[str]) -> CommandResult:
        if args == ["ls-remote", "origin", "refs/pull/42/head"]:
            return gh_ok(f"{head_sha}\trefs/pull/42/head", argv=args)
        if args[:3] == ["ls-tree", "origin/develop", "--"]:
            path = args[3]
            return gh_ok(f"100644 blob {'c' * 40}\t{path}", argv=args)
        return gh_fail(f"unexpected git args: {args}")

    seams._gh_handler = gh_dispatch
    seams._git_handler = git_dispatch
    return seams


class TestTouchesGithubDir:
    def test_protected_root(self) -> None:
        assert _touches_github_dir(".github") is True

    def test_protected_subdir(self) -> None:
        assert _touches_github_dir(".github/workflows/ci.yml") is True

    def test_protected_with_leading_slash(self) -> None:
        assert _touches_github_dir("/.github/workflows/ci.yml") is True

    def test_outside_is_safe(self) -> None:
        assert _touches_github_dir("src/x.py") is False
        assert _touches_github_dir("tests/unit/test_x.py") is False


class TestHeadShaRegex:
    def test_valid_lowercase(self) -> None:
        assert _HEAD_SHA_RE.fullmatch("a" * 40) is not None

    def test_valid_mixed_rejected(self) -> None:
        assert _HEAD_SHA_RE.fullmatch("A" * 40) is None

    def test_too_short(self) -> None:
        assert _HEAD_SHA_RE.fullmatch("a" * 39) is None

    def test_too_long(self) -> None:
        assert _HEAD_SHA_RE.fullmatch("a" * 41) is None


def test_detects_fork_from_rest_head_and_base_repo_without_is_cross_repository() -> None:
    fork = _seams_with_pr_view(is_cross_repository=True, changed_files=0)
    fork_report = run_approval(42, "a" * 40, fork, dry_run=True)

    assert fork_report.ok is True
    assert fork_report.refusal is None

    same_repo = _seams_with_pr_view(is_cross_repository=False, changed_files=0)
    same_report = run_approval(42, "a" * 40, same_repo, dry_run=True)

    assert same_report.ok is False
    assert "cross-repository" in same_report.refusal
    assert same_repo.posts == []


def test_refuses_when_head_mismatches_api_or_ls_remote() -> None:
    api_mismatch = _seams_with_pr_view(head_sha="b" * 40)
    api_report = run_approval(42, "a" * 40, api_mismatch)

    assert api_report.ok is False
    assert "API head" in api_report.refusal
    assert api_mismatch.posts == []

    ls_remote_mismatch = _seams_with_pr_view(head_sha="a" * 40)

    def git_dispatch(args: list[str]) -> CommandResult:
        if args == ["ls-remote", "origin", "refs/pull/42/head"]:
            return gh_ok(f"{'c' * 40}\trefs/pull/42/head", argv=args)
        return gh_fail("unexpected")

    ls_remote_mismatch._git_handler = git_dispatch
    ls_remote_report = run_approval(42, "a" * 40, ls_remote_mismatch)

    assert ls_remote_report.ok is False
    assert "ls-remote head" in ls_remote_report.refusal
    assert "TOCTOU" in ls_remote_report.refusal
    assert ls_remote_mismatch.posts == []


def test_refuses_same_repo_or_non_develop_or_closed_pr() -> None:
    same_repo = _seams_with_pr_view(is_cross_repository=False)
    same_repo_report = run_approval(42, "a" * 40, same_repo)

    assert same_repo_report.ok is False
    assert "cross-repository" in same_repo_report.refusal
    assert same_repo.posts == []

    non_develop = _seams_with_pr_view(base_ref="main")
    non_develop_report = run_approval(42, "a" * 40, non_develop)

    assert non_develop_report.ok is False
    assert "targets" in non_develop_report.refusal and "develop" in non_develop_report.refusal
    assert non_develop.posts == []

    closed = _seams_with_pr_view(state="closed")
    closed_report = run_approval(42, "a" * 40, closed)

    assert closed_report.ok is False
    assert "closed" in closed_report.refusal
    assert closed.posts == []


def test_is_rest_fork_pr_ids_take_precedence_over_full_name() -> None:
    assert (
        _is_rest_fork_pr(
            {
                "base": {"repo": {"id": 1001, "full_name": "repoachhq/repoach"}},
                "head": {"repo": {"full_name": "outside/repoach"}},
            }
        )
        is False
    )
    assert (
        _is_rest_fork_pr(
            {
                "base": {"repo": {"full_name": "repoachhq/repoach"}},
                "head": {"repo": {"id": 2002, "full_name": "outside/repoach"}},
            }
        )
        is False
    )
    assert (
        _is_rest_fork_pr(
            {
                "base": {"repo": {"id": 1001, "full_name": "repoachhq/repoach"}},
                "head": {"repo": {"id": 1001, "full_name": "outside/repoach"}},
            }
        )
        is False
    )


class TestApproveFork:
    def test_happy_path_approves_ci_and_shellcheck_only(self) -> None:
        seams = _make_happy_seams()
        report = run_approval(42, "a" * 40, seams, dry_run=False)

        assert report.ok is True
        assert report.refusal is None
        assert report.eligible_run_ids == [100, 101]
        assert report.approved_run_ids == [100, 101]
        assert len(seams.posts) == 2
        assert all("approve" in " ".join(a) for a in seams.posts)
        held_paths = {h.path for h in report.held_back}
        assert ".github/workflows/auto-review.yml" in held_paths

    def test_dry_run_issues_no_post(self) -> None:
        seams = _make_happy_seams()
        report = run_approval(42, "a" * 40, seams, dry_run=True)

        assert report.ok is True
        assert report.eligible_run_ids == [100, 101]
        assert report.approved_run_ids == []
        assert seams.posts == []

    def test_refuses_when_head_mismatches_api_head(self) -> None:
        seams = _seams_with_pr_view(head_sha="b" * 40)
        report = run_approval(42, "a" * 40, seams)

        assert report.ok is False
        assert "API head" in report.refusal
        assert seams.posts == []

    def test_refuses_when_head_mismatches_ls_remote(self) -> None:
        seams = _seams_with_pr_view(head_sha="a" * 40)

        def git_dispatch(args: list[str]) -> CommandResult:
            if args == ["ls-remote", "origin", "refs/pull/42/head"]:
                return gh_ok(f"{'c' * 40}\trefs/pull/42/head", argv=args)
            return gh_fail("unexpected")

        seams._git_handler = git_dispatch

        report = run_approval(42, "a" * 40, seams)

        assert report.ok is False
        assert "ls-remote head" in report.refusal
        assert "TOCTOU" in report.refusal
        assert seams.posts == []

    def test_refuses_malformed_head(self) -> None:
        seams = _make_happy_seams()
        report = run_approval(42, "not-a-sha", seams)

        assert report.ok is False
        assert "40-hex" in report.refusal
        assert seams.posts == []

    def test_refuses_same_repo_pr(self) -> None:
        seams = _seams_with_pr_view(is_cross_repository=False)
        report = run_approval(42, "a" * 40, seams)

        assert report.ok is False
        assert "cross-repository" in report.refusal
        assert seams.posts == []

    def test_refuses_when_rest_repo_provenance_missing_or_malformed(self) -> None:
        base_repo = {"id": 1001, "full_name": "repoachhq/repoach"}
        fork_repo = {"id": 2002, "full_name": "outside/repoach"}

        assert _is_rest_fork_pr({"base": {"repo": base_repo}, "head": {"repo": None}}) is False
        assert _is_rest_fork_pr({"base": {}, "head": {"repo": fork_repo}}) is False
        assert (
            _is_rest_fork_pr({"base": {"repo": {"id": True}}, "head": {"repo": {"id": False}}})
            is False
        )
        assert (
            _is_rest_fork_pr({"base": {"repo": {"full_name": ""}}, "head": {"repo": fork_repo}})
            is False
        )
        assert (
            _is_rest_fork_pr(
                {
                    "base": {"repo": {"id": 1001, "full_name": "repoachhq/repoach"}},
                    "head": {"repo": {"id": True, "full_name": "outside/repoach"}},
                }
            )
            is False
        )
        assert (
            _is_rest_fork_pr(
                {
                    "base": {"repo": {"full_name": "RepoachHQ/Repoach"}},
                    "head": {"repo": {"full_name": "repoachhq/repoach"}},
                }
            )
            is False
        )
        assert (
            _is_rest_fork_pr(
                {
                    "base": {"repo": {"full_name": "repoachhq/repoach"}},
                    "head": {"repo": {"full_name": "outside/repoach"}},
                }
            )
            is True
        )

    def test_refuses_non_develop_base(self) -> None:
        seams = _seams_with_pr_view(base_ref="main")
        report = run_approval(42, "a" * 40, seams)

        assert report.ok is False
        assert "targets" in report.refusal and "develop" in report.refusal
        assert seams.posts == []

    def test_refuses_closed_pr(self) -> None:
        seams = _seams_with_pr_view(state="closed")
        report = run_approval(42, "a" * 40, seams)

        assert report.ok is False
        assert "closed" in report.refusal
        assert seams.posts == []

    def test_refuses_any_diff_touching_github_including_rename(self) -> None:
        # filename touches .github/
        seams = ScriptedSeams()

        def gh_dispatch(args: list[str]) -> CommandResult:
            if args == ["api", "repos/:owner/:repo/pulls/42"]:
                return gh_ok(
                    json.dumps(
                        {
                            "number": 42,
                            "state": "open",
                            "base": {
                                "ref": "develop",
                                "repo": {"id": 1001, "full_name": "repoachhq/repoach"},
                            },
                            "head": {
                                "sha": "a" * 40,
                                "repo": {"id": 2002, "full_name": "outside/repoach"},
                            },
                            "merge_commit_sha": "b" * 40,
                            "changed_files": 1,
                        }
                    ),
                    argv=args,
                )
            if args[:3] == ["api", "--paginate", "--slurp"] and "pulls/42/files" in args[3]:
                return gh_ok(
                    json.dumps(
                        [[{"filename": ".github/workflows/ci.yml", "previous_filename": None}]]
                    ),
                    argv=args,
                )
            return gh_fail("unexpected")

        seams._gh_handler = gh_dispatch
        seams._git_handler = lambda a: gh_ok(f"{'a' * 40}\trefs/pull/42/head", argv=a)

        report = run_approval(42, "a" * 40, seams)
        assert report.ok is False
        assert "protected path" in report.refusal
        assert ".github/workflows/ci.yml" in report.refusal
        assert seams.posts == []

        # previous_filename (rename from .github/)
        seams2 = ScriptedSeams()

        def gh_dispatch2(args: list[str]) -> CommandResult:
            if args == ["api", "repos/:owner/:repo/pulls/42"]:
                return gh_ok(
                    json.dumps(
                        {
                            "number": 42,
                            "state": "open",
                            "base": {
                                "ref": "develop",
                                "repo": {"id": 1001, "full_name": "repoachhq/repoach"},
                            },
                            "head": {
                                "sha": "a" * 40,
                                "repo": {"id": 2002, "full_name": "outside/repoach"},
                            },
                            "merge_commit_sha": "b" * 40,
                            "changed_files": 1,
                        }
                    ),
                    argv=args,
                )
            if args[:3] == ["api", "--paginate", "--slurp"] and "pulls/42/files" in args[3]:
                return gh_ok(
                    json.dumps(
                        [
                            [
                                {
                                    "filename": "src/x.py",
                                    "previous_filename": ".github/affected-jobs.toml",
                                }
                            ]
                        ]
                    ),
                    argv=args,
                )
            return gh_fail("unexpected")

        seams2._gh_handler = gh_dispatch2
        seams2._git_handler = lambda a: gh_ok(f"{'a' * 40}\trefs/pull/42/head", argv=a)

        report2 = run_approval(42, "a" * 40, seams2)
        assert report2.ok is False
        assert "protected path" in report2.refusal
        assert ".github/affected-jobs.toml" in report2.refusal

    def test_refuses_when_merge_commit_workflow_differs_from_origin_develop(self) -> None:
        # merge_blob_sha differs from develop_blob_sha
        seams = _make_happy_seams(merge_blob_sha="different" + "c" * 31, develop_blob_sha="c" * 40)
        report = run_approval(42, "a" * 40, seams)

        assert report.ok is False
        assert "differs from origin/develop" in report.refusal
        assert seams.posts == []

    def test_refuses_when_changed_files_mismatch(self) -> None:
        seams = _make_happy_seams(changed_files=5)
        # files list only returns 1 file
        report = run_approval(42, "a" * 40, seams)

        assert report.ok is False
        assert "incomplete" in report.refusal
        assert seams.posts == []

    def test_refuses_when_merge_commit_sha_unavailable(self) -> None:
        seams = _seams_with_pr_view(merge_sha="", changed_files=0)
        report = run_approval(42, "a" * 40, seams)

        assert report.ok is False
        assert "merge_commit_sha unavailable" in report.refusal
        assert seams.posts == []

    def test_approves_only_allowlisted_held_runs_at_exact_sha(self) -> None:
        seams = _make_happy_seams()
        report = run_approval(42, "a" * 40, seams, dry_run=False)

        assert report.ok is True
        assert report.eligible_run_ids == [100, 101]
        held_paths = {h.path for h in report.held_back}
        assert ".github/workflows/auto-review.yml" in held_paths
        assert ".github/workflows/ci.yml" not in held_paths
        assert ".github/workflows/shellcheck.yml" not in held_paths
        assert len(seams.posts) == 2

    def test_rejects_runs_at_different_sha(self) -> None:
        seams = ScriptedSeams()

        def gh_dispatch(args: list[str]) -> CommandResult:
            if args == ["api", "repos/:owner/:repo/pulls/42"]:
                return gh_ok(
                    json.dumps(
                        {
                            "number": 42,
                            "state": "open",
                            "base": {
                                "ref": "develop",
                                "repo": {"id": 1001, "full_name": "repoachhq/repoach"},
                            },
                            "head": {
                                "sha": "a" * 40,
                                "repo": {"id": 2002, "full_name": "outside/repoach"},
                            },
                            "merge_commit_sha": "b" * 40,
                            "changed_files": 1,
                        }
                    ),
                    argv=args,
                )
            if args[:3] == ["api", "--paginate", "--slurp"] and "pulls/42/files" in args[3]:
                return gh_ok(json.dumps([[{"filename": "src/example.py"}]]), argv=args)
            if args[:3] == ["api", "--paginate", "--slurp"] and "actions/runs" in args[3]:
                # Run at different SHA should be ignored
                return gh_ok(
                    json.dumps(
                        [
                            [
                                {
                                    "total_count": 1,
                                    "workflow_runs": [
                                        {
                                            "id": 999,
                                            "head_sha": "different" + "a" * 33,
                                            "status": "action_required",
                                            "path": ".github/workflows/ci.yml",
                                        },
                                    ],
                                }
                            ]
                        ]
                    ),
                    argv=args,
                )
            # Blob SHAs at merge_commit_sha
            if args == [
                "api",
                "repos/:owner/:repo/contents/.github/workflows/ci.yml?ref=b" + "b" * 39,
            ]:
                return gh_ok(json.dumps({"sha": "c" * 40}), argv=args)
            if args == [
                "api",
                "repos/:owner/:repo/contents/.github/workflows/shellcheck.yml?ref=b" + "b" * 39,
            ]:
                return gh_ok(json.dumps({"sha": "c" * 40}), argv=args)
            if args == [
                "api",
                "repos/:owner/:repo/contents/.github/affected-jobs.toml?ref=b" + "b" * 39,
            ]:
                return gh_ok(json.dumps({"sha": "c" * 40}), argv=args)
            return gh_fail("unexpected")

        seams._gh_handler = gh_dispatch

        def git_dispatch(args: list[str]) -> CommandResult:
            if args == ["ls-remote", "origin", "refs/pull/42/head"]:
                return gh_ok(f"{'a' * 40}\trefs/pull/42/head", argv=args)
            if args[:3] == ["ls-tree", "origin/develop", "--"]:
                path = args[3]
                return gh_ok(f"100644 blob {'c' * 40}\t{path}", argv=args)
            return gh_fail(f"unexpected git args: {args}")

        seams._git_handler = git_dispatch

        report = run_approval(42, "a" * 40, seams)
        assert report.ok is True
        assert report.eligible_run_ids == []
        assert report.approved_run_ids == []
        assert seams.posts == []


class TestGhJsonAndList:
    def test_gh_json_parses(self) -> None:
        seams = ScriptedSeams()
        seams._gh_handler = lambda a: gh_ok('{"key": "value"}', argv=a)
        assert _gh_json(seams, ["api", "test"]) == {"key": "value"}

    def test_gh_json_raises_on_non_ok(self) -> None:
        seams = ScriptedSeams()
        seams._gh_handler = lambda a: gh_fail("not found", returncode=404)
        with pytest.raises(Exception) as exc:
            _gh_json(seams, ["api", "test"])
        assert "failed" in str(exc.value)

    def test_gh_list_flattens_double_array(self) -> None:
        seams = ScriptedSeams()
        seams._gh_handler = lambda a: gh_ok("[[1,2],[3,4]]", argv=a)
        assert _gh_list(seams, "test") == [1, 2, 3, 4]

    def test_gh_list_passes_through_single_array(self) -> None:
        seams = ScriptedSeams()
        seams._gh_handler = lambda a: gh_ok('[{"a": 1}, {"b": 2}]', argv=a)
        assert _gh_list(seams, "test") == [{"a": 1}, {"b": 2}]
