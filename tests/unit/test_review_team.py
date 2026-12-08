"""Tests for the review-bot team orchestrator + persistence + gh client.

The reviewers themselves call NIM and need a network — they're not in
scope here.  We exercise:

* :func:`record_review` round-trip on a tmp SQLite db.
* :class:`GitHubForge` graceful failure path when ``gh`` is missing.
* End-to-end :meth:`ReviewTeamOrchestrator.review_pr` with the
  reviewers + the forge's ``gh`` transport stubbed.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text

from repoach.forge import Diff, PullRequest
from repoach.forge.github import GhResult, GitHubForge
from repoach.review.finding_verifiers import VerificationReport
from repoach.review.orchestrator import ReviewTeamOrchestrator, TeamOutcome
from repoach.review.persistence import init_schema, record_review
from repoach.review.reviewer import (
    BotRole,
    ReviewComment,
    ReviewerOutcome,
    ReviewVerdict,
)
from tests.forge_fakes import NO_OPEN_THREADS

pytestmark = pytest.mark.usefixtures("base_resolves")
"""These tests run on a fake clone; ``base_resolves`` (``tests/conftest.py``) lets the base resolve."""

_BOT = "github-actions[bot]"


def _outcome(
    role: BotRole,
    verdict: ReviewVerdict,
    *,
    comments: list[ReviewComment] | None = None,
) -> ReviewerOutcome:
    """Build a ReviewerOutcome for tests with sensible defaults."""
    return ReviewerOutcome(
        role=role,
        verdict=verdict,
        summary="ok",
        comments=comments or [],
        model_used="qwen/qwen3-next-80b-a3b-instruct",
        elapsed_s=0.42,
        tokens_used=128,
        raw_response="{}",
    )


# ---------- L4 persistence ----------


def test_record_review_round_trip(tmp_path: Path):
    db = tmp_path / "review.db"
    init_schema(db)

    outcome = _outcome(
        BotRole.SENTINEL,
        ReviewVerdict.REQUEST_CHANGES,
        comments=[
            ReviewComment(
                file="src/foo.py",
                line=12,
                severity="blocker",
                body="Hardcoded secret",
            ),
            ReviewComment(
                file="src/foo.py",
                line=20,
                severity="major",
                body="Missing input validation",
            ),
            ReviewComment(
                file="src/foo.py",
                line=30,
                severity="minor",
                body="Naming",
            ),
        ],
    )
    record_review(db, pr_number=42, outcome=outcome)

    engine = create_engine(f"sqlite:///{db}")
    with engine.connect() as conn:
        rows = list(conn.execute(text("SELECT * FROM pr_reviews")).mappings())
    assert len(rows) == 1
    row = rows[0]
    assert row["pr_number"] == 42
    assert row["role"] == "sentinel"
    assert row["verdict"] == "REQUEST_CHANGES"
    assert row["n_comments"] == 3
    assert row["n_blockers"] == 1
    assert row["n_majors"] == 1
    parsed = json.loads(row["comments_json"])
    assert {c["severity"] for c in parsed} == {"blocker", "major", "minor"}
    assert row["decision_pivot"] is not None
    assert "blocker" in row["decision_pivot"]
    assert "src/foo.py:12" in row["decision_pivot"]
    assert "Hardcoded secret" in row["decision_pivot"]


def test_init_schema_idempotent(tmp_path: Path):
    db = tmp_path / "review.db"
    init_schema(db)
    init_schema(db)
    init_schema(db)


# ---------- GitHubForge graceful degradation ----------


def test_gh_cli_unavailable_returns_127(monkeypatch, tmp_path: Path):
    monkeypatch.setattr("shutil.which", lambda _name: None)
    cli = GitHubForge(cwd=tmp_path)
    assert not cli.available()
    res = cli._pr_diff(99)
    assert isinstance(res, GhResult)
    assert res.returncode == 127
    assert "gh CLI not installed" in res.stderr
    assert not res.ok


class _ScriptedGitHubForge(GitHubForge):
    """GitHubForge whose gh / git subprocesses are replaced by canned results.

    ``gh_script`` and ``git_script`` map the first matching argv
    prefix (space-joined) to a ``(returncode, stdout, stderr)``
    triple; unmatched calls fail the test loudly so a scenario never
    silently exercises an unexpected command.  Every call is recorded
    in ``calls`` for ordering assertions.
    """

    def __init__(
        self,
        *,
        gh_script: dict[str, tuple[int, str, str]],
        git_script: dict[str, tuple[int, str, str]],
    ) -> None:
        super().__init__(cwd=Path("/tmp"), gh_path="/bin/true")
        self._gh_script = gh_script
        self._git_script = git_script
        self.calls: list[list[str]] = []

    def _replay(
        self,
        script: dict[str, tuple[int, str, str]],
        prog: str,
        args: list[str],
    ) -> GhResult:
        self.calls.append([prog, *args])
        joined = " ".join(args)
        for prefix, (rc, out, err) in script.items():
            if joined.startswith(prefix):
                return GhResult(returncode=rc, stdout=out, stderr=err, argv=[prog, *args])
        raise AssertionError(f"unexpected {prog} call: {joined}")

    def _run(self, args: list[str], *, input_data: str | None = None) -> GhResult:
        return self._replay(self._gh_script, "gh", args)

    def _run_git(self, args: list[str]) -> GhResult:
        return self._replay(self._git_script, "git", args)


_PR_VIEW_JSON = json.dumps({"baseRefName": "develop", "headRefOid": "a" * 40})
_DIFF_406 = (1, "", "HTTP 406: Sorry, the diff exceeded the maximum number of files (300).")


def test_pr_diff_api_success_skips_fallback():
    cli = _ScriptedGitHubForge(
        gh_script={"pr diff 309": (0, "diff --git a/x b/x", "")},
        git_script={},
    )
    res = cli._pr_diff(309)
    assert res.ok
    assert res.stdout == "diff --git a/x b/x"
    assert all(call[0] == "gh" for call in cli.calls)


def test_pr_diff_falls_back_to_local_git_on_406():
    cli = _ScriptedGitHubForge(
        gh_script={
            "pr diff 309": _DIFF_406,
            "pr view 309": (0, _PR_VIEW_JSON, ""),
        },
        git_script={
            "fetch --quiet origin +refs/heads/develop": (0, "", ""),
            "cat-file -e": (0, "", ""),
            "diff origin/develop...": (0, "diff --git a/huge b/huge", ""),
        },
    )
    res = cli._pr_diff(309)
    assert res.ok
    assert res.stdout == "diff --git a/huge b/huge"


def test_pr_diff_fallback_fetches_pull_head_when_commit_missing():
    probes = iter([(1, "", "missing"), (0, "", "")])
    cli = _ScriptedGitHubForge(
        gh_script={
            "pr diff 309": _DIFF_406,
            "pr view 309": (0, _PR_VIEW_JSON, ""),
        },
        git_script={
            "fetch --quiet origin +refs/heads/develop": (0, "", ""),
            "fetch --quiet origin refs/pull/309/head": (0, "", ""),
            "diff origin/develop...": (0, "fallback diff", ""),
        },
    )
    original = cli._replay

    def replay_with_probe_sequence(script, prog, args):
        if prog == "git" and args[:2] == ["cat-file", "-e"]:
            cli.calls.append([prog, *args])
            rc, out, err = next(probes)
            return GhResult(returncode=rc, stdout=out, stderr=err, argv=[prog, *args])
        return original(script, prog, args)

    cli._replay = replay_with_probe_sequence
    res = cli._pr_diff(309)
    assert res.ok
    assert res.stdout == "fallback diff"
    assert ["git", "fetch", "--quiet", "origin", "refs/pull/309/head"] in cli.calls


def test_pr_diff_fallback_returns_api_error_when_view_fails():
    cli = _ScriptedGitHubForge(
        gh_script={
            "pr diff 309": _DIFF_406,
            "pr view 309": (1, "", "boom"),
        },
        git_script={},
    )
    res = cli._pr_diff(309)
    assert not res.ok
    assert "maximum number of files" in res.stderr


def test_pr_diff_fallback_returns_api_error_when_git_diff_fails():
    cli = _ScriptedGitHubForge(
        gh_script={
            "pr diff 309": _DIFF_406,
            "pr view 309": (0, _PR_VIEW_JSON, ""),
        },
        git_script={
            "fetch --quiet origin +refs/heads/develop": (0, "", ""),
            "cat-file -e": (0, "", ""),
            "diff origin/develop...": (128, "", "fatal: bad revision"),
        },
    )
    res = cli._pr_diff(309)
    assert not res.ok
    assert "maximum number of files" in res.stderr


# ---------- SP-REVIEW-POST-BATCH: GitHubForge._pr_review_submit_batch ----------


def test_pr_review_submit_batch_posts_single_call_with_comments_array(monkeypatch, tmp_path):
    """AC1: one gh subprocess carries the verdict + every comment via stdin JSON."""
    gh_path = tmp_path / "gh"
    gh_path.write_text("#!/bin/sh\n")
    gh_path.chmod(0o755)

    calls: list[dict[str, object]] = []

    def _fake_run(argv, **kwargs):
        assert argv[0] == str(gh_path), f"unexpected subprocess under the gh fake: {argv}"
        calls.append({"argv": argv, "input": kwargs.get("input")})
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"id": 777}), stderr="")

    cli = GitHubForge(cwd=tmp_path, gh_path=str(gh_path), bot_login="repoach-bot")
    monkeypatch.setattr("repoach.forge.runner.subprocess.run", _fake_run)

    res = cli._pr_review_submit_batch(
        42,
        commit_sha="deadbeef",
        verdict="APPROVE",
        body="Looks good",
        comments=[{"file": "a.py", "line": 3, "body": "nit"}],
    )

    assert res.ok
    assert len(calls) == 1
    argv = calls[0]["argv"]
    assert argv == [
        str(gh_path),
        "api",
        "--method",
        "POST",
        "repos/:owner/:repo/pulls/42/reviews",
        "--input",
        "-",
    ]
    assert not any(arg in ("-f", "-F") for arg in argv)
    payload = json.loads(calls[0]["input"])
    assert payload["event"] == "APPROVE"
    assert payload["commit_id"] == "deadbeef"
    assert payload["comments"] == [{"path": "a.py", "line": 3, "side": "RIGHT", "body": "nit"}]


# ---------- End-to-end orchestrator with stubs ----------


class _StubReviewer:
    """Reviewer drop-in that returns a canned ReviewerOutcome."""

    def __init__(self, outcome: ReviewerOutcome) -> None:
        self._outcome = outcome
        # Mirror Reviewer.role so the orchestrator can fetch
        # role-scoped resolved disagreements (SP-CODER-EVIDENCE-
        # CHALLENGE 3B).  ``role`` lives on the dataclass itself,
        # not the original Reviewer instance, which is fine for the
        # orchestrator's per-reviewer fetch loop.
        self.role = outcome.role

    def review_diff(
        self,
        diff: str,
        *,
        pr_number: int | None = None,
        spec_plan: str | None = None,
        resolved_disagreements: tuple[object, ...] | None = None,
        prior_review: object | None = None,
        extra_prompt_section: str = "",
        arch_edges: str = "",
    ) -> ReviewerOutcome:
        return self._outcome


class _StubGitHubForge(GitHubForge):
    """A real :class:`GitHubForge` whose ``gh`` transport methods are stubbed.

    The protocol layer (``diff``, ``post_review``, ``post_comment``,
    ``upsert_marked_comment``...) runs unchanged on top of the stubbed
    transport, so the orchestrator's posting sequence is exercised
    through the same code it uses in production.

    ``base_ref_name`` is the base ``gh pr view`` reports, ``develop`` by
    default; a module using this stub resolves it with ``base_resolves``,
    so that an assertion of "no archive write" is not met by an unknown
    base. A test of the unknown base sets it empty: ``gh pr view`` then
    reports none, and the round budget leaves the archive unwritten
    (SP-REVIEW-ROUND-BUDGET 0.5 D2b).
    """

    base_ref_name = "develop"

    def __init__(
        self,
        *,
        diff_ok: bool = True,
        review_submit_fail: bool = False,
    ) -> None:
        super().__init__(cwd=Path("/tmp"), gh_path="/nonexistent/gh", bot_login=_BOT)
        self._diff_ok = diff_ok
        self.review_submit_fail = review_submit_fail
        self.posted_comments: list[dict] = []
        self.posted_reviews: list[dict] = []
        self.batch_calls: list[dict] = []
        self.archive_calls: list[dict] = []
        self._next_review_id = 1000

    def _run(self, args: list[str], *, input_data: str | None = None) -> GhResult:
        if args[:2] == ["pr", "view"]:
            view = {"headRefName": "feat/stub-head", "state": "OPEN"}
            if self.base_ref_name:
                view["baseRefName"] = self.base_ref_name
            return GhResult(0, json.dumps(view), "", argv=args)
        if args[:3] == ["api", "--paginate", "--slurp"]:
            return GhResult(0, "[[]]", "", argv=args)
        if args[:2] == ["api", "graphql"]:
            return GhResult(0, NO_OPEN_THREADS, "", argv=args)
        raise AssertionError(f"unexpected gh call: {args}")

    def _post_or_patch(self, pr_number: int, body: str, existing: int | None) -> GhResult:
        self.archive_calls.append({"pr": pr_number, "body": body})
        return GhResult(0, json.dumps({"id": 1}), "", argv=["gh", "api"])

    def _pr_diff(self, pr_number: int) -> GhResult:
        if not self._diff_ok:
            return GhResult(1, "", "boom", argv=["gh", "pr", "diff"])
        return GhResult(
            0,
            (
                "diff --git a/a.py b/a.py\n"
                "--- a/a.py\n"
                "+++ b/a.py\n"
                "@@ -1 +1 @@\n"
                "+x = 1\n"
                "diff --git a/src/x.py b/src/x.py\n"
                "--- a/src/x.py\n"
                "+++ b/src/x.py\n"
                "@@ -1 +1 @@\n"
                "+y = 2\n"
            ),
            "",
            argv=["gh", "pr", "diff"],
        )

    def _pr_head_sha(self, pr_number: int) -> str:
        return "deadbeef"

    def _pr_review_comment(self, pr_number: int, **kw) -> GhResult:
        self.posted_comments.append({"pr": pr_number, **kw})
        return GhResult(0, "", "", argv=["gh", "api"])

    def _pr_review_submit(self, pr_number: int, **kw) -> GhResult:
        self.posted_reviews.append({"pr": pr_number, **kw})
        if self.review_submit_fail:
            return GhResult(
                1,
                "",
                "GraphQL: GITHUB_TOKEN cannot submit APPROVE",
                argv=["gh", "pr", "review"],
            )
        return GhResult(0, "", "", argv=["gh", "pr", "review"])

    def _pr_review_submit_batch(self, pr_number: int, **kw) -> GhResult:
        self.batch_calls.append({"pr": pr_number, **kw})
        if self.review_submit_fail:
            return GhResult(
                1,
                "",
                "GraphQL: GITHUB_TOKEN cannot submit APPROVE",
                argv=["gh", "api"],
            )
        review_id = self._next_review_id
        self._next_review_id += 1
        return GhResult(0, json.dumps({"id": review_id}), "", argv=["gh", "api"])

    def _list_review_id_comments(self, pr_number: int, review_id: int) -> list[dict[str, object]]:
        return []


def test_review_pr_runs_team_and_publishes(tmp_path, monkeypatch):
    """All four reviewers run, verdict resolves, posts go through the forge.

    Happy path: four APPROVE outcomes carrying only a minor comment →
    no blocking finding in the ledger and a complete review, so
    ``merge_gate.verdict_from_facts`` (SP-VERDICT-RESOURCE-LEDGER)
    yields ``final_verdict == APPROVE``. The blocking-finding and
    incomplete-review cases are covered in ``test_merge_gate.py``.
    """
    fake_outcomes = [
        _outcome(
            BotRole.ARCHITECT,
            ReviewVerdict.APPROVE,
            comments=[ReviewComment(file="a.py", line=1, severity="minor", body="nit")],
        ),
        _outcome(BotRole.SENTINEL, ReviewVerdict.APPROVE),
        _outcome(BotRole.TESTER, ReviewVerdict.APPROVE),
        _outcome(BotRole.SCRIBE, ReviewVerdict.APPROVE),
    ]

    # Patch the four reviewer classes used inside the orchestrator so
    # they return our canned outcomes without touching NIM.
    monkeypatch.setattr(
        "repoach.review.orchestrator.Architect",
        lambda **_kw: _StubReviewer(fake_outcomes[0]),
    )
    monkeypatch.setattr(
        "repoach.review.orchestrator.Sentinel",
        lambda **_kw: _StubReviewer(fake_outcomes[1]),
    )
    monkeypatch.setattr(
        "repoach.review.orchestrator.Tester",
        lambda **_kw: _StubReviewer(fake_outcomes[2]),
    )
    monkeypatch.setattr(
        "repoach.review.orchestrator.Scribe",
        lambda **_kw: _StubReviewer(fake_outcomes[3]),
    )

    gh = _StubGitHubForge()
    orch = ReviewTeamOrchestrator(
        forge=gh,
        db_path=tmp_path / "review.db",
        post_to_github=True,
        max_workers=2,
    )
    team = orch.review_pr(pr_number=99)

    assert isinstance(team, TeamOutcome)
    assert team.pr_number == 99
    assert team.final_verdict == ReviewVerdict.APPROVE
    assert team.n_blockers == 0
    assert team.n_majors == 0
    assert len(team.reviews) == 4
    # 1 inline comment from Architect, 0 from the others.
    assert team.posted_comments == 1
    # Each of the 4 reviewers submits one batched review (verdict + comments).
    assert team.posted_reviews == 4
    assert len(gh.batch_calls) == 4
    assert gh.posted_reviews == []

    # L4 should hold one row per reviewer.
    engine = create_engine(f"sqlite:///{tmp_path / 'review.db'}")
    with engine.connect() as conn:
        rows = list(conn.execute(text("SELECT role FROM pr_reviews")).mappings())
    assert {r["role"] for r in rows} == {
        "architect",
        "sentinel",
        "tester",
        "scribe",
    }

    # SP-FINDER-OUTPUT dual-run: the Architect's one nit comment must
    # land in the findings ledger as a proposed advisory finding.
    from repoach.review.findings import fetch_findings

    findings = fetch_findings(tmp_path / "review.db", 99)
    assert len(findings) == 1
    assert findings[0].finder == "architect"
    assert findings[0].status.value == "proposed"


def test_findings_failure_survives_but_fails_closed(monkeypatch, tmp_path: Path) -> None:
    """A findings-bridge crash never crashes the review — but fails closed.

    SP-FINDINGS-WRITE-FAIL-CLOSED: the integrity row is skipped when the
    findings write fails, so the ledger has no complete review at head
    and the verdict is REQUEST_CHANGES — a head whose findings were lost
    must never read as reviewed-and-clean (audit finding H3).
    """
    fake_outcomes = [
        _outcome(BotRole.ARCHITECT, ReviewVerdict.APPROVE),
        _outcome(BotRole.SENTINEL, ReviewVerdict.APPROVE),
        _outcome(BotRole.TESTER, ReviewVerdict.APPROVE),
        _outcome(BotRole.SCRIBE, ReviewVerdict.APPROVE),
    ]
    monkeypatch.setattr(
        "repoach.review.orchestrator.Architect",
        lambda **_kw: _StubReviewer(fake_outcomes[0]),
    )
    monkeypatch.setattr(
        "repoach.review.orchestrator.Sentinel",
        lambda **_kw: _StubReviewer(fake_outcomes[1]),
    )
    monkeypatch.setattr(
        "repoach.review.orchestrator.Tester",
        lambda **_kw: _StubReviewer(fake_outcomes[2]),
    )
    monkeypatch.setattr(
        "repoach.review.orchestrator.Scribe",
        lambda **_kw: _StubReviewer(fake_outcomes[3]),
    )

    def _boom(*_args, **_kwargs):
        raise RuntimeError("ledger unavailable")

    monkeypatch.setattr("repoach.review.orchestrator.record_findings_for_outcomes", _boom)

    orch = ReviewTeamOrchestrator(
        forge=_StubGitHubForge(),
        db_path=tmp_path / "review.db",
        post_to_github=True,
        max_workers=2,
    )
    team = orch.review_pr(pr_number=99)
    assert isinstance(team, TeamOutcome)
    assert team.final_verdict == ReviewVerdict.REQUEST_CHANGES


def test_verify_failure_never_breaks_review(monkeypatch, tmp_path: Path) -> None:
    """A verifier crash is logged and the verdict flow survives (dual-run)."""
    fake = [_outcome(r, ReviewVerdict.APPROVE) for r in BotRole]
    by_role = {o.role: o for o in fake}
    monkeypatch.setattr(
        "repoach.review.orchestrator.Architect",
        lambda **_kw: _StubReviewer(by_role[BotRole.ARCHITECT]),
    )
    monkeypatch.setattr(
        "repoach.review.orchestrator.Sentinel",
        lambda **_kw: _StubReviewer(by_role[BotRole.SENTINEL]),
    )
    monkeypatch.setattr(
        "repoach.review.orchestrator.Tester",
        lambda **_kw: _StubReviewer(by_role[BotRole.TESTER]),
    )
    monkeypatch.setattr(
        "repoach.review.orchestrator.Scribe",
        lambda **_kw: _StubReviewer(by_role[BotRole.SCRIBE]),
    )

    def _boom(*_args, **_kwargs):
        raise RuntimeError("verifier unavailable")

    monkeypatch.setattr("repoach.review.orchestrator.verify_findings_for_pr", _boom)

    orch = ReviewTeamOrchestrator(
        forge=_StubGitHubForge(), db_path=tmp_path / "review.db", post_to_github=True, max_workers=2
    )
    assert orch.review_pr(pr_number=99).final_verdict == ReviewVerdict.APPROVE


def test_judge_failure_never_breaks_review(monkeypatch, tmp_path: Path) -> None:
    """A refuter crash is logged and the verdict flow survives (dual-run)."""
    fake = [_outcome(r, ReviewVerdict.APPROVE) for r in BotRole]
    by_role = {o.role: o for o in fake}
    monkeypatch.setattr(
        "repoach.review.orchestrator.Architect",
        lambda **_kw: _StubReviewer(by_role[BotRole.ARCHITECT]),
    )
    monkeypatch.setattr(
        "repoach.review.orchestrator.Sentinel",
        lambda **_kw: _StubReviewer(by_role[BotRole.SENTINEL]),
    )
    monkeypatch.setattr(
        "repoach.review.orchestrator.Tester",
        lambda **_kw: _StubReviewer(by_role[BotRole.TESTER]),
    )
    monkeypatch.setattr(
        "repoach.review.orchestrator.Scribe",
        lambda **_kw: _StubReviewer(by_role[BotRole.SCRIBE]),
    )

    def _boom(*_args, **_kwargs):
        raise RuntimeError("refuter unavailable")

    monkeypatch.setattr("repoach.review.orchestrator.judge_findings_for_pr", _boom)

    orch = ReviewTeamOrchestrator(
        forge=_StubGitHubForge(), db_path=tmp_path / "review.db", post_to_github=True, max_workers=2
    )
    assert orch.review_pr(pr_number=99).final_verdict == ReviewVerdict.APPROVE


def test_orchestrator_verifies_findings(monkeypatch, tmp_path: Path) -> None:
    """A Tester missing-test finding for an absent symbol is verified on disk."""
    tester = _outcome(
        BotRole.TESTER,
        ReviewVerdict.APPROVE,
        comments=[
            ReviewComment(
                file="src/x.py", line=1, severity="major", body="missing test_never_written_symbol"
            )
        ],
    )
    others = {
        BotRole.ARCHITECT: _outcome(BotRole.ARCHITECT, ReviewVerdict.APPROVE),
        BotRole.SENTINEL: _outcome(BotRole.SENTINEL, ReviewVerdict.APPROVE),
        BotRole.SCRIBE: _outcome(BotRole.SCRIBE, ReviewVerdict.APPROVE),
    }
    monkeypatch.setattr(
        "repoach.review.orchestrator.Architect",
        lambda **_kw: _StubReviewer(others[BotRole.ARCHITECT]),
    )
    monkeypatch.setattr(
        "repoach.review.orchestrator.Sentinel",
        lambda **_kw: _StubReviewer(others[BotRole.SENTINEL]),
    )
    monkeypatch.setattr("repoach.review.orchestrator.Tester", lambda **_kw: _StubReviewer(tester))
    monkeypatch.setattr(
        "repoach.review.orchestrator.Scribe", lambda **_kw: _StubReviewer(others[BotRole.SCRIBE])
    )

    orch = ReviewTeamOrchestrator(
        forge=_StubGitHubForge(),
        db_path=tmp_path / "review.db",
        post_to_github=True,
        max_workers=2,
        repo_root=tmp_path,
    )
    orch.review_pr(pr_number=99)

    from repoach.review.findings import FindingStatus, fetch_findings

    verified = fetch_findings(tmp_path / "review.db", 99, status=FindingStatus.VERIFIED)
    assert len(verified) == 1
    assert verified[0].finder == "tester"


def test_review_pr_returns_safe_outcome_on_diff_fetch_failure(tmp_path, monkeypatch):
    """A failing ``gh pr diff`` short-circuits to an ERROR verdict."""
    gh = _StubGitHubForge(diff_ok=False)
    orch = ReviewTeamOrchestrator(
        forge=gh,
        db_path=tmp_path / "review.db",
        post_to_github=False,
    )
    team = orch.review_pr(pr_number=7)
    assert team.final_verdict == ReviewVerdict.ERROR
    assert team.posted_reviews == 0
    assert team.reviews == []


def test_review_pr_writes_archive_comment_when_posting(tmp_path, monkeypatch):
    """When publishing is enabled, a single archive comment is upserted.

    Uses an all-APPROVE outcome so the archive ``final_verdict`` is APPROVE
    (post SP-REVIEW-CONSENSUS-V2: any non-APPROVE verdict blocks consensus).
    """
    fake_outcomes = [
        _outcome(BotRole.ARCHITECT, ReviewVerdict.APPROVE),
        _outcome(BotRole.SENTINEL, ReviewVerdict.APPROVE),
        _outcome(BotRole.TESTER, ReviewVerdict.APPROVE),
        _outcome(BotRole.SCRIBE, ReviewVerdict.APPROVE),
    ]
    monkeypatch.setattr(
        "repoach.review.orchestrator.Architect",
        lambda **_kw: _StubReviewer(fake_outcomes[0]),
    )
    monkeypatch.setattr(
        "repoach.review.orchestrator.Sentinel",
        lambda **_kw: _StubReviewer(fake_outcomes[1]),
    )
    monkeypatch.setattr(
        "repoach.review.orchestrator.Tester",
        lambda **_kw: _StubReviewer(fake_outcomes[2]),
    )
    monkeypatch.setattr(
        "repoach.review.orchestrator.Scribe",
        lambda **_kw: _StubReviewer(fake_outcomes[3]),
    )

    gh = _StubGitHubForge()
    orch = ReviewTeamOrchestrator(forge=gh, db_path=tmp_path / "review.db", post_to_github=True)
    orch.review_pr(pr_number=42)

    assert len(gh.archive_calls) == 1
    body = gh.archive_calls[0]["body"]
    assert "repoach-review-archive" in body or "Full TeamOutcome" in body
    # The body includes a JSON fence with the team payload.
    assert "```json" in body
    assert '"pr_number": 42' in body
    assert '"final_verdict": "APPROVE"' in body


def test_stub_without_base_skips_archive_upsert(tmp_path, monkeypatch):
    """A stub reporting no base posts its reviews and leaves the archive unwritten."""
    out = _outcome(BotRole.ARCHITECT, ReviewVerdict.APPROVE)
    for role in ("Architect", "Sentinel", "Tester", "Scribe"):
        monkeypatch.setattr(
            f"repoach.review.orchestrator.{role}",
            lambda **_kw: _StubReviewer(out),
        )
    gh = _StubGitHubForge()
    gh.base_ref_name = ""
    orch = ReviewTeamOrchestrator(forge=gh, db_path=tmp_path / "review.db", post_to_github=True)
    team = orch.review_pr(pr_number=8)

    assert team.posted_reviews == 4
    assert team.round_budget is not None
    assert team.round_budget.archive_read is False
    assert gh.archive_calls == []


def test_review_pr_skips_archive_when_dry_run(tmp_path, monkeypatch):
    """Dry-run runs must not push any archive comment."""
    out = _outcome(BotRole.ARCHITECT, ReviewVerdict.APPROVE)
    monkeypatch.setattr(
        "repoach.review.orchestrator.Architect",
        lambda **_kw: _StubReviewer(out),
    )
    monkeypatch.setattr(
        "repoach.review.orchestrator.Sentinel",
        lambda **_kw: _StubReviewer(out),
    )
    monkeypatch.setattr(
        "repoach.review.orchestrator.Tester",
        lambda **_kw: _StubReviewer(out),
    )
    monkeypatch.setattr(
        "repoach.review.orchestrator.Scribe",
        lambda **_kw: _StubReviewer(out),
    )

    gh = _StubGitHubForge()
    orch = ReviewTeamOrchestrator(forge=gh, db_path=tmp_path / "review.db", post_to_github=False)
    orch.review_pr(pr_number=8)
    assert gh.archive_calls == []
    assert gh.posted_reviews == []


@pytest.mark.parametrize("post", [False, True])
def test_refuted_sentinels_posted_only_when_posting(tmp_path, monkeypatch, post):
    """A dry run never replies on inline threads (W1: ``--dry-run`` was not write-free).

    ``post_refuted_finding_sentinels`` posts a reply per refuted finding;
    it used to run outside the posting guard, so ``review pr --dry-run``
    on a PR with repoach threads posted. It now runs only when posting.
    """
    out = _outcome(BotRole.ARCHITECT, ReviewVerdict.APPROVE)
    for role in ("Architect", "Sentinel", "Tester", "Scribe"):
        monkeypatch.setattr(
            f"repoach.review.orchestrator.{role}",
            lambda **_kw: _StubReviewer(out),
        )
    calls: list[int] = []
    monkeypatch.setattr(
        "repoach.review.thread_context.post_refuted_finding_sentinels",
        lambda _forge, _db, pr_number: calls.append(pr_number) or 0,
    )
    gh = _StubGitHubForge()
    orch = ReviewTeamOrchestrator(forge=gh, db_path=tmp_path / "review.db", post_to_github=post)
    orch.review_pr(pr_number=8)
    assert calls == ([8] if post else [])


@pytest.mark.parametrize("post", [False, True])
def test_proposed_escalation_fired_only_when_posting(tmp_path, monkeypatch, post):
    """A dry run never fires the proposed-escalation routine (tech_debt #69).

    ``_fire_proposed_escalation_dossier`` used to run whenever no
    reviewer errored, posting or not; with ``CLAUDE_CODE_ROUTINE_ID`` /
    ``_TOKEN`` set, ``review pr --dry-run`` could start a routine even
    though nothing was posted. It now runs only when posting, mirroring
    the refuted-finding sentinels.

    ``verify_findings_for_pr`` and ``judge_findings_for_pr`` are
    stubbed because neither is the subject under test: a real pass
    over the pre-seeded PROPOSED finding could bump its
    ``verify_attempts`` or change its status, which would make the
    escalation eligibility asserted below flaky rather than
    deterministic.
    """
    from repoach.review.findings import (
        ClaimType,
        Finding,
        FindingStatus,
        Severity,
        init_findings_schema,
        record_finding,
    )
    from repoach.review.notifier import RoutineFireResult
    from repoach.review.refuter import JudgingReport
    from repoach.review.stuck import PROPOSED_ESCALATION_ATTEMPTS

    out = _outcome(BotRole.ARCHITECT, ReviewVerdict.APPROVE)
    for role in ("Architect", "Sentinel", "Tester", "Scribe"):
        monkeypatch.setattr(
            f"repoach.review.orchestrator.{role}",
            lambda **_kw: _StubReviewer(out),
        )
    monkeypatch.setattr(
        "repoach.review.orchestrator.verify_findings_for_pr", lambda *a, **kw: VerificationReport()
    )
    monkeypatch.setattr(
        "repoach.review.orchestrator.judge_findings_for_pr", lambda *a, **kw: JudgingReport()
    )

    db_path = tmp_path / "review.db"
    init_findings_schema(db_path)
    record_finding(
        db_path,
        Finding(
            pr_number=8,
            head_sha="deadbeef",
            round=1,
            finder="architect",
            claim_type=ClaimType.DESIGN,
            severity=Severity.BLOCKING,
            file="src/x.py",
            line_start=3,
            line_end=3,
            claim="unescalated blocker",
            evidence_pointer="src/x.py:3",
            status=FindingStatus.PROPOSED,
            verify_attempts=PROPOSED_ESCALATION_ATTEMPTS,
        ),
    )

    settings = SimpleNamespace(
        claude_code_routine_id="rid",
        claude_code_routine_token=SimpleNamespace(get_secret_value=lambda: "tok"),
    )
    monkeypatch.setattr("repoach.review.orchestrator.get_settings", lambda: settings)
    fired: list[dict] = []

    def _fake_fire_review_routine(
        *, routine_id: str, token: str, payload: dict
    ) -> RoutineFireResult:
        fired.append(payload)
        return RoutineFireResult(
            ok=True, status_code=200, session_id="s", session_url="u", error=None
        )

    monkeypatch.setattr(
        "repoach.review.orchestrator.fire_review_routine", _fake_fire_review_routine
    )

    gh = _StubGitHubForge()
    orch = ReviewTeamOrchestrator(forge=gh, db_path=db_path, post_to_github=post)
    orch.review_pr(pr_number=8)

    escalation_calls = [p for p in fired if p.get("kind") == "proposed_escalation"]
    assert len(escalation_calls) == (1 if post else 0)


class _ClosedGitHubForge(_StubGitHubForge):
    """A stub whose PR reads closed at write time; counts the barrier's state reads."""

    def __init__(self) -> None:
        super().__init__()
        self.state_reads = 0

    def _run(self, args: list[str], *, input_data: str | None = None) -> GhResult:
        if args[:2] == ["pr", "view"] and args[-1] == "state":
            self.state_reads += 1
            return GhResult(0, json.dumps({"state": "CLOSED"}), "", argv=args)
        return super()._run(args, input_data=input_data)


def test_closed_pr_stops_posting_at_the_first_refused_write(tmp_path, monkeypatch):
    """A PR closed before posting costs one state read, not one per write + fallbacks.

    Without the short-circuit each reviewer would retry as COMMENT, fall
    back to per-comment posts, then to a verdict and a fallback comment,
    each re-reading the state (N + 4 reads per reviewer). The first
    :class:`ForgeStateRefusedError` now ends the whole posting sequence
    and the outcome is reported once as ``SKIP_STATE``.
    """
    comment = ReviewComment(file="a.py", line=1, severity="major", body="fix this")
    for role, bot in (
        ("Architect", BotRole.ARCHITECT),
        ("Sentinel", BotRole.SENTINEL),
        ("Tester", BotRole.TESTER),
        ("Scribe", BotRole.SCRIBE),
    ):
        out = _outcome(bot, ReviewVerdict.REQUEST_CHANGES, comments=[comment, comment])
        monkeypatch.setattr(
            f"repoach.review.orchestrator.{role}",
            lambda _out=out, **_kw: _StubReviewer(_out),
        )
    gh = _ClosedGitHubForge()
    orch = ReviewTeamOrchestrator(forge=gh, db_path=tmp_path / "review.db", post_to_github=True)
    team = orch.review_pr(pr_number=8)
    assert gh.state_reads <= len(team.reviews)
    assert gh.state_reads == 1
    assert team.posting_outcome == "SKIP_STATE"
    assert (team.posted_reviews, team.posted_comments) == (0, 0)
    assert gh.batch_calls == gh.posted_reviews == gh.posted_comments == gh.archive_calls == []


def test_review_submit_falls_back_to_issue_comment(tmp_path, monkeypatch):
    """GitHub rejecting every event on the batched review falls back to a comment.

    SP-REVIEW-POST-BATCH: ``review_submit_fail=True`` now makes the stub's
    batched call (:meth:`_StubGitHubForge._pr_review_submit_batch`) fail for every
    event, not just the legacy ``pr_review_submit`` — so each bot still
    exhausts the full fallback chain: batched APPROVE attempt, batched
    COMMENT-downgrade retry, legacy ``pr_review_submit``, then the fallback
    issue comment.
    """
    out = _outcome(BotRole.ARCHITECT, ReviewVerdict.APPROVE)
    for cls in ("Architect", "Sentinel", "Tester", "Scribe"):
        monkeypatch.setattr(
            f"repoach.review.orchestrator.{cls}",
            lambda o=out, **_kw: _StubReviewer(o),
        )

    gh = _StubGitHubForge(review_submit_fail=True)
    orch = ReviewTeamOrchestrator(forge=gh, db_path=tmp_path / "review.db", post_to_github=True)
    team = orch.review_pr(pr_number=21)

    # Each of the 4 bots tried a batched review (APPROVE, then a
    # COMMENT-downgrade retry) — both rejected.
    assert len(gh.batch_calls) == 8
    # ...then each fell back to the legacy per-comment path's verdict submit
    # (also rejected)...
    assert len(gh.posted_reviews) == 4
    assert team.posted_reviews == 0
    # ...then posted a fallback issue comment that succeeded.
    assert team.posted_comments == 4
    fallback_bodies = [c["body"] for c in gh.posted_comments]
    assert all("verdict submission rejected" in b for b in fallback_bodies)


# ---------- SP-REVIEW-POST-BATCH: _publish_outcome batching + fallback ----------


class _BatchGitHubForge(GitHubForge):
    """Truthful gh-transport stub exercising ``_publish_outcome``'s batching contract.

    ``batch_results`` is consumed in call order — one entry per
    :meth:`_pr_review_submit_batch` invocation — so a test can script an
    initial rejection followed by a downgraded-event success (or a
    second rejection, to drive the full-fallback path). The legacy
    ``pr_review_comment`` / ``pr_review_submit`` methods always succeed
    unless overridden by a subclass, matching the pre-batching stub's
    own baseline behavior.
    """

    def __init__(
        self,
        *,
        batch_results: list[GhResult],
        review_id_comments: list[dict[str, object]] | None = None,
    ) -> None:
        super().__init__(cwd=Path("/tmp"), gh_path="/nonexistent/gh", bot_login=_BOT)
        self._batch_results = iter(batch_results)
        self._review_id_comments = review_id_comments or []
        self.batch_calls: list[dict[str, object]] = []
        self.legacy_comment_calls: list[dict[str, object]] = []
        self.legacy_submit_calls: list[dict[str, object]] = []
        self.list_review_id_calls: list[tuple[int, int]] = []

    def _run(self, args: list[str], *, input_data: str | None = None) -> GhResult:
        """Answer the write barrier's state read; every other gh call stays unavailable."""
        if args[:2] == ["pr", "view"] and args[-1] == "state":
            return GhResult(0, json.dumps({"state": "OPEN"}), "", argv=args)
        return super()._run(args, input_data=input_data)

    def _pr_review_submit_batch(
        self,
        pr_number: int,
        *,
        commit_sha: str,
        verdict: str,
        body: str,
        comments: list[dict[str, object]],
    ) -> GhResult:
        self.batch_calls.append(
            {
                "pr": pr_number,
                "commit_sha": commit_sha,
                "verdict": verdict,
                "body": body,
                "comments": comments,
            }
        )
        return next(self._batch_results)

    def _list_review_id_comments(self, pr_number: int, review_id: int) -> list[dict[str, object]]:
        self.list_review_id_calls.append((pr_number, review_id))
        return self._review_id_comments

    def _pr_review_comment(self, pr_number: int, **kw) -> GhResult:
        self.legacy_comment_calls.append({"pr": pr_number, **kw})
        return GhResult(0, "", "", argv=["gh", "api"])

    def _pr_review_submit(self, pr_number: int, **kw) -> GhResult:
        self.legacy_submit_calls.append({"pr": pr_number, **kw})
        return GhResult(0, "", "", argv=["gh", "pr", "review"])


def _team_outcome(pr_number: int = 1) -> TeamOutcome:
    """Build a bare TeamOutcome for direct ``_publish_outcome`` tests."""
    return TeamOutcome(
        pr_number=pr_number,
        final_verdict=ReviewVerdict.APPROVE,
        n_blockers=0,
        n_majors=0,
    )


def test_publish_outcome_downgrades_to_comment_event_on_batch_rejection(tmp_path):
    """AC2: a rejected APPROVE/REQUEST_CHANGES batch retries once as COMMENT."""
    outcome = _outcome(
        BotRole.SENTINEL,
        ReviewVerdict.REQUEST_CHANGES,
        comments=[ReviewComment(file="a.py", line=1, severity="major", body="fix this")],
    )
    gh = _BatchGitHubForge(
        batch_results=[
            GhResult(
                1, "", "GraphQL: GITHUB_TOKEN cannot submit REQUEST_CHANGES", argv=["gh", "api"]
            ),
            GhResult(0, json.dumps({"id": 555}), "", argv=["gh", "api"]),
        ]
    )
    orch = ReviewTeamOrchestrator(forge=gh, db_path=tmp_path / "review.db", post_to_github=True)
    team = _team_outcome()

    orch._publish_outcome(
        pr_number=1, outcome=outcome, head_sha="deadbeef", team=team, posted_ids={}
    )

    assert len(gh.batch_calls) == 2
    assert gh.batch_calls[0]["verdict"] == "REQUEST_CHANGES"
    assert gh.batch_calls[1]["verdict"] == "COMMENT"
    assert gh.legacy_comment_calls == []
    assert gh.legacy_submit_calls == []
    assert team.posted_reviews == 1
    assert team.posted_comments == 1


def test_publish_outcome_falls_back_to_per_comment_when_batch_fully_rejected(tmp_path):
    """AC3: a batch rejected on both events falls back to the legacy sequence."""
    outcome = _outcome(
        BotRole.SENTINEL,
        ReviewVerdict.REQUEST_CHANGES,
        comments=[ReviewComment(file="a.py", line=1, severity="major", body="fix this")],
    )
    rejection = GhResult(1, "", "422 Unprocessable Entity", argv=["gh", "api"])
    gh = _BatchGitHubForge(batch_results=[rejection, rejection])
    orch = ReviewTeamOrchestrator(forge=gh, db_path=tmp_path / "review.db", post_to_github=True)
    team = _team_outcome()

    orch._publish_outcome(
        pr_number=1, outcome=outcome, head_sha="deadbeef", team=team, posted_ids={}
    )

    assert len(gh.batch_calls) == 2
    assert len(gh.legacy_comment_calls) == 1
    assert len(gh.legacy_submit_calls) == 1
    assert team.posted_comments == 1
    assert team.posted_reviews == 1


def test_publish_outcome_recovers_posted_ids_from_batched_review(tmp_path):
    """AC4: a successful batch's comment ids populate posted_ids via its own review id."""
    outcome = _outcome(
        BotRole.SENTINEL,
        ReviewVerdict.APPROVE,
        comments=[
            ReviewComment(file="a.py", line=1, severity="minor", body="nit one"),
            ReviewComment(file="b.py", line=9, severity="minor", body="nit two"),
        ],
    )
    gh = _BatchGitHubForge(
        batch_results=[GhResult(0, json.dumps({"id": 900}), "", argv=["gh", "api"])],
        review_id_comments=[
            {"id": 11, "path": "a.py", "line": 1},
            {"id": 12, "path": "b.py", "line": 9},
        ],
    )
    orch = ReviewTeamOrchestrator(forge=gh, db_path=tmp_path / "review.db", post_to_github=True)
    team = _team_outcome()
    posted_ids: dict[tuple[str, int], int] = {}

    orch._publish_outcome(
        pr_number=1, outcome=outcome, head_sha="deadbeef", team=team, posted_ids=posted_ids
    )

    assert len(gh.batch_calls) == 1
    assert gh.list_review_id_calls == [(1, 900)]
    assert posted_ids == {("a.py", 1): 11, ("b.py", 9): 12}
    assert team.posted_reviews == 1
    assert team.posted_comments == 2


def test_one_failing_reviewer_does_not_break_team(tmp_path, monkeypatch):
    """A single reviewer crashing yields a degraded outcome, others run.

    SP-REVIEW-TRANSPORT-ERROR-VERDICT: a crashed reviewer's outcome
    carries ``ReviewVerdict.ERROR``, is never auto-promoted to APPROVE,
    and makes the team verdict ``ERROR``. The crash-resilience contract
    still holds — every other reviewer runs to completion.
    """

    class _BoomReviewer:
        role = BotRole.SENTINEL

        def review_diff(self, diff, *, pr_number=None, **_kwargs):
            raise RuntimeError("synthetic NIM chain exhaustion")

    out_ok = _outcome(BotRole.ARCHITECT, ReviewVerdict.APPROVE)
    monkeypatch.setattr(
        "repoach.review.orchestrator.Architect",
        lambda **_kw: _StubReviewer(out_ok),
    )
    monkeypatch.setattr(
        "repoach.review.orchestrator.Sentinel",
        lambda **_kw: _BoomReviewer(),
    )
    monkeypatch.setattr(
        "repoach.review.orchestrator.Tester",
        lambda **_kw: _StubReviewer(_outcome(BotRole.TESTER, ReviewVerdict.APPROVE)),
    )
    monkeypatch.setattr(
        "repoach.review.orchestrator.Scribe",
        lambda **_kw: _StubReviewer(_outcome(BotRole.SCRIBE, ReviewVerdict.APPROVE)),
    )

    gh = _StubGitHubForge()
    orch = ReviewTeamOrchestrator(forge=gh, db_path=tmp_path / "review.db", post_to_github=False)
    team = orch.review_pr(pr_number=11)
    # Three healthy + one degraded sentinel = 4 outcomes.
    assert len(team.reviews) == 4
    sentinel_out = next(o for o in team.reviews if o.role == BotRole.SENTINEL)
    assert sentinel_out.verdict == ReviewVerdict.ERROR
    assert "bot crashed" in sentinel_out.summary
    assert "[auto-promoted" not in sentinel_out.summary
    assert team.final_verdict == ReviewVerdict.ERROR


def test_crashed_reviewer_leaves_the_ledger_review_incomplete(tmp_path, monkeypatch):
    """A crashed reviewer under ERROR still marks the bench incomplete in the ledger.

    The ``_(bot crashed:`` sentinel is what ``findings_bridge`` counts as
    unparsed; the merge gate refuses on ``review_complete=False``. The ERROR
    verdict changes the team verdict and posting, not this ledger fact.
    """
    from repoach.review.merge_gate import summarise_ledger_facts

    class _BoomReviewer:
        role = BotRole.SENTINEL

        def review_diff(self, diff, *, pr_number=None, **_kwargs):
            raise RuntimeError("synthetic chain exhaustion")

    monkeypatch.setattr(
        "repoach.review.orchestrator.Architect",
        lambda **_kw: _StubReviewer(_outcome(BotRole.ARCHITECT, ReviewVerdict.APPROVE)),
    )
    monkeypatch.setattr("repoach.review.orchestrator.Sentinel", lambda **_kw: _BoomReviewer())
    monkeypatch.setattr(
        "repoach.review.orchestrator.Tester",
        lambda **_kw: _StubReviewer(_outcome(BotRole.TESTER, ReviewVerdict.APPROVE)),
    )
    monkeypatch.setattr(
        "repoach.review.orchestrator.Scribe",
        lambda **_kw: _StubReviewer(_outcome(BotRole.SCRIBE, ReviewVerdict.APPROVE)),
    )
    db = tmp_path / "review.db"
    team = ReviewTeamOrchestrator(
        forge=_StubGitHubForge(), db_path=db, post_to_github=True, repo_root=tmp_path
    ).review_pr(pr_number=12)

    assert team.final_verdict == ReviewVerdict.ERROR
    assert team.head_sha
    facts = summarise_ledger_facts(db, pr_number=12, head_sha=team.head_sha)
    assert facts.review_integrity_known is True
    assert facts.review_complete is False


def test_team_outcome_to_dict_shape():
    """The serialised payload exposes the per-bot comments in full."""
    from repoach.review.orchestrator import team_outcome_to_dict

    team = TeamOutcome(
        pr_number=99,
        final_verdict=ReviewVerdict.APPROVE,
        n_blockers=0,
        n_majors=1,
        reviews=[
            _outcome(
                BotRole.ARCHITECT,
                ReviewVerdict.COMMENT,
                comments=[ReviewComment(file="x.py", line=10, severity="major", body="extract")],
            )
        ],
        posted_comments=1,
        posted_reviews=1,
    )
    payload = team_outcome_to_dict(team)
    assert payload["pr_number"] == 99
    assert payload["final_verdict"] == "APPROVE"
    assert payload["reviews"][0]["role"] == "architect"
    assert payload["reviews"][0]["comments"][0]["severity"] == "major"
    # round-trips JSON cleanly
    assert json.loads(json.dumps(payload, default=str))["n_majors"] == 1


# ---------------------------------------------------------------------------
# SP-DEV-V2-B: the findings Coder is plan-aware (spec doc as fix context)
# ---------------------------------------------------------------------------


def test_respond_to_findings_substitutes_spec_plan_placeholder() -> None:
    """When spec_plan is provided, ``{SPEC_PLAN}`` is replaced in the prompt."""
    from unittest.mock import MagicMock

    from repoach.review.reviewer import Coder

    loop = MagicMock()
    result = MagicMock()
    result.text = '{"fixes": [], "commit_message": "", "summary": "x"}'
    result.model_used = "stub"
    result.elapsed_s = 0.0
    result.tokens_used = 0
    loop.run_oneshot.return_value = result

    coder = Coder(loop=loop)
    coder.respond_to_findings(
        findings=[],
        diff="diff --git a/x b/x\n",
        spec_plan="# SP-DEV-V2-B unique-marker-zzz",
    )
    args, kwargs = loop.run_oneshot.call_args
    rendered_prompt = args[0] if args else kwargs.get("prompt", "")
    assert "unique-marker-zzz" in rendered_prompt
    assert "{SPEC_PLAN}" not in rendered_prompt


def test_respond_to_findings_with_no_spec_plan_uses_placeholder() -> None:
    """When spec_plan is None, the prompt carries the fallback line."""
    from unittest.mock import MagicMock

    from repoach.review.reviewer import Coder

    loop = MagicMock()
    result = MagicMock()
    result.text = '{"fixes": [], "commit_message": "", "summary": "x"}'
    result.model_used = "stub"
    result.elapsed_s = 0.0
    result.tokens_used = 0
    loop.run_oneshot.return_value = result

    coder = Coder(loop=loop)
    coder.respond_to_findings(findings=[], diff="diff")
    args, kwargs = loop.run_oneshot.call_args
    rendered_prompt = args[0] if args else kwargs.get("prompt", "")
    assert "no spec context" in rendered_prompt
    assert "{SPEC_PLAN}" not in rendered_prompt


def test_reviewer_render_prompt_substitutes_spec_plan_placeholder() -> None:
    """When spec_plan is provided, every reviewer's rendered prompt carries it."""
    from unittest.mock import MagicMock

    from repoach.review.reviewer import Architect, Scribe, Sentinel, Tester

    for cls in (Architect, Sentinel, Tester, Scribe):
        loop = MagicMock()
        result = MagicMock()
        result.text = '{"verdict": "APPROVE", "summary": "x", "comments": []}'
        result.model_used = "stub"
        result.elapsed_s = 0.0
        result.tokens_used = 0
        loop.run_oneshot.return_value = result
        reviewer = cls(loop=loop)
        reviewer.review_diff(
            "diff --git a/x b/x\n",
            spec_plan="# SP-DEV-V2-B2 reviewer-marker-yyy",
        )
        args, kwargs = loop.run_oneshot.call_args
        rendered_prompt = args[0] if args else kwargs.get("prompt", "")
        assert "reviewer-marker-yyy" in rendered_prompt, f"{cls.__name__}: marker missing"
        assert "{SPEC_PLAN}" not in rendered_prompt, f"{cls.__name__}: placeholder not substituted"


def test_reviewer_render_prompt_with_no_spec_plan_uses_placeholder() -> None:
    """When spec_plan is None, the prompt has the no-context fallback line."""
    from unittest.mock import MagicMock

    from repoach.review.reviewer import Architect

    loop = MagicMock()
    result = MagicMock()
    result.text = '{"verdict": "APPROVE", "summary": "x", "comments": []}'
    result.model_used = "stub"
    result.elapsed_s = 0.0
    result.tokens_used = 0
    loop.run_oneshot.return_value = result
    reviewer = Architect(loop=loop)
    reviewer.review_diff("diff --git a/x b/x\n")
    args, kwargs = loop.run_oneshot.call_args
    rendered_prompt = args[0] if args else kwargs.get("prompt", "")
    assert "no spec context" in rendered_prompt
    assert "{SPEC_PLAN}" not in rendered_prompt


def test_run_team_review_loads_spec_from_branch_name(tmp_path) -> None:
    """orchestrator.review_pr forwards the spec markdown to every reviewer."""
    from unittest.mock import MagicMock, patch

    from repoach.review.orchestrator import ReviewTeamOrchestrator

    gh = MagicMock()
    gh.diff.return_value = Diff(text="diff --git a/x b/x\n", files=["x"])
    gh.pull_request.return_value = PullRequest(number=999, head_ref="feat/sp-fake-impl")
    gh.head_sha.return_value = "abc123"
    gh.comments.return_value = []

    fake_plan = MagicMock()
    fake_plan.raw_markdown = "# Fake spec — unique-spec-marker-aaa"

    orch = ReviewTeamOrchestrator(forge=gh, db_path=tmp_path / "review.db", post_to_github=False)
    # Patch AgentLoop in the reviewer module so Reviewer.__init__
    # does not try to validate the NIM API key (CI has no secret).
    with (
        patch("repoach.review.reviewer.AgentLoop", return_value=MagicMock()),
        patch("repoach.review.orchestrator.load_spec", return_value=fake_plan) as mloader,
        patch("repoach.review.reviewer.Architect.review_diff") as march,
        patch("repoach.review.reviewer.Sentinel.review_diff") as msent,
        patch("repoach.review.reviewer.Tester.review_diff") as mtest,
        patch("repoach.review.reviewer.Scribe.review_diff") as mscribe,
    ):
        for m in (march, msent, mtest, mscribe):
            m.return_value = MagicMock(
                role=MagicMock(value="x"),
                verdict=MagicMock(value="APPROVE"),
                summary="ok",
                comments=[],
                model_used="stub",
                elapsed_s=0.0,
                tokens_used=0,
                raw_response="",
            )
        orch.review_pr(pr_number=999)

    mloader.assert_called_once()
    assert mloader.call_args.args[0] == "SP-FAKE"
    for m in (march, msent, mtest, mscribe):
        assert m.call_count == 1, "each reviewer dispatched exactly once"
        assert m.call_args.kwargs.get("spec_plan") == fake_plan.raw_markdown


def test_run_team_review_anchors_to_sub_specs_for_decomposed_parent(tmp_path) -> None:
    """A decomposed (superseded-parent) PR feeds reviewers the anchored sub-spec inputs."""
    from unittest.mock import MagicMock, patch

    from repoach.review.orchestrator import ReviewTeamOrchestrator
    from repoach.review.subspec_anchor import AnchoredReview

    gh = MagicMock()
    gh.diff.return_value = Diff(text="diff --git a/x b/x\n", files=["x"])
    gh.pull_request.return_value = PullRequest(number=999, head_ref="feat/sp-parent-impl")
    gh.head_sha.return_value = "abc123"
    gh.comments.return_value = []

    anchored = AnchoredReview(
        parent_id="SP-PARENT",
        sub_spec_ids=("SP-PARENT-1", "SP-PARENT-2"),
        spec_plan_md="ANCHORED-MARKDOWN-marker-bbb",
        arch_edges="ANCHORED-EDGES-marker-ccc",
    )

    orch = ReviewTeamOrchestrator(forge=gh, db_path=tmp_path / "review.db", post_to_github=False)
    with (
        patch("repoach.review.reviewer.AgentLoop", return_value=MagicMock()),
        patch("repoach.review.orchestrator.load_spec", side_effect=FileNotFoundError("no doc")),
        patch(
            "repoach.review.subspec_anchor.maybe_anchor_decomposed_parent",
            return_value=anchored,
        ) as manchor,
        patch("repoach.review.reviewer.Architect.review_diff") as march,
        patch("repoach.review.reviewer.Sentinel.review_diff") as msent,
        patch("repoach.review.reviewer.Tester.review_diff") as mtest,
        patch("repoach.review.reviewer.Scribe.review_diff") as mscribe,
    ):
        for m in (march, msent, mtest, mscribe):
            m.return_value = MagicMock(
                role=MagicMock(value="x"),
                verdict=MagicMock(value="APPROVE"),
                summary="ok",
                comments=[],
                model_used="stub",
                elapsed_s=0.0,
                tokens_used=0,
                raw_response="",
            )
        orch.review_pr(pr_number=999)

    manchor.assert_called_once()
    assert manchor.call_args.args[0] == "feat/sp-parent-impl"
    for m in (march, msent, mtest, mscribe):
        assert m.call_args.kwargs.get("spec_plan") == "ANCHORED-MARKDOWN-marker-bbb"
        assert m.call_args.kwargs.get("arch_edges") == "ANCHORED-EDGES-marker-ccc"


def _install_architect_and_tester(monkeypatch, *, architect_file: str) -> None:
    """Stub the four reviewers: an Architect design finding and a Tester bug finding."""
    architect = _outcome(
        BotRole.ARCHITECT,
        ReviewVerdict.APPROVE,
        comments=[
            ReviewComment(
                file=architect_file, line=1, severity="major", body="layering design smell"
            )
        ],
    )
    tester = _outcome(
        BotRole.TESTER,
        ReviewVerdict.APPROVE,
        comments=[
            ReviewComment(file="src/x.py", line=1, severity="major", body="crash on empty input")
        ],
    )
    stubs = {
        "Architect": architect,
        "Sentinel": _outcome(BotRole.SENTINEL, ReviewVerdict.APPROVE),
        "Tester": tester,
        "Scribe": _outcome(BotRole.SCRIBE, ReviewVerdict.APPROVE),
    }
    for name, outcome in stubs.items():
        monkeypatch.setattr(
            f"repoach.review.orchestrator.{name}",
            lambda _o=outcome, **_kw: _StubReviewer(_o),
        )


def _real_refuter(monkeypatch, prompts: list[str]) -> None:
    """Route the orchestrator to the real refuter with a recording fake judge."""
    import functools

    from repoach.review import refuter

    def _factory():
        def _judge(prompt: str) -> str:
            prompts.append(prompt)
            return 'VERDICT: {"refuted": true, "reasoning": "no concrete defect"}'

        return _judge

    monkeypatch.setattr(
        "repoach.review.orchestrator.judge_findings_for_pr",
        functools.partial(refuter.judge_findings_for_pr, judge_factory=_factory),
    )


def test_orchestrator_logs_one_finding_deferred_event_per_deferral(monkeypatch, tmp_path: Path):
    """Each deferral is one ``review_team.finding_deferred`` event; the aggregate keeps its shape."""
    from structlog.testing import capture_logs

    _install_architect_and_tester(monkeypatch, architect_file="a.py")

    def _verifier_down(*_a, **_kw):
        raise RuntimeError("verifier down")

    monkeypatch.setattr("repoach.review.orchestrator.verify_findings_for_pr", _verifier_down)
    prompts: list[str] = []
    _real_refuter(monkeypatch, prompts)
    orch = ReviewTeamOrchestrator(
        forge=_StubGitHubForge(),
        db_path=tmp_path / "review.db",
        post_to_github=False,
        max_workers=2,
        repo_root=tmp_path,
    )

    with capture_logs() as logs:
        team = orch.review_pr(pr_number=99)

    verify_failed = [e for e in logs if e["event"] == "review_team.findings_verify_failed"]
    assert len(verify_failed) == 1
    assert verify_failed[0]["log_level"] == "warning"
    assert verify_failed[0]["exc"] == "RuntimeError"
    deferred = [e for e in logs if e["event"] == "review_team.finding_deferred"]
    assert sorted((e["file"], e["state"], e["reason"]) for e in deferred) == [
        ("a.py", "deferred", "evidence outside the diff"),
        ("src/x.py", "unverified", "not yet mechanically verified"),
    ]
    judged = [e for e in logs if e["event"] == "review_team.findings_judged"]
    assert len(judged) == 1
    assert {k: judged[0][k] for k in ("verified", "refuted", "deferred", "unverified")} == {
        "verified": 0,
        "refuted": 0,
        "deferred": 1,
        "unverified": 1,
    }
    assert judged[0]["model_calls"] == 0
    assert prompts == []
    assert sorted((r.file, r.state) for r in team.refutations) == [
        ("a.py", "deferred"),
        ("src/x.py", "unverified"),
    ]
    assert team.refuter_summary == (
        "refuter: judged 0, refuted 0, deferred 1 (evidence outside the diff), "
        "unverified 1 (not yet mechanically verified), evidence_tokens total 0"
    )


def test_orchestrator_finding_deferred_event_absent_when_everything_is_judged(
    monkeypatch, tmp_path: Path
):
    """With verification run first and readable evidence, every finding gets a verdict."""
    from structlog.testing import capture_logs

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "x.py").write_text("y = 2\n", encoding="utf-8")
    _install_architect_and_tester(monkeypatch, architect_file="src/x.py")
    prompts: list[str] = []
    _real_refuter(monkeypatch, prompts)
    orch = ReviewTeamOrchestrator(
        forge=_StubGitHubForge(),
        db_path=tmp_path / "review.db",
        post_to_github=False,
        max_workers=2,
        repo_root=tmp_path,
    )

    with capture_logs() as logs:
        team = orch.review_pr(pr_number=99)

    assert [e for e in logs if e["event"] == "review_team.finding_deferred"] == []
    assert len(prompts) == 2
    assert {r.state for r in team.refutations} == {"refuted"}
