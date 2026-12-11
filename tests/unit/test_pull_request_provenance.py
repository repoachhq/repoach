"""Offline unit coverage for PullRequest provenance classification and fail-closed guards."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError

from repoach.forge.github import pull_request_from_github
from repoach.forge.gitlab import GitLabForge, pull_request_from_gitlab
from repoach.forge.protocol import MergeMethod, PullRequest
from repoach.forge.runner import CommandResult
from repoach.review.auto_merge import (
    OUTCOME_SKIP_GATE,
    _fork_context_of,
    evaluate_merge_gate,
    run_auto_merge,
)
from repoach.review.coder_findings import ReasonCode, run_coder_fix_from_findings
from repoach.review.findings import record_review_integrity
from repoach.review.merge_gate import ForkContext

_SHA = "e" * 40


def test_direct_pull_request_missing_both_provenance_fields_fails_closed() -> None:
    """Directly constructed PullRequest without provenance fields never reads as same-repo."""
    pr = PullRequest(
        number=1,
        base_ref="develop",
        head_ref="feat/x",
        state="open",
        head_sha=_SHA,
    )

    assert pr.is_cross_repository is None
    assert pr.provenance_known is False
    assert pr.verified_cross_repository is None
    assert ForkContext.from_pull_request(pr) is ForkContext.UNKNOWN
    assert _fork_context_of(pr) is ForkContext.UNKNOWN

    round_tripped = PullRequest.model_validate(pr.model_dump())
    assert round_tripped.is_cross_repository is None
    assert round_tripped.provenance_known is False
    assert _fork_context_of(round_tripped) is ForkContext.UNKNOWN


def test_explicit_boolean_provenance_reconciles_and_rejects_contradictions() -> None:
    """Explicit boolean provenance sets provenance_known; contradictory inputs are rejected."""
    same_repo = PullRequest(number=1, is_cross_repository=False)
    assert same_repo.provenance_known is True
    assert same_repo.verified_cross_repository is False
    assert _fork_context_of(same_repo) is ForkContext.SAME_REPO

    fork = PullRequest(number=2, is_cross_repository=True)
    assert fork.provenance_known is True
    assert fork.verified_cross_repository is True
    assert _fork_context_of(fork) is ForkContext.FORK

    explicit_none = PullRequest(number=3, is_cross_repository=None)
    assert explicit_none.provenance_known is False
    assert explicit_none.verified_cross_repository is None
    assert _fork_context_of(explicit_none) is ForkContext.UNKNOWN

    with pytest.raises(ValidationError):
        PullRequest(number=4, is_cross_repository=None, provenance_known=True)
    with pytest.raises(ValidationError):
        PullRequest(number=5, provenance_known=True)
    with pytest.raises(ValidationError):
        PullRequest(number=6, is_cross_repository=True, provenance_known=False)


def test_fork_context_of_refuses_unverified_gitlab_github_and_duck_typed_inputs() -> None:
    """Missing or malformed provenance on either forge or duck-typed objects yields UNKNOWN."""
    gitlab_missing = pull_request_from_gitlab(
        {"iid": 5, "source_branch": "feat/x", "target_branch": "develop"}
    )
    assert gitlab_missing.provenance_known is False
    assert gitlab_missing.verified_cross_repository is None
    assert _fork_context_of(gitlab_missing) is ForkContext.UNKNOWN

    gitlab_malformed = pull_request_from_gitlab(
        {"iid": 5, "source_project_id": "1", "target_project_id": 1}
    )
    assert _fork_context_of(gitlab_malformed) is ForkContext.UNKNOWN

    gitlab_same = pull_request_from_gitlab(
        {"iid": 5, "source_project_id": 1, "target_project_id": 1}
    )
    assert _fork_context_of(gitlab_same) is ForkContext.SAME_REPO

    gitlab_fork = pull_request_from_gitlab(
        {"iid": 5, "source_project_id": 1, "target_project_id": 2}
    )
    assert _fork_context_of(gitlab_fork) is ForkContext.FORK

    github_missing = pull_request_from_github({"number": 5}, number=5)
    assert _fork_context_of(github_missing) is ForkContext.UNKNOWN

    github_malformed = pull_request_from_github(
        {"number": 5, "isCrossRepository": "false"}, number=5
    )
    assert _fork_context_of(github_malformed) is ForkContext.UNKNOWN

    duck_missing_known = SimpleNamespace(is_cross_repository=False)
    assert ForkContext.from_pull_request(duck_missing_known) is ForkContext.UNKNOWN

    duck_non_bool = SimpleNamespace(is_cross_repository=0, provenance_known=True)
    assert ForkContext.from_pull_request(duck_non_bool) is ForkContext.UNKNOWN
    assert ForkContext.from_cross_repository(None) is ForkContext.UNKNOWN


def test_merge_gate_and_auto_merge_refuse_gitlab_mr_missing_project_ids(tmp_path: Path) -> None:
    """GitLab MR without project ids fails closed in evaluate_merge_gate and run_auto_merge."""
    db = tmp_path / "gate.db"
    record_review_integrity(db, pr_number=9, head_sha=_SHA, n_reviewers=4, n_unparsed=0)
    glab = tmp_path / "glab"
    glab.write_text("", encoding="utf-8")
    forge = GitLabForge(cwd=tmp_path, glab_path=str(glab), bot_username="bot")
    mr = {
        "iid": 9,
        "state": "opened",
        "sha": _SHA,
        "source_branch": "feat/x",
        "target_branch": "develop",
        "head_pipeline": {"id": 1, "status": "success", "sha": _SHA},
    }
    calls: list[list[str]] = []

    def spawn(argv: list[str], *, input_data: str | None = None) -> CommandResult:
        calls.append(list(argv))
        if Path(argv[0]).name == "git":
            assert argv[1:4] == ["ls-remote", "origin", "refs/merge-requests/9/head"], argv
            return CommandResult(0, f"{_SHA}\trefs/merge-requests/9/head\n", "", argv)
        if argv[1:3] == ["mr", "merge"]:
            raise AssertionError("unverified GitLab MR must never reach mr merge")
        endpoint = next((a for a in argv[1:] if "merge_requests/9" in a), "")
        if endpoint.endswith("/merge_requests/9"):
            return CommandResult(0, json.dumps(mr), "", argv)
        if "/discussions" in endpoint:
            return CommandResult(0, "[]", "", argv)
        if "/notes" in endpoint and "--method" in argv:
            return CommandResult(0, json.dumps({"id": 1, "body": ""}), "", argv)
        if "/notes" in endpoint:
            return CommandResult(0, "[]", "", argv)
        raise AssertionError(f"unexpected call {argv}")

    forge._spawn = spawn

    no_root_eval = evaluate_merge_gate(
        9,
        forge=forge,
        db_path=db,
        wait_seconds=0,
        poll_interval=1,
        sleep=lambda _s: None,
        repo_root=None,
    )
    assert no_root_eval.facts.fork_context is ForkContext.UNKNOWN
    assert no_root_eval.decision.merge is False
    assert no_root_eval.decision.reasons == ["fork context unknown"]
    assert not any(Path(argv[0]).name == "git" for argv in calls)

    evaluation = evaluate_merge_gate(
        9,
        forge=forge,
        db_path=db,
        wait_seconds=0,
        poll_interval=1,
        sleep=lambda _s: None,
        repo_root=tmp_path,
    )
    assert evaluation.facts.fork_context is ForkContext.UNKNOWN
    assert evaluation.decision.merge is False
    assert "fork context unknown" in evaluation.decision.reasons

    result = run_auto_merge(
        9,
        forge=forge,
        db_path=db,
        required_names=("pipeline",),
        wait_seconds=0,
        poll_interval=1,
        sleep=lambda _s: None,
        repo_root=tmp_path,
        merge_method=MergeMethod.SQUASH,
        delete_branch=True,
    )
    assert result.outcome == OUTCOME_SKIP_GATE
    assert "fork context unknown" in result.notes
    assert not any(argv[1:3] == ["mr", "merge"] for argv in calls)


@pytest.mark.parametrize(
    "pr_obj",
    [
        PullRequest(
            number=1,
            base_ref="develop",
            head_ref="feat/x",
            state="open",
            head_sha=_SHA,
        ),
        pull_request_from_gitlab(
            {
                "iid": 1,
                "state": "opened",
                "sha": _SHA,
                "source_branch": "feat/x",
                "target_branch": "develop",
            }
        ),
        pull_request_from_github(
            {
                "number": 1,
                "baseRefName": "develop",
                "headRefName": "feat/x",
                "state": "OPEN",
                "headRefOid": _SHA,
            },
            number=1,
        ),
        SimpleNamespace(
            number=1,
            base_ref="develop",
            head_ref="feat/x",
            state="open",
            head_sha=_SHA,
            is_cross_repository=False,
        ),
    ],
    ids=["direct-pr-missing-both", "gitlab-missing-ids", "github-missing-flag", "duck-no-known"],
)
def test_coder_refuses_missing_or_unverified_provenance(tmp_path: Path, pr_obj: object) -> None:
    """Coder refuses directly constructed and unverified PRs before touching git, CI or model."""
    forge = MagicMock()
    forge.pull_request.return_value = pr_obj
    coder = MagicMock()

    res = run_coder_fix_from_findings(
        1,
        forge=forge,
        repo_root=tmp_path,
        coder=coder,
        db_path=tmp_path / "f.db",
    )

    assert res.pushed is False
    assert res.reason_code is ReasonCode.FORK_PR_REFUSED
    assert res.no_op_reason == "same-repository provenance missing or unreadable; refusing"
    coder.respond_to_findings.assert_not_called()
    forge.diff.assert_not_called()


def test_coder_refuses_explicit_fork_pull_request(tmp_path: Path) -> None:
    """Coder refuses a verified fork PR with the cross-repository reason."""
    forge = MagicMock()
    forge.pull_request.return_value = PullRequest(
        number=1,
        base_ref="develop",
        head_ref="feat/x",
        state="open",
        head_sha=_SHA,
        is_cross_repository=True,
    )
    coder = MagicMock()

    res = run_coder_fix_from_findings(
        1,
        forge=forge,
        repo_root=tmp_path,
        coder=coder,
        db_path=tmp_path / "f.db",
    )

    assert res.pushed is False
    assert res.reason_code is ReasonCode.FORK_PR_REFUSED
    assert res.no_op_reason == "cross-repository pull request refused"
    coder.respond_to_findings.assert_not_called()
