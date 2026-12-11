"""Offline proofs that coder auto-fix refuses unverified PR provenance."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import typer

from repoach.cli import review_cmds
from repoach.forge import ForgeError, PullRequest
from repoach.forge.github import DEFAULT_REQUIRED_CHECK_NAMES, GitHubForge
from repoach.forge.gitlab import GitLabForge
from repoach.forge.runner import CommandResult
from repoach.review.coder_findings import (
    CoderFindingsResult,
    ReasonCode,
    run_coder_fix_from_findings,
)

_HEAD_SHA = "a" * 40


def _forge_for(provenance: object) -> MagicMock:
    forge = MagicMock()
    forge.name = "github"
    if provenance == "unreadable":
        forge.pull_request.side_effect = ForgeError("provenance unavailable")
    elif provenance == "missing":
        forge.pull_request.return_value = SimpleNamespace(base_ref="develop")
    else:
        forge.pull_request.return_value = PullRequest(
            number=1,
            base_ref="develop",
            head_ref="feat/x",
            head_sha="head123",
            is_cross_repository=provenance == "fork",
        )
    return forge


def _github_pr_payload(
    provenance: object = False, *, include_field: bool = True
) -> dict[str, object]:
    payload: dict[str, object] = {
        "number": 1,
        "title": "feat: test provenance",
        "body": "",
        "headRefName": "feat/provenance",
        "baseRefName": "develop",
        "author": {"login": "maintainer"},
        "state": "OPEN",
        "url": "https://forge.example.com/org/project/pull/1",
        "headRefOid": _HEAD_SHA,
        "isDraft": False,
    }
    if include_field:
        payload["isCrossRepository"] = provenance
    return payload


def _green_github_check_runs() -> str:
    rows = [
        {
            "name": name,
            "status": "COMPLETED",
            "conclusion": "SUCCESS",
            "startedAt": "2026-12-10T00:00:00Z",
            "completedAt": "2026-12-10T00:01:00Z",
            "headSha": _HEAD_SHA,
        }
        for name in DEFAULT_REQUIRED_CHECK_NAMES
    ]
    return "\n".join(json.dumps(row) for row in rows)


def _real_github_forge(
    root: Path, payload: dict[str, object]
) -> tuple[GitHubForge, list[list[str]]]:
    root.mkdir(parents=True, exist_ok=True)
    gh_bin = root / "gh"
    gh_bin.write_text("", encoding="utf-8")
    forge = GitHubForge(cwd=root, gh_path=str(gh_bin), bot_login="github-actions[bot]")
    calls: list[list[str]] = []

    def _spawn(argv: list[str], *, input_data: str | None = None) -> CommandResult:
        _ = input_data
        calls.append(list(argv))
        args = argv[1:]
        if args[:2] == ["pr", "view"]:
            fields = args[args.index("--json") + 1].split(",")
            assert "isCrossRepository" in fields
            return CommandResult(returncode=0, stdout=json.dumps(payload), stderr="", argv=argv)
        if args[:2] == ["pr", "checks"]:
            return CommandResult(returncode=0, stdout="[]", stderr="", argv=argv)
        if args[:1] == ["api"] and "/check-runs" in args[1]:
            return CommandResult(
                returncode=0, stdout=_green_github_check_runs(), stderr="", argv=argv
            )
        raise AssertionError(f"unexpected gh subprocess call: {argv}")

    forge._spawn = _spawn
    return forge, calls


def _gitlab_mr_payload(**project_ids: object) -> dict[str, object]:
    return {
        "iid": 1,
        "title": "feat: test provenance",
        "description": "",
        "state": "opened",
        "sha": _HEAD_SHA,
        "source_branch": "feat/provenance",
        "target_branch": "develop",
        "web_url": "https://forge.example.com/org/project/-/merge_requests/1",
        "author": {"username": "maintainer"},
        "draft": False,
        "head_pipeline": {
            "id": 900,
            "status": "success",
            "sha": _HEAD_SHA,
            "web_url": "https://forge.example.com/org/project/-/pipelines/900",
        },
        **project_ids,
    }


def _real_gitlab_forge(
    root: Path, payload: dict[str, object]
) -> tuple[GitLabForge, list[list[str]]]:
    root.mkdir(parents=True, exist_ok=True)
    glab_bin = root / "glab"
    glab_bin.write_text("", encoding="utf-8")
    forge = GitLabForge(cwd=root, glab_path=str(glab_bin), bot_username="repoach-bot")
    calls: list[list[str]] = []

    def _spawn(argv: list[str], *, input_data: str | None = None) -> CommandResult:
        _ = input_data
        calls.append(list(argv))
        args = argv[1:]
        if args == ["api", "projects/:id/merge_requests/1"]:
            return CommandResult(returncode=0, stdout=json.dumps(payload), stderr="", argv=argv)
        if args == ["api", "--paginate", "projects/:id/pipelines/900/jobs?per_page=100"]:
            return CommandResult(returncode=0, stdout="[]", stderr="", argv=argv)
        raise AssertionError(f"unexpected glab subprocess call: {argv}")

    forge._spawn = _spawn
    return forge, calls


@pytest.mark.parametrize("provenance", ["fork", "missing", "unreadable"])
def test_run_coder_fix_from_findings_refuses_unverified_provenance(
    tmp_path: Path, provenance: str
) -> None:
    forge = _forge_for(provenance)
    coder = MagicMock()
    db = tmp_path / "review.db"

    result = run_coder_fix_from_findings(
        1, forge=forge, repo_root=tmp_path, coder=coder, db_path=db
    )

    assert result.reason_code is ReasonCode.FORK_PR_REFUSED
    assert result.pushed is False
    assert result.no_op_reason
    assert not db.exists()
    forge.diff.assert_not_called()
    coder.respond_to_findings.assert_not_called()


@pytest.mark.parametrize(
    ("include_field", "raw_value"),
    [
        pytest.param(False, None, id="missing-key"),
        pytest.param(True, None, id="null"),
        pytest.param(True, "false", id="string-false"),
        pytest.param(True, "true", id="string-true"),
        pytest.param(True, "", id="empty-string"),
        pytest.param(True, 0, id="int-zero"),
        pytest.param(True, 1, id="int-one"),
        pytest.param(True, [], id="empty-list"),
        pytest.param(True, {}, id="empty-dict"),
    ],
)
def test_github_adapter_to_coder_refuses_missing_null_or_malformed_provenance(
    tmp_path: Path, include_field: bool, raw_value: object
) -> None:
    payload = _github_pr_payload(raw_value, include_field=include_field)
    forge, calls = _real_github_forge(tmp_path, payload)
    coder = MagicMock()
    db = tmp_path / "review.db"

    result = run_coder_fix_from_findings(
        1, forge=forge, repo_root=tmp_path, coder=coder, db_path=db
    )

    assert result.reason_code is ReasonCode.FORK_PR_REFUSED
    assert result.pushed is False
    assert result.no_op_reason == "same-repository provenance missing or unreadable; refusing"
    assert not db.exists()
    assert len(calls) == 1
    coder.respond_to_findings.assert_not_called()


def test_github_adapter_to_coder_valid_controls(tmp_path: Path, base_resolves: None) -> None:
    _ = base_resolves
    fork_root = tmp_path / "fork"
    fork_forge, fork_calls = _real_github_forge(fork_root, _github_pr_payload(True))
    fork_coder = MagicMock()
    fork_db = fork_root / "review.db"

    fork_result = run_coder_fix_from_findings(
        1, forge=fork_forge, repo_root=fork_root, coder=fork_coder, db_path=fork_db
    )

    assert fork_result.reason_code is ReasonCode.FORK_PR_REFUSED
    assert fork_result.pushed is False
    assert fork_result.no_op_reason == "cross-repository pull request refused"
    assert not fork_db.exists()
    assert len(fork_calls) == 1
    fork_coder.respond_to_findings.assert_not_called()

    same_root = tmp_path / "same_repo"
    same_forge, same_calls = _real_github_forge(same_root, _github_pr_payload(False))
    same_coder = MagicMock()
    same_db = same_root / "review.db"

    same_result = run_coder_fix_from_findings(
        1, forge=same_forge, repo_root=same_root, coder=same_coder, db_path=same_db
    )

    assert same_result.reason_code is ReasonCode.NO_FIXES
    assert same_result.pushed is False
    assert same_result.no_op_reason == "no open blocking findings to resolve"
    assert same_db.exists()
    assert len(same_calls) == 3
    same_coder.respond_to_findings.assert_not_called()


@pytest.mark.parametrize(
    "project_ids",
    [
        pytest.param({}, id="missing-both"),
        pytest.param({"source_project_id": 11}, id="missing-target"),
        pytest.param({"target_project_id": 22}, id="missing-source"),
        pytest.param({"source_project_id": None, "target_project_id": 22}, id="null-source"),
        pytest.param({"source_project_id": "22", "target_project_id": 22}, id="string-source"),
        pytest.param({"source_project_id": False, "target_project_id": 22}, id="bool-source"),
        pytest.param({"source_project_id": True, "target_project_id": True}, id="bool-equal"),
    ],
)
def test_gitlab_adapter_to_coder_refuses_missing_null_or_malformed_provenance(
    tmp_path: Path, project_ids: dict[str, object]
) -> None:
    forge, calls = _real_gitlab_forge(tmp_path, _gitlab_mr_payload(**project_ids))
    coder = MagicMock()
    db = tmp_path / "review.db"

    result = run_coder_fix_from_findings(
        1, forge=forge, repo_root=tmp_path, coder=coder, db_path=db
    )

    assert result.reason_code is ReasonCode.FORK_PR_REFUSED
    assert result.pushed is False
    assert result.no_op_reason == "same-repository provenance missing or unreadable; refusing"
    assert not db.exists()
    assert len(calls) == 1
    coder.respond_to_findings.assert_not_called()


def test_gitlab_adapter_to_coder_valid_controls(tmp_path: Path, base_resolves: None) -> None:
    _ = base_resolves
    fork_root = tmp_path / "fork"
    fork_forge, fork_calls = _real_gitlab_forge(
        fork_root, _gitlab_mr_payload(source_project_id=11, target_project_id=22)
    )
    fork_coder = MagicMock()
    fork_db = fork_root / "review.db"

    fork_result = run_coder_fix_from_findings(
        1, forge=fork_forge, repo_root=fork_root, coder=fork_coder, db_path=fork_db
    )

    assert fork_result.reason_code is ReasonCode.FORK_PR_REFUSED
    assert fork_result.pushed is False
    assert fork_result.no_op_reason == "cross-repository pull request refused"
    assert not fork_db.exists()
    assert len(fork_calls) == 1
    fork_coder.respond_to_findings.assert_not_called()

    same_root = tmp_path / "same_repo"
    same_forge, same_calls = _real_gitlab_forge(
        same_root, _gitlab_mr_payload(source_project_id=22, target_project_id=22)
    )
    same_coder = MagicMock()
    same_db = same_root / "review.db"

    same_result = run_coder_fix_from_findings(
        1, forge=same_forge, repo_root=same_root, coder=same_coder, db_path=same_db
    )

    assert same_result.reason_code is ReasonCode.NO_FIXES
    assert same_result.pushed is False
    assert same_result.no_op_reason == "no open blocking findings to resolve"
    assert same_db.exists()
    assert len(same_calls) == 4
    same_coder.respond_to_findings.assert_not_called()


def test_reason_code_fork_pr_refused_and_cli_exit_code(monkeypatch: pytest.MonkeyPatch) -> None:
    assert ReasonCode.FORK_PR_REFUSED == "fork_pr_refused"
    monkeypatch.setattr(
        review_cmds,
        "run_coder_fix_from_findings",
        lambda pr, **_kwargs: CoderFindingsResult(
            pr_number=pr,
            pushed=False,
            no_op_reason="cross-repository pull request refused",
            reason_code=ReasonCode.FORK_PR_REFUSED,
        ),
    )

    with pytest.raises(typer.Exit) as exc:
        review_cmds.review_fix(8, forge_name=None)

    assert exc.value.exit_code == 4
