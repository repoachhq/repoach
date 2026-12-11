"""Tests for :func:`resolve_verified_head` (SP-AUTOMERGE-FRESH-HEAD).

PR #50 orphaned-commit incident (2026-07-06): the PR API served a
``headRefOid`` 40+ minutes stale, and ``run_auto_merge`` squash-merged
at that stale head, orphaning a repair commit already sitting on the
real branch tip.  These tests cover the bounded, fail-closed
API-vs-``git ls-remote`` convergence check that closes that hole:
immediate agreement, convergence after a bounded re-poll, and the two
fail-closed paths (persistent mismatch, ``ls-remote`` transport
failure) that must never return a best-guess SHA.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine, text

from repoach.forge.github import MERGEABILITY_FIELDS, GhResult, GitHubForge
from repoach.forge.protocol import MergeMethod
from repoach.review.auto_merge import (
    DEFAULT_REQUIRED_CHECK_NAMES,
    OUTCOME_MERGED,
    OUTCOME_SKIP_FORK_MANUAL_MERGE,
    OUTCOME_SKIP_GATE,
    OUTCOME_SKIP_STALE_HEAD,
    _ls_remote_tip,
    evaluate_merge_gate,
    merge_exit_code,
    resolve_verified_head,
    run_auto_merge,
)
from repoach.review.merge_gate import ForkContext, MergeDecision, MergeFacts
from tests.forge_fakes import gh_fail, gh_ok, pr_view_stdout, scripted_github

_FRESH_SHA = "abc123def456abc123def456abc123def456abc1"
_STALE_SHA = "1111111111111111111111111111111111111111"
_OTHER_SHA = "2222222222222222222222222222222222222222"


def _ls_remote_result(sha: str, head_ref: str = "feat/x") -> GhResult:
    return GhResult(
        returncode=0,
        stdout=f"{sha}\trefs/heads/{head_ref}\n",
        stderr="",
        argv=["git", "ls-remote", "origin", f"refs/heads/{head_ref}"],
    )


def _head_run(*shas: str):
    """A ``gh`` side effect answering ``pr view --json headRefOid`` with ``shas`` in turn.

    The last SHA repeats once the sequence is exhausted.
    """
    remaining = list(shas)

    def _side(args: list[str]) -> GhResult:
        sha = remaining.pop(0) if len(remaining) > 1 else remaining[0]
        return gh_ok(json.dumps({"headRefOid": sha}), argv=args)

    return _side


def _head_calls(gh: GitHubForge) -> int:
    return sum(1 for call in gh._run.call_args_list if call.args[0][-1] == "headRefOid")


def test_verified_head_match_first_try(tmp_path: Path) -> None:
    gh = scripted_github(run=_head_run(_FRESH_SHA), git=lambda _a: _ls_remote_result(_FRESH_SHA))
    sleep = MagicMock()

    sha, reason = resolve_verified_head(
        gh,
        1,
        "feat/x",
        fork_context=ForkContext.SAME_REPO,
        repo_root=tmp_path,
        sleep=sleep,
    )

    assert sha == _FRESH_SHA
    assert reason == ""
    sleep.assert_not_called()
    gh._run_git.assert_called_once_with(["ls-remote", "origin", "refs/heads/feat/x"])


def test_verified_head_converges_after_repoll(tmp_path: Path) -> None:
    gh = scripted_github(
        run=_head_run(_STALE_SHA, _FRESH_SHA), git=lambda _a: _ls_remote_result(_FRESH_SHA)
    )
    sleep = MagicMock()

    sha, reason = resolve_verified_head(
        gh,
        1,
        "feat/x",
        fork_context=ForkContext.SAME_REPO,
        repo_root=tmp_path,
        delay_s=5.0,
        sleep=sleep,
    )

    assert sha == _FRESH_SHA
    assert reason == ""
    sleep.assert_called_once_with(5.0)


def test_verified_head_persistent_mismatch_fails_closed(tmp_path: Path) -> None:
    gh = scripted_github(run=_head_run(_STALE_SHA), git=lambda _a: _ls_remote_result(_OTHER_SHA))
    sleep = MagicMock()

    sha, reason = resolve_verified_head(
        gh,
        1,
        "feat/x",
        fork_context=ForkContext.SAME_REPO,
        repo_root=tmp_path,
        attempts=4,
        delay_s=1.0,
        sleep=sleep,
    )

    assert sha is None
    assert _STALE_SHA[:12] in reason
    assert _OTHER_SHA[:12] in reason
    assert f"api={_STALE_SHA[:12]}" in reason
    assert f"ls_remote={_OTHER_SHA[:12]}" in reason
    assert sleep.call_count == 3


def test_verified_head_ls_remote_error_fails_closed(tmp_path: Path) -> None:
    gh = scripted_github(
        run=_head_run(_FRESH_SHA),
        git=lambda _a: gh_fail("fatal: unable to access origin: network unreachable"),
    )
    sleep = MagicMock()

    sha, reason = resolve_verified_head(
        gh,
        1,
        "feat/x",
        fork_context=ForkContext.SAME_REPO,
        repo_root=tmp_path,
        sleep=sleep,
    )

    assert sha is None
    assert "network unreachable" in reason
    sleep.assert_not_called()


# ---------------------------------------------------------------------------
# run_auto_merge wiring (step 2/4 — SP-AUTOMERGE-FRESH-HEAD)
# ---------------------------------------------------------------------------


def _make_gh(
    *,
    base: str = "develop",
    state: str = "OPEN",
    head: str = "feat/x",
    checks_ok: bool = True,
    api_shas: tuple[str, ...] = (_FRESH_SHA,),
    ls_remote: list[GhResult] | None = None,
    cross_repository: bool = False,
    git: Callable[[list[str]], GhResult] | None = None,
) -> GitHubForge:
    """Build a scripted GitHub forge covering the PR view, CI check-runs and merge calls.

    ``api_shas`` (what ``gh pr view --json headRefOid`` serves, in turn)
    and ``ls_remote`` (what ``git ls-remote`` answers, in turn; the last
    one repeats) are exactly the surface :func:`resolve_verified_head`
    and the pre-squash re-read exercise. ``cross_repository`` is the
    ``isCrossRepository`` the PR view reports; the merge preflight view
    reports a clean, open PR at the last API head. ``git``, when given,
    answers every ``git`` argv instead of ``ls_remote``.
    """
    head_side = _head_run(*api_shas)
    remotes = list(ls_remote or [_ls_remote_result(api_shas[-1], head_ref=head)])

    def _run_side(args: list[str]) -> GhResult:
        if args[:1] == ["api"] and "/check-runs" in args[1]:
            entries = [
                {
                    "name": name,
                    "status": "COMPLETED",
                    "conclusion": "SUCCESS" if checks_ok else "FAILURE",
                }
                for name in DEFAULT_REQUIRED_CHECK_NAMES
            ]
            nd = "\n".join(json.dumps(e) for e in entries)
            return GhResult(returncode=0, stdout=nd, stderr="", argv=args)
        if args[:1] == ["api"] and args[1].endswith("/protection"):
            return gh_fail("gh: Branch not protected (HTTP 404)")
        if args[:2] == ["pr", "view"] and args[-1] == "headRefOid":
            return head_side(args)
        if args[:2] == ["pr", "view"] and args[-1] == MERGEABILITY_FIELDS:
            view = {
                "state": state,
                "isDraft": False,
                "mergeable": "MERGEABLE",
                "mergeStateStatus": "CLEAN",
                "headRefOid": api_shas[-1],
                "statusCheckRollup": [],
                "commits": [],
            }
            return gh_ok(json.dumps(view), argv=args)
        if args[:2] == ["pr", "view"]:
            return gh_ok(
                pr_view_stdout(
                    base_ref=base,
                    head_ref=head,
                    state=state,
                    is_cross_repository=cross_repository,
                ),
                argv=args,
            )
        if args[:2] == ["pr", "merge"]:
            return GhResult(
                returncode=0,
                stdout="abc1234567890abc1234567890abc1234567890a",
                stderr="",
                argv=args,
            )
        return GhResult(returncode=0, stdout="", stderr="", argv=args)

    def _git_side(_args: list[str]) -> GhResult:
        return remotes.pop(0) if len(remotes) > 1 else remotes[0]

    return scripted_github(run=_run_side, git=git or _git_side)


def _last_row(db_path: Path) -> dict[str, object]:
    engine = create_engine(f"sqlite:///{db_path}", future=True)
    with engine.begin() as conn:
        row = (
            conn.execute(text("SELECT outcome, notes FROM pr_merges ORDER BY id DESC LIMIT 1"))
            .mappings()
            .first()
        )
    return dict(row) if row is not None else {}


def _stub_facts(head_sha: str) -> MergeFacts:
    return MergeFacts(
        head_sha=head_sha,
        ci_green=True,
        open_blocking_findings=0,
        spec_covered=True,
        spec_coverage_known=True,
        review_complete=True,
        review_integrity_known=True,
        review_integrity_any=True,
    )


def test_auto_merge_refuses_on_stale_head_and_does_not_merge(tmp_path: Path) -> None:
    db = tmp_path / "test.db"
    gh = _make_gh(
        base="develop",
        head="feat/x",
        api_shas=(_STALE_SHA,),
        ls_remote=[_ls_remote_result(_OTHER_SHA)],
    )

    with patch("repoach.review.auto_merge.merge_change") as mocked_squash:
        res = run_auto_merge(1, forge=gh, db_path=db, sleep=MagicMock())

    assert res.outcome == OUTCOME_SKIP_STALE_HEAD
    assert _STALE_SHA[:12] in res.notes
    assert _OTHER_SHA[:12] in res.notes
    mocked_squash.assert_not_called()

    row = _last_row(db)
    assert row["outcome"] == OUTCOME_SKIP_STALE_HEAD
    assert _STALE_SHA[:12] in row["notes"]
    assert _OTHER_SHA[:12] in row["notes"]

    merge_calls = [call for call in gh._run.call_args_list if call.args[0][:2] == ["pr", "merge"]]
    assert merge_calls == []


# ---------------------------------------------------------------------------
# scripts/safe_merge.sh guard (step 4/4 -- SP-AUTOMERGE-FRESH-HEAD)
# ---------------------------------------------------------------------------


def test_safe_merge_script_contains_fresh_head_guard() -> None:
    """``scripts/safe_merge.sh`` refuses a stale head right before the squash.

    Covers G6/AC7: the shell wrapper must compare the API ``headRefOid``
    against ``git ls-remote`` between the pure-gate step and the actual
    ``gh pr merge`` invocation, and it must NOT offer the emergency
    override prompt on this path -- stale data is not overridable, unlike
    the gate refusal a few lines earlier which does offer one.
    """
    script_path = Path("scripts/safe_merge.sh")
    content = script_path.read_text(encoding="utf-8")

    assert "headRefOid" in content
    assert "ls-remote" in content

    gate_index = content.index('repoach review gate "$pr_number"')
    guard_index = content.index("remote_head=$(git ls-remote origin")
    merge_index = content.index('gh pr merge "$pr_number" --squash')

    assert gate_index < guard_index < merge_index

    override_marker = "Type 'merge' to proceed"
    assert override_marker in content
    assert override_marker not in content[guard_index:merge_index]


# ---------------------------------------------------------------------------
# evaluate_merge_gate wiring (step 3/4 -- SP-AUTOMERGE-FRESH-HEAD)
# ---------------------------------------------------------------------------


def test_evaluate_merge_gate_stale_head_refuses(tmp_path: Path) -> None:
    """A persistent API-vs-ls-remote mismatch refuses through the gate CLI path.

    OPERATOR RULE -- no stubs: this drives the real resolve_verified_head
    end to end (no monkeypatching of it) so evaluate_merge_gate's stale-head
    refusal is exercised exactly as repoach review gate would hit it, and
    repoach review gate exits 5 through the existing exit-code mapping.
    """
    db = tmp_path / "test.db"
    gh = _make_gh(
        base="develop",
        head="feat/x",
        api_shas=(_STALE_SHA,),
        ls_remote=[_ls_remote_result(_OTHER_SHA)],
    )

    evaluation = evaluate_merge_gate(1, forge=gh, db_path=db, repo_root=tmp_path, sleep=MagicMock())

    assert evaluation.decision.merge is False
    reason_blob = " ".join(evaluation.decision.reasons)
    assert "stale head" in reason_blob
    assert _STALE_SHA[:12] in reason_blob
    assert _OTHER_SHA[:12] in reason_blob


def test_gate_facts_computed_at_verified_head(tmp_path: Path) -> None:
    db = tmp_path / "test.db"
    gh = _make_gh(base="develop", head="feat/x", checks_ok=True)

    facts = _stub_facts(_FRESH_SHA)
    decision = MergeDecision(merge=False, reasons=["stub refusal so the test never reaches squash"])

    with patch(
        "repoach.review.auto_merge.decide_at_head",
        return_value=(_FRESH_SHA, facts, decision),
    ) as mocked_decide:
        res = run_auto_merge(1, forge=gh, db_path=db, sleep=MagicMock())

    assert res.outcome == OUTCOME_SKIP_GATE
    mocked_decide.assert_called_once()
    _, kwargs = mocked_decide.call_args
    assert kwargs["head_sha"] == _FRESH_SHA
    assert kwargs["head_sha"] != "feat/x"


def test_auto_merge_refuses_when_head_moves_mid_gate(tmp_path: Path) -> None:
    db = tmp_path / "test.db"
    gh = _make_gh(
        base="develop",
        head="feat/x",
        checks_ok=True,
        ls_remote=[
            _ls_remote_result(_FRESH_SHA, head_ref="feat/x"),
            _ls_remote_result(_OTHER_SHA, head_ref="feat/x"),
        ],
    )

    facts = _stub_facts(_FRESH_SHA)
    decision = MergeDecision(merge=True, reasons=[])

    with (
        patch(
            "repoach.review.auto_merge.decide_at_head",
            return_value=(_FRESH_SHA, facts, decision),
        ),
        patch("repoach.review.auto_merge.merge_change") as mocked_squash,
    ):
        res = run_auto_merge(1, forge=gh, db_path=db, sleep=MagicMock())

    assert res.outcome == OUTCOME_SKIP_STALE_HEAD
    assert _FRESH_SHA[:12] in res.notes
    assert _OTHER_SHA[:12] in res.notes
    mocked_squash.assert_not_called()

    merge_calls = [call for call in gh._run.call_args_list if call.args[0][:2] == ["pr", "merge"]]
    assert merge_calls == []


def _ls_remote_answers(ref: str, sha: str) -> Callable[[list[str]], GhResult]:
    """A ``git`` side effect where only ``ls-remote origin <ref>`` names ``sha``.

    Any other ref is absent from ``origin`` (empty output, exit 0), so a
    caller asking the wrong ref fails closed instead of converging.
    """

    def _side(args: list[str]) -> GhResult:
        stdout = f"{sha}\t{ref}\n" if args == ["ls-remote", "origin", ref] else ""
        return GhResult(returncode=0, stdout=stdout, stderr="", argv=["git", *args])

    return _side


def _ls_remote_refs(gh: GitHubForge) -> list[str]:
    return [c.args[0][2] for c in gh._run_git.call_args_list if c.args[0][:1] == ["ls-remote"]]


def _merge_argv(gh: GitHubForge) -> list[list[str]]:
    return [c.args[0] for c in gh._run.call_args_list if c.args[0][:2] == ["pr", "merge"]]


def test_ls_remote_tip_requires_the_pull_number() -> None:
    """A fork head read cannot default to ``refs/pull/0/head``: the number is mandatory."""
    gh = scripted_github(run=_head_run(_FRESH_SHA), git=_ls_remote_answers("x", _FRESH_SHA))

    with pytest.raises(TypeError, match="pr_number"):
        _ls_remote_tip(gh, "feat/x", **{"fork_context": ForkContext.FORK})
    assert _ls_remote_refs(gh) == []


def test_verified_head_fork_uses_pull_head_ref(tmp_path: Path) -> None:
    """A fork's tip is read from ``refs/pull/<N>/head``, with the same fail-closed contract.

    The fork's branch name also exists on ``origin`` at the API head in the
    absent case: only the pull head ref may answer for a fork.
    """
    pull_ref = "refs/pull/7/head"
    agree = scripted_github(run=_head_run(_FRESH_SHA), git=_ls_remote_answers(pull_ref, _FRESH_SHA))

    assert resolve_verified_head(
        agree,
        7,
        "feat/x",
        fork_context=ForkContext.FORK,
        repo_root=tmp_path,
        sleep=MagicMock(),
    ) == (_FRESH_SHA, "")
    assert _ls_remote_refs(agree) == [pull_ref]

    moved = scripted_github(run=_head_run(_STALE_SHA), git=_ls_remote_answers(pull_ref, _OTHER_SHA))
    sha, reason = resolve_verified_head(
        moved,
        7,
        "feat/x",
        fork_context=ForkContext.FORK,
        repo_root=tmp_path,
        attempts=2,
        sleep=MagicMock(),
    )
    assert sha is None
    assert f"api={_STALE_SHA[:12]}" in reason
    assert f"ls_remote={_OTHER_SHA[:12]}" in reason
    assert _ls_remote_refs(moved) == [pull_ref, pull_ref]

    absent = scripted_github(
        run=_head_run(_FRESH_SHA), git=_ls_remote_answers("refs/heads/feat/x", _FRESH_SHA)
    )
    sha, reason = resolve_verified_head(
        absent,
        7,
        "feat/x",
        fork_context=ForkContext.FORK,
        repo_root=tmp_path,
        sleep=MagicMock(),
    )
    assert sha is None
    assert f"{pull_ref!r} not found on origin" in reason


def test_verified_head_fork_with_empty_head_ref_uses_pull_ref(tmp_path: Path) -> None:
    """A fork whose ``head_ref`` is empty is still resolved through ``refs/pull/<N>/head``.

    The fork check precedes the empty-branch check: an empty ``head_ref``
    must not short-circuit a fork into an unverifiable head.
    """
    pull_ref = "refs/pull/7/head"
    gh = scripted_github(run=_head_run(_FRESH_SHA), git=_ls_remote_answers(pull_ref, _FRESH_SHA))

    assert resolve_verified_head(
        gh,
        7,
        "",
        fork_context=ForkContext.FORK,
        repo_root=tmp_path,
        sleep=MagicMock(),
    ) == (_FRESH_SHA, "")
    assert _ls_remote_refs(gh) == [pull_ref]


def test_evaluate_merge_gate_fork_reads_pull_head_ref(tmp_path: Path) -> None:
    """The gate verifies a fork PR at its pull head ref, never at its branch name.

    ``origin`` answers only ``refs/pull/1/head``: were the gate to ask
    ``refs/heads/feat/x`` for this ``isCrossRepository`` PR, the head
    would be unverifiable and the decision would carry a stale-head reason.
    """
    pull_ref = "refs/pull/1/head"
    gh = _make_gh(cross_repository=True, git=_ls_remote_answers(pull_ref, _FRESH_SHA))

    evaluation = evaluate_merge_gate(
        1, forge=gh, db_path=tmp_path / "test.db", repo_root=tmp_path, sleep=MagicMock()
    )

    assert _ls_remote_refs(gh)[0] == pull_ref
    assert set(_ls_remote_refs(gh)) == {pull_ref}
    assert evaluation.head_sha == _FRESH_SHA
    assert not any("stale head" in reason for reason in evaluation.decision.reasons)


def test_verified_head_same_repo_keeps_branch_ref(tmp_path: Path) -> None:
    """A same-repository PR still reads ``refs/heads/<head_ref>`` and still deletes its branch."""
    branch_ref = "refs/heads/feat/x"
    gh = scripted_github(run=_head_run(_FRESH_SHA), git=_ls_remote_answers(branch_ref, _FRESH_SHA))

    assert resolve_verified_head(
        gh,
        7,
        "feat/x",
        fork_context=ForkContext.SAME_REPO,
        repo_root=tmp_path,
        sleep=MagicMock(),
    ) == (_FRESH_SHA, "")
    assert _ls_remote_refs(gh) == [branch_ref]

    same_repo = _make_gh(git=_ls_remote_answers(branch_ref, _FRESH_SHA))
    with patch(
        "repoach.review.auto_merge.decide_at_head",
        return_value=(_FRESH_SHA, _stub_facts(_FRESH_SHA), MergeDecision(merge=True, reasons=[])),
    ):
        res = run_auto_merge(
            1,
            forge=same_repo,
            db_path=tmp_path / "test.db",
            sleep=MagicMock(),
            merge_method=MergeMethod.SQUASH,
            delete_branch=True,
        )

    assert res.outcome == OUTCOME_MERGED, res.notes
    assert _ls_remote_refs(same_repo) == [branch_ref, branch_ref]
    assert "--delete-branch" in _merge_argv(same_repo)[0]


def _forge_writes(gh: GitHubForge) -> list[list[str]]:
    """Every ``gh`` argv that merges or deletes, and every ``git`` argv that is not a read."""
    gh_writes = [
        c.args[0]
        for c in gh._run.call_args_list
        if c.args[0][:2] == ["pr", "merge"]
        or "--delete-branch" in c.args[0]
        or "DELETE" in c.args[0]
    ]
    git_writes = [c.args[0] for c in gh._run_git.call_args_list if c.args[0][:1] != ["ls-remote"]]
    return gh_writes + git_writes


def test_run_auto_merge_green_fork_is_left_to_a_manual_merge(tmp_path: Path) -> None:
    """A fork green on every gate is not merged and its branch is not deleted.

    The head is verified at the pull head ref and the gate is decided at
    that head, exactly as for a same-repository pull request; only the
    merge is withheld. ``delete_branch=True`` and a squash method are what
    the project configured: neither reaches the forge. The single
    ``ls-remote`` is the fresh-head check, the pre-squash re-read never
    runs since nothing is squashed.
    """
    pull_ref = "refs/pull/1/head"
    db = tmp_path / "test.db"
    gh = _make_gh(cross_repository=True, git=_ls_remote_answers(pull_ref, _FRESH_SHA))

    with patch(
        "repoach.review.auto_merge.decide_at_head",
        return_value=(_FRESH_SHA, _stub_facts(_FRESH_SHA), MergeDecision(merge=True, reasons=[])),
    ) as mocked_decide:
        res = run_auto_merge(
            1,
            forge=gh,
            db_path=db,
            repo_root=tmp_path,
            sleep=MagicMock(),
            merge_method=MergeMethod.SQUASH,
            delete_branch=True,
        )

    assert res.outcome == OUTCOME_SKIP_FORK_MANUAL_MERGE, res.notes
    assert res.merged_sha is None
    assert merge_exit_code(res.outcome) == 5
    assert _forge_writes(gh) == []
    assert _ls_remote_refs(gh) == [pull_ref]
    mocked_decide.assert_called_once()
    assert mocked_decide.call_args.kwargs["head_sha"] == _FRESH_SHA
    row = _last_row(db)
    assert row["outcome"] == OUTCOME_SKIP_FORK_MANUAL_MERGE
    assert "fork pull request" in str(row["notes"])
    assert _FRESH_SHA[:7] in str(row["notes"])


def test_run_auto_merge_fork_with_a_refused_gate_keeps_the_gate_outcome(tmp_path: Path) -> None:
    """A fork the gate refuses reports the gate's reasons, not the fork rule."""
    pull_ref = "refs/pull/1/head"
    gh = _make_gh(cross_repository=True, git=_ls_remote_answers(pull_ref, _FRESH_SHA))
    refused = MergeDecision(merge=False, reasons=["1 unresolved review thread(s)"])

    with patch(
        "repoach.review.auto_merge.decide_at_head",
        return_value=(_FRESH_SHA, _stub_facts(_FRESH_SHA), refused),
    ):
        res = run_auto_merge(
            1, forge=gh, db_path=tmp_path / "test.db", repo_root=tmp_path, sleep=MagicMock()
        )

    assert res.outcome == OUTCOME_SKIP_GATE
    assert "1 unresolved review thread(s)" in res.notes
    assert _forge_writes(gh) == []


