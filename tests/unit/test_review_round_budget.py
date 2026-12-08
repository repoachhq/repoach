"""SP-REVIEW-ROUND-BUDGET: a pull request gets a bounded number of fix rounds.

A fix round is a push a review then reviewed: the count is the distinct
heads of the pull request's completed review runs in the ledger, minus
the opening review. ``[review].max_rounds`` (default 4) bounds it; once
spent the Coder pushes nothing, and the review that first finds it spent
with blocking findings left fires one named dossier.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import typer

from repoach.cli import review_cmds
from repoach.forge import Diff, PullRequest
from repoach.project.config import ConfigError, ProjectConfig, parse_project_config
from repoach.review import coder_findings, coder_loop
from repoach.review.coder_findings import CoderFindingsResult, run_coder_fix_from_findings
from repoach.review.finding_verifiers import VerificationReport
from repoach.review.findings import (
    ClaimType,
    Finding,
    FindingStatus,
    ReviewRun,
    Severity,
    fetch_findings,
    init_findings_schema,
    record_finding,
    record_review_run,
)
from repoach.review.notifier import RoutineFireResult
from repoach.review.orchestrator import ReviewTeamOrchestrator
from repoach.review.refuter import JudgingReport
from repoach.review.reviewer import BotRole, ReviewVerdict
from repoach.review.round_budget import (
    DEFAULT_MAX_ROUNDS,
    assess_round_budget,
    fetch_reviewed_heads,
    read_round_budget,
)
from tests.unit.test_review_team import _outcome, _StubGitHubForge, _StubReviewer

_PR = 8


def _sha(n: int) -> str:
    return f"{n:040x}"


def _store_run(db: Path, head: str, *, run_id: str = "") -> None:
    record_review_run(
        db,
        ReviewRun(
            run_id=run_id or f"run-{head[-4:]}",
            pr_number=_PR,
            head_sha=head,
            completed_at="2026-12-08T00:00:00+00:00",
            final_verdict="REQUEST_CHANGES",
            payload={},
        ),
    )


def _project(root: Path, body: str) -> Path:
    """A git repository of its own with ``repoach.toml``, so it is its project root."""
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "repoach.toml").write_text(body, encoding="utf-8")
    return root


def _config_root(tmp_path: Path, body: str) -> Path:
    return _project(tmp_path / "cfg", body)


def test_counts_distinct_heads(tmp_path: Path) -> None:
    db = tmp_path / "f.db"
    for n in (1, 2, 3):
        _store_run(db, _sha(n))
    _store_run(db, _sha(99), run_id="other")
    record_review_run(
        db,
        ReviewRun(
            run_id="pr9",
            pr_number=9,
            head_sha=_sha(50),
            completed_at="2026-12-08T00:00:00+00:00",
            final_verdict="APPROVE",
            payload={},
        ),
    )

    heads = fetch_reviewed_heads(db, _PR)
    budget = assess_round_budget(heads, head_sha=_sha(4), max_rounds=4, blocking=True)

    assert heads == [_sha(1), _sha(2), _sha(3), _sha(99)]
    assert budget.rounds_used == 4
    assert budget.head_is_new is True
    assert budget.spent is True
    assert budget.exhausted is True


def test_forced_rereview_adds_no_round(tmp_path: Path) -> None:
    db = tmp_path / "f.db"
    _store_run(db, _sha(1))
    _store_run(db, _sha(2))
    _store_run(db, _sha(2), run_id="forced")

    budget = assess_round_budget(
        fetch_reviewed_heads(db, _PR), head_sha=_sha(2), max_rounds=4, blocking=True
    )

    assert budget.rounds_used == 1
    assert budget.head_is_new is False
    assert budget.spent is False


def test_opening_review_is_not_a_round() -> None:
    opening = assess_round_budget([], head_sha=_sha(1), max_rounds=1, blocking=True)
    first_fix = assess_round_budget([_sha(1)], head_sha=_sha(2), max_rounds=1, blocking=True)

    assert opening.rounds_used == 0
    assert opening.spent is False
    assert first_fix.rounds_used == 1
    assert first_fix.exhausted is True
    assert first_fix.lines() == [
        "round budget: 1 of 1 fix rounds used ([review].max_rounds)",
        "round budget exhausted: 1 of 1 fix rounds used ([review].max_rounds = 1); "
        "the Coder will not push again; a human decides the next step",
    ]


def test_max_rounds_default(tmp_path: Path) -> None:
    assert DEFAULT_MAX_ROUNDS == 4
    assert ProjectConfig().review.max_rounds == 4
    parsed = parse_project_config("[review]\nmax_rounds = 7\n", tmp_path / "repoach.toml")
    assert parsed.review.max_rounds == 7


@pytest.mark.parametrize("value", ["0", "-1", "true", '"4"', "2.5"])
def test_max_rounds_refuses(tmp_path: Path, value: str) -> None:
    with pytest.raises(ConfigError) as exc:
        parse_project_config(f"[review]\nmax_rounds = {value}\n", tmp_path / "repoach.toml")
    assert exc.value.key == "review.max_rounds"


def test_approved_head_is_not_exhausted() -> None:
    budget = assess_round_budget(
        [_sha(n) for n in range(1, 6)], head_sha=_sha(6), max_rounds=4, blocking=False
    )

    assert budget.spent is True
    assert budget.exhausted is False
    assert budget.lines() == ["round budget: 5 of 4 fix rounds used ([review].max_rounds)"]


def test_unreadable_ledger_is_an_unknown_budget(tmp_path: Path) -> None:
    db = tmp_path / "f.db"
    db.mkdir()

    budget = read_round_budget(
        db, _PR, head_sha=_sha(1), config_root=_config_root(tmp_path, ""), blocking=True
    )

    assert budget.rounds_used is None
    assert budget.spent is True
    assert budget.exhausted is False
    assert budget.lines()[0].startswith("round budget: unknown (")


def _review_team(
    monkeypatch: pytest.MonkeyPatch, *, verdict: ReviewVerdict = ReviewVerdict.APPROVE
) -> list[dict]:
    out = _outcome(BotRole.ARCHITECT, verdict)
    for role in ("Architect", "Sentinel", "Tester", "Scribe"):
        monkeypatch.setattr(f"repoach.review.orchestrator.{role}", lambda **_kw: _StubReviewer(out))
    monkeypatch.setattr(
        "repoach.review.orchestrator.verify_findings_for_pr", lambda *a, **kw: VerificationReport()
    )
    monkeypatch.setattr(
        "repoach.review.orchestrator.judge_findings_for_pr", lambda *a, **kw: JudgingReport()
    )
    settings = SimpleNamespace(
        claude_code_routine_id="rid",
        claude_code_routine_token=SimpleNamespace(get_secret_value=lambda: "tok"),
    )
    monkeypatch.setattr("repoach.review.orchestrator.get_settings", lambda: settings)
    fired: list[dict] = []

    def _fire(*, routine_id: str, token: str, payload: dict) -> RoutineFireResult:
        fired.append(payload)
        return RoutineFireResult(
            ok=True, status_code=200, session_id="s", session_url="u", error=None
        )

    monkeypatch.setattr("repoach.review.orchestrator.fire_review_routine", _fire)
    return fired


def _open_blocker(db: Path, head: str) -> None:
    init_findings_schema(db)
    record_finding(
        db,
        Finding(
            pr_number=_PR,
            head_sha=head,
            round=1,
            finder="architect",
            claim_type=ClaimType.DESIGN,
            severity=Severity.BLOCKING,
            file="src/x.py",
            line_start=1,
            line_end=1,
            claim="still blocking",
            evidence_pointer="src/x.py:1",
            status=FindingStatus.OPEN,
        ),
    )


def _budget_dossiers(fired: list[dict]) -> list[dict]:
    return [p for p in fired if p.get("kind") == "round_budget_exhausted"]


def _orchestrator(db: Path, head: str, config_root: Path) -> ReviewTeamOrchestrator:
    return ReviewTeamOrchestrator(
        forge=_StubGitHubForge(),
        db_path=db,
        post_to_github=True,
        head_sha=head,
        config_root=config_root,
    )


def test_review_fires_once_when_exhausted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fired = _review_team(monkeypatch)
    db = tmp_path / "review.db"
    _store_run(db, _sha(1))
    _store_run(db, _sha(2))
    _open_blocker(db, _sha(3))
    config_root = _config_root(tmp_path, "[review]\nmax_rounds = 2\n")

    team = _orchestrator(db, _sha(3), config_root).review_pr(pr_number=_PR)

    dossiers = _budget_dossiers(fired)
    assert len(dossiers) == 1
    assert dossiers[0]["pr_number"] == _PR
    assert dossiers[0]["head_sha"] == _sha(3)
    assert dossiers[0]["max_rounds"] == 2
    assert dossiers[0]["rounds_used"] == 2
    assert dossiers[0]["reviewed_heads"] == [_sha(1), _sha(2), _sha(3)]
    assert dossiers[0]["open_blocking_ids"]
    assert team.round_budget is not None
    assert team.round_budget.exhausted is True


def test_replay_never_fires(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fired = _review_team(monkeypatch)
    db = tmp_path / "review.db"
    _store_run(db, _sha(1))
    _store_run(db, _sha(2))
    _open_blocker(db, _sha(3))
    config_root = _config_root(tmp_path, "[review]\nmax_rounds = 2\n")
    _orchestrator(db, _sha(3), config_root).review_pr(pr_number=_PR)

    replayed = _orchestrator(db, _sha(3), config_root).review_pr(pr_number=_PR)

    assert replayed.cached is True
    assert len(_budget_dossiers(fired)) == 1
    assert replayed.round_budget is not None
    assert replayed.round_budget.rounds_used == 2
    assert replayed.round_budget.exhausted is True


def test_review_within_budget_fires_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fired = _review_team(monkeypatch)
    db = tmp_path / "review.db"
    _store_run(db, _sha(1))
    _open_blocker(db, _sha(2))

    team = _orchestrator(db, _sha(2), _config_root(tmp_path, "")).review_pr(pr_number=_PR)

    assert _budget_dossiers(fired) == []
    assert team.round_budget is not None
    assert team.round_budget.rounds_used == 1
    assert team.round_budget.max_rounds == DEFAULT_MAX_ROUNDS


def test_archive_names_the_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _review_team(monkeypatch)
    db = tmp_path / "review.db"
    _store_run(db, _sha(1))
    _store_run(db, _sha(2))
    _open_blocker(db, _sha(3))
    forge = _StubGitHubForge()
    orch = ReviewTeamOrchestrator(
        forge=forge,
        db_path=db,
        post_to_github=True,
        head_sha=_sha(3),
        config_root=_config_root(tmp_path, "[review]\nmax_rounds = 2\n"),
    )

    orch.review_pr(pr_number=_PR)

    bodies = [call["body"] for call in forge.archive_calls]
    assert any("## Round budget" in body for body in bodies)
    assert any(
        "round budget exhausted: 2 of 2 fix rounds used ([review].max_rounds = 2)" in body
        for body in bodies
    )
    assert any('"round_budget"' in body for body in bodies)


def _settings(db: Path) -> SimpleNamespace:
    return SimpleNamespace(
        db_path=str(db),
        claude_code_routine_id="",
        claude_code_routine_token=None,
        integration_branch="develop",
    )


def _forge_at(head: str) -> MagicMock:
    forge = MagicMock()
    forge.name = "github"
    forge.pull_request.return_value = PullRequest(
        number=_PR, base_ref="develop", head_ref="feat/x", state="open", head_sha=head
    )
    forge.diff.return_value = Diff(text="diff")
    return forge


@pytest.mark.usefixtures("base_resolves")
def test_coder_refuses_when_spent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "f.db"
    for n in range(1, 5):
        _store_run(db, _sha(n))
    _open_blocker(db, _sha(4))
    repo = _project(tmp_path / "repo", "[review]\nmax_rounds = 3\n")
    monkeypatch.setattr(coder_loop, "fetch_ci_status", lambda *a, **k: (coder_loop.CI_GREEN, []))
    monkeypatch.setattr(coder_findings, "get_settings", lambda: _settings(db))
    coder = MagicMock()

    res = run_coder_fix_from_findings(
        _PR, forge=_forge_at(_sha(4)), repo_root=repo, coder=coder, db_path=db
    )

    coder.respond_to_findings.assert_not_called()
    assert res.pushed is False
    assert res.round_budget_exhausted is True
    assert res.stuck is False
    assert res.no_op_reason == (
        "round budget exhausted: 3 of 3 fix rounds used ([review].max_rounds = 3); "
        "the Coder will not push again; a human decides the next step"
    )
    assert len(fetch_findings(db, _PR, status=FindingStatus.OPEN)) == 1


@pytest.mark.usefixtures("base_resolves")
def test_coder_refuses_when_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "f.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE pr_review_runs (id INTEGER PRIMARY KEY, pr_number INTEGER)")
    _open_blocker(db, _sha(1))
    repo = _project(tmp_path / "repo", "")
    monkeypatch.setattr(coder_loop, "fetch_ci_status", lambda *a, **k: (coder_loop.CI_GREEN, []))
    monkeypatch.setattr(coder_findings, "get_settings", lambda: _settings(db))
    coder = MagicMock()

    res = run_coder_fix_from_findings(
        _PR, forge=_forge_at(_sha(1)), repo_root=repo, coder=coder, db_path=db
    )

    coder.respond_to_findings.assert_not_called()
    assert res.round_budget_exhausted is True
    assert res.no_op_reason is not None
    assert res.no_op_reason.startswith("round budget unknown (")
    assert "OperationalError" in res.no_op_reason


def test_cli_exits_3_on_spent_budget(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        review_cmds,
        "run_coder_fix_from_findings",
        lambda pr, **_kwargs: CoderFindingsResult(
            pr_number=pr, round_budget_exhausted=True, no_op_reason="round budget exhausted"
        ),
    )

    with pytest.raises(typer.Exit) as exc:
        review_cmds.review_fix(_PR, forge_name=None)

    assert exc.value.exit_code == 3
    payload = json.loads(capsys.readouterr().out)
    assert payload["round_budget_exhausted"] is True