def test_run_auto_merge_fork_with_a_stale_pull_head_is_refused_as_stale(tmp_path: Path) -> None:
    """A fork whose pull head ref disagrees with the API head stops at the fresh-head check."""
    pull_ref = "refs/pull/1/head"
    gh = _make_gh(
        cross_repository=True,
        api_shas=(_STALE_SHA,),
        git=_ls_remote_answers(pull_ref, _OTHER_SHA),
    )

    res = run_auto_merge(
        1, forge=gh, db_path=tmp_path / "test.db", repo_root=tmp_path, sleep=MagicMock()
    )

    assert res.outcome == OUTCOME_SKIP_STALE_HEAD
    assert set(_ls_remote_refs(gh)) == {pull_ref}
    assert _forge_writes(gh) == []


def test_run_auto_merge_unknown_fork_context_is_refused_even_if_decision_stubbed(
    tmp_path: Path,
) -> None:
    """An unknown fork context can never reach merge even if decide_at_head is stubbed."""
    gh = _make_gh(cross_repository=False)
    with (
        patch("repoach.review.auto_merge._fork_context_of", return_value=ForkContext.UNKNOWN),
        patch(
            "repoach.review.auto_merge.decide_at_head",
            return_value=(
                _FRESH_SHA,
                _stub_facts(_FRESH_SHA),
                MergeDecision(merge=True, reasons=[]),
            ),
        ),
    ):
        res = run_auto_merge(1, forge=gh, db_path=tmp_path / "test.db", sleep=MagicMock())

    assert res.outcome == OUTCOME_SKIP_GATE
    assert "fork context unknown" in res.notes
    assert _forge_writes(gh) == []
