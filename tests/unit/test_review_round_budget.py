"""SP-REVIEW-ROUND-BUDGET: a pull request gets a bounded number of fix rounds.

A fix round is a push a review then reviewed: the count is the distinct
reviewed heads, minus the opening review. The heads come from the ledger
united with the bot's archive comment (0.3 D1b), since a CI job starts
from an empty ledger. ``[review].max_rounds`` (default 4) is read at the
pull request's base (0.3 D2b), never from its checkout; once spent the
Coder pushes nothing, and the review that first finds it spent with
blocking findings left fires one named dossier, after its run is stored.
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
from sqlalchemy.exc import OperationalError
from structlog.testing import capture_logs

from repoach.cli import review_cmds
from repoach.forge import ARCHIVE_MARKER, Comment, Diff, PullRequest
from repoach.forge.github import GhResult
from repoach.project import resolve as project_resolve
from repoach.project.config import ConfigError, ProjectConfig, parse_project_config
from repoach.review import base_config, coder_findings, coder_loop
from repoach.review.base_config import trusted_base_config, trusted_bot_username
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
from repoach.review.orchestrator import ReviewTeamOrchestrator, team_outcome_to_dict
from repoach.review.refuter import JudgingReport
from repoach.review.report import archive_json
from repoach.review.reviewer import BotRole, ReviewVerdict
from repoach.review.round_budget import (
    ARCHIVE_HEADS_MAX,
    DEFAULT_MAX_ROUNDS,
    ForeignArchiveError,
    archive_heads,
    assess_round_budget,
    fetch_reviewed_heads,
    read_max_rounds,
    read_round_budget,
)
from tests.unit.test_review_team import _BOT, _outcome, _StubGitHubForge, _StubReviewer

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


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "core.hooksPath=/dev/null",
            *args,
        ],
        check=True,
        capture_output=True,
    )


def _based_repo(root: Path, *, base: str | None, head: str) -> Path:
    """A repository whose ``develop`` holds ``base`` and whose checked-out PR branch holds ``head``.

    ``base`` None means the base has no ``repoach.toml`` at all.
    """
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "develop")
    (root / "README").write_text("base\n", encoding="utf-8")
    if base is not None:
        (root / "repoach.toml").write_text(base, encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "base")
    _git(root, "checkout", "-q", "-b", "feat/x")
    (root / "repoach.toml").write_text(head, encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "--allow-empty", "-m", "head")
    return root


def _archive_comment(heads: list[str], *, author: str = _BOT, cid: int = 1) -> dict:
    """The bot's archive comment; id 1 is the id the stubbed forge's archive writes return."""
    payload = {"pr_number": _PR, "round_budget": {"reviewed_heads": heads}}
    body = (
        f"{ARCHIVE_MARKER}\n# Review\n\n### Repoach review archive\n\n"
        f"<details>\n<summary>Full TeamOutcome (JSON)</summary>\n\n"
        f"```json\n{archive_json(payload)}\n```\n\n</details>\n"
    )
    return {"id": cid, "body": body, "user": {"login": author}}


class _BudgetForge(_StubGitHubForge):
    """The stubbed GitHub forge on a PR against ``develop``, with conversation comments.

    ``comments`` are the PR's issue comments as the API lists them;
    ``listing_fails`` makes that listing answer HTTP 502. ``bot_login``
    is the identity the forge was built with (in CI, the PR checkout's
    ``[review].bot_username``). ``archive_fails`` makes every archive
    write answer HTTP 502; with ``persist``, an accepted write lands in
    ``comments`` as the token's account (``github-actions[bot]``) posts
    it, whatever ``bot_login`` says. ``pr_view_fails`` makes reading the
    pull request answer HTTP 502, so the review never learns its base.
    """

    def __init__(
        self,
        *,
        comments: list[dict] | None = None,
        listing_fails: bool = False,
        bot_login: str = _BOT,
        archive_fails: bool = False,
        persist: bool = False,
        pr_view_fails: bool = False,
    ) -> None:
        super().__init__()
        self._bot_login = bot_login
        self.issue_comments = comments or []
        self.listing_fails = listing_fails
        self.archive_fails = archive_fails
        self.persist = persist
        self.pr_view_fails = pr_view_fails

    def _post_or_patch(self, pr_number: int, body: str, existing: int | None) -> GhResult:
        if self.archive_fails:
            return GhResult(1, "", "HTTP 502: Bad Gateway", argv=["gh", "api"])
        result = super()._post_or_patch(pr_number, body, existing)
        if self.persist:
            kept = existing or 1
            self.issue_comments = [c for c in self.issue_comments if c.get("id") != kept]
            self.issue_comments.append({"id": kept, "body": body, "user": {"login": _BOT}})
        return result

    def _run(self, args: list[str], *, input_data: str | None = None) -> GhResult:
        if args[:2] == ["pr", "view"]:
            if self.pr_view_fails:
                return GhResult(1, "", "HTTP 502: Bad Gateway", argv=args)
            payload = {"headRefName": "feat/x", "baseRefName": "develop", "state": "OPEN"}
            return GhResult(0, json.dumps(payload), "", argv=args)
        if args[:3] == ["api", "--paginate", "--slurp"] and args[3].endswith(
            f"/issues/{_PR}/comments"
        ):
            if self.listing_fails:
                return GhResult(1, "", "HTTP 502: Bad Gateway", argv=args)
            return GhResult(0, json.dumps([self.issue_comments]), "", argv=args)
        return super()._run(args, input_data=input_data)


class _CommentsForge:
    """A forge that lists conversation comments and trusts whoever it was built with.

    Its own marker trust (``find_marked_comment``, ``is_trusted_author``)
    follows ``bot_username``, as a forge built from the PR's checkout
    does; the budget must not rely on it.
    """

    name = "github"

    def __init__(self, comments: list[Comment], *, bot_username: str = "x") -> None:
        self._comments = comments
        self.bot_username = bot_username

    def conversation_comments(self, number: int) -> list[Comment]:
        return list(self._comments)

    def find_marked_comment(self, number: int, marker: str) -> Comment | None:
        return next((c for c in self._comments if c.author == self.bot_username), None)

    def is_trusted_author(self, comment: Comment) -> bool:
        return comment.author == self.bot_username


@pytest.fixture(autouse=True)
def _no_bot_login_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """The operator's environment layer of the bot identity is unset unless a test sets it."""
    monkeypatch.delenv("REPOACH_REVIEW_BOT_LOGIN", raising=False)
    monkeypatch.delenv("REVIEW_BOT_LOGIN", raising=False)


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
    opening = assess_round_budget(
        [], head_sha=_sha(1), max_rounds=1, blocking=True, bot_username=_BOT
    )
    first_fix = assess_round_budget(
        [_sha(1)], head_sha=_sha(2), max_rounds=1, blocking=True, bot_username=_BOT
    )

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
    parsed = parse_project_config("[review]\nmax_rounds = 100\n", tmp_path / "repoach.toml")
    assert parsed.review.max_rounds == 100


@pytest.mark.parametrize("value", ["0", "-1", "101", "true", '"4"', "2.5"])
def test_max_rounds_refuses(tmp_path: Path, value: str) -> None:
    with pytest.raises(ConfigError) as exc:
        parse_project_config(f"[review]\nmax_rounds = {value}\n", tmp_path / "repoach.toml")
    assert exc.value.key == "review.max_rounds"


def test_approved_head_is_not_exhausted() -> None:
    budget = assess_round_budget(
        [_sha(n) for n in range(1, 6)],
        head_sha=_sha(6),
        max_rounds=4,
        blocking=False,
        bot_username=_BOT,
    )

    assert budget.spent is True
    assert budget.exhausted is False
    assert budget.lines() == ["round budget: 5 of 4 fix rounds used ([review].max_rounds)"]


def test_archive_heads_are_bounded() -> None:
    heads = [_sha(n) for n in range(1, 151)]

    budget = assess_round_budget(heads, head_sha=_sha(151), max_rounds=100, blocking=True)
    again = assess_round_budget(
        budget.reviewed_heads, head_sha=_sha(152), max_rounds=100, blocking=True
    )

    assert ARCHIVE_HEADS_MAX == 101
    assert budget.rounds_used == 150
    assert len(budget.reviewed_heads) == ARCHIVE_HEADS_MAX
    assert budget.reviewed_heads[-1] == _sha(151)
    assert budget.reviewed_heads[0] == _sha(51)
    assert again.rounds_used == 101
    assert again.spent is True


def test_unreadable_ledger_is_an_unknown_budget(tmp_path: Path) -> None:
    db = tmp_path / "f.db"
    db.mkdir()

    budget = read_round_budget(
        db,
        _PR,
        head_sha=_sha(1),
        forge=_BudgetForge(),
        root=tmp_path,
        base=None,
        blocking=True,
    )

    assert budget.rounds_used is None
    assert budget.max_rounds == DEFAULT_MAX_ROUNDS
    assert budget.spent is True
    assert budget.exhausted is False
    assert budget.lines()[0].startswith("round budget: unknown (")


def test_max_rounds_is_read_at_the_base(tmp_path: Path) -> None:
    repo = _based_repo(
        tmp_path / "repo", base="[review]\nmax_rounds = 2\n", head="[review]\nmax_rounds = 99\n"
    )

    budget = read_round_budget(
        tmp_path / "f.db",
        _PR,
        head_sha=_sha(1),
        forge=_BudgetForge(),
        root=repo,
        base="develop",
        blocking=True,
    )

    assert read_max_rounds(repo, "develop") == 2
    assert read_max_rounds(repo, "HEAD") == 99
    assert budget.max_rounds == 2


@pytest.mark.parametrize(
    ("base_body", "base"),
    [
        (None, "develop"),
        ("[review]\nmax_rounds = 0\n", "develop"),
        ("not = [valid", "develop"),
        ("[review]\nmax_rounds = 2\n", None),
        ("[review]\nmax_rounds = 2\n", "no-such-branch"),
    ],
)
def test_base_without_config_is_the_default(
    tmp_path: Path, base_body: str | None, base: str | None
) -> None:
    repo = _based_repo(tmp_path / "repo", base=base_body, head="[review]\nmax_rounds = 99\n")

    assert read_max_rounds(repo, base) == DEFAULT_MAX_ROUNDS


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


def _repo(tmp_path: Path, max_rounds: int | None) -> Path:
    """The PR's checkout: its own ``repoach.toml`` says 99, the base says ``max_rounds``."""
    base = None if max_rounds is None else f"[review]\nmax_rounds = {max_rounds}\n"
    return _based_repo(tmp_path / "repo", base=base, head="[review]\nmax_rounds = 99\n")


def _orchestrator(
    db: Path,
    head: str,
    repo: Path,
    *,
    forge: _BudgetForge | None = None,
    post: bool = True,
    force: bool = False,
) -> ReviewTeamOrchestrator:
    return ReviewTeamOrchestrator(
        forge=forge or _BudgetForge(),
        db_path=db,
        post_to_github=post,
        head_sha=head,
        repo_root=repo,
        config_root=repo,
        force=force,
    )


def test_review_fires_once_when_exhausted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fired = _review_team(monkeypatch)
    db = tmp_path / "review.db"
    _store_run(db, _sha(1))
    _store_run(db, _sha(2))
    _open_blocker(db, _sha(3))

    team = _orchestrator(db, _sha(3), _repo(tmp_path, 2)).review_pr(pr_number=_PR)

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
    repo = _repo(tmp_path, 2)
    _orchestrator(db, _sha(3), repo).review_pr(pr_number=_PR)

    replayed = _orchestrator(db, _sha(3), repo).review_pr(pr_number=_PR)

    assert replayed.cached is True
    assert len(_budget_dossiers(fired)) == 1
    assert replayed.round_budget is not None
    assert replayed.round_budget.rounds_used == 2
    assert replayed.round_budget.max_rounds == 2
    assert replayed.round_budget.exhausted is True


def test_review_within_budget_fires_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fired = _review_team(monkeypatch)
    db = tmp_path / "review.db"
    _store_run(db, _sha(1))
    _open_blocker(db, _sha(2))

    team = _orchestrator(db, _sha(2), _repo(tmp_path, None)).review_pr(pr_number=_PR)

    assert _budget_dossiers(fired) == []
    assert team.round_budget is not None
    assert team.round_budget.rounds_used == 1
    assert team.round_budget.max_rounds == DEFAULT_MAX_ROUNDS


def test_read_failure_publishes_the_type_never_the_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _review_team(monkeypatch)
    db = tmp_path / "review.db"
    _open_blocker(db, _sha(2))
    secret = f"unable to open database file {tmp_path}/runner/ledger.db"

    def _locked(*_args: object) -> list[str]:
        raise OperationalError("SELECT head_sha", {}, sqlite3.OperationalError(secret))

    monkeypatch.setattr("repoach.review.round_budget.fetch_reviewed_heads", _locked)
    forge = _BudgetForge()
    forge.name = "gitlab"

    with capture_logs() as logs:
        team = _orchestrator(db, _sha(2), _repo(tmp_path, 2), forge=forge).review_pr(pr_number=_PR)

    assert team.round_budget is not None
    assert team.round_budget.error == "ledger: OperationalError: the ledger could not be read"
    published = json.dumps(team_outcome_to_dict(team)["round_budget"])
    assert "OperationalError" in published
    bodies = [call["body"] for call in forge.archive_calls]
    assert bodies
    for text in [published, *bodies, *team.round_budget.lines()]:
        assert "unable to open database file" not in text
        assert "runner/ledger.db" not in text
        assert "SELECT head_sha" not in text
    assert all("## Round budget" in body and "OperationalError" in body for body in bodies)
    logged = [entry for entry in logs if entry["event"] == "round_budget.ledger_unreadable"]
    assert logged
    assert all(secret in e["message"] and "SELECT head_sha" in e["message"] for e in logged)


def test_archive_failure_publishes_the_type_never_the_message(tmp_path: Path) -> None:
    budget = read_round_budget(
        tmp_path / "f.db",
        _PR,
        head_sha=_sha(1),
        forge=_BudgetForge(listing_fails=True),
        root=_repo(tmp_path, 2),
        base="develop",
        blocking=True,
    )

    assert budget.error == "archive: ForgeError: the archive comment could not be counted"


def test_archive_names_the_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _review_team(monkeypatch)
    db = tmp_path / "review.db"
    _store_run(db, _sha(1))
    _store_run(db, _sha(2))
    _open_blocker(db, _sha(3))
    forge = _BudgetForge()

    _orchestrator(db, _sha(3), _repo(tmp_path, 2), forge=forge).review_pr(pr_number=_PR)

    bodies = [call["body"] for call in forge.archive_calls]
    assert any("## Round budget" in body for body in bodies)
    assert any(
        "round budget exhausted: 2 of 2 fix rounds used ([review].max_rounds = 2)" in body
        for body in bodies
    )
    assert any('"round_budget"' in body for body in bodies)


def test_archive_heads_count_with_an_empty_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fired = _review_team(monkeypatch)
    db = tmp_path / "review.db"
    _open_blocker(db, _sha(3))
    forge = _BudgetForge(comments=[_archive_comment([_sha(1), _sha(2)])])

    team = _orchestrator(db, _sha(3), _repo(tmp_path, 2), forge=forge).review_pr(pr_number=_PR)

    assert team.round_budget is not None
    assert team.round_budget.rounds_used == 2
    assert team.round_budget.exhausted is True
    assert [d["head_sha"] for d in _budget_dossiers(fired)] == [_sha(3)]
    written = [call["body"] for call in forge.archive_calls]
    assert written
    assert all(_sha(1) in body and _sha(2) in body and _sha(3) in body for body in written)


def test_archive_by_another_author_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fired = _review_team(monkeypatch)
    db = tmp_path / "review.db"
    _open_blocker(db, _sha(3))
    forged = _archive_comment([_sha(1), _sha(2)], author="mallory", cid=400)
    forge = _BudgetForge(comments=[forged])

    repo = _repo(tmp_path, 2)

    team = _orchestrator(db, _sha(3), repo, forge=forge).review_pr(pr_number=_PR)
    budget = read_round_budget(
        tmp_path / "empty.db",
        _PR,
        head_sha=_sha(3),
        forge=forge,
        root=repo,
        base="develop",
        blocking=True,
    )

    third_party = _CommentsForge(
        [Comment(id=1, author="mallory", body=_archive_comment([_sha(1)])["body"])],
        bot_username="x",
    )
    own = _CommentsForge([Comment(id=1, author=_BOT, body=_archive_comment([_sha(1)])["body"])])

    assert team.round_budget is not None
    assert team.round_budget.rounds_used == 0
    assert _budget_dossiers(fired) == []
    assert budget.rounds_used == 0
    assert budget.archive_read is True
    assert archive_heads(third_party, _PR, bot_username=_BOT) == []
    assert archive_heads(own, _PR, bot_username=_BOT) == [_sha(1)]
    assert archive_heads(own, _PR, bot_username="") == []


def test_unread_archive_is_not_rewritten(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _review_team(monkeypatch)
    db = tmp_path / "review.db"
    _store_run(db, _sha(1))
    _open_blocker(db, _sha(2))
    forge = _BudgetForge(listing_fails=True)

    budget = read_round_budget(
        db, _PR, head_sha=_sha(2), forge=forge, root=tmp_path, base=None, blocking=True
    )
    orch = _orchestrator(db, _sha(2), _repo(tmp_path, 2), forge=forge)
    team = orch.review_pr(pr_number=_PR)
    assert team.round_budget is not None
    unread = team.round_budget
    forge.listing_fails = False
    orch._upsert_archive_comment(team)
    skipped = list(forge.archive_calls)
    team.round_budget = unread.model_copy(update={"archive_read": True})
    orch._upsert_archive_comment(team)

    assert budget.archive_read is False
    assert budget.rounds_used is None
    assert budget.spent is True
    assert unread.archive_read is False
    assert skipped == []
    assert len(forge.archive_calls) == 1


def test_unstored_run_fires_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fired = _review_team(monkeypatch)
    db = tmp_path / "review.db"
    _store_run(db, _sha(1))
    _store_run(db, _sha(2))
    _open_blocker(db, _sha(3))
    repo = _repo(tmp_path, 2)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TRIGGER refuse_runs BEFORE INSERT ON pr_review_runs "
            "BEGIN SELECT RAISE(ABORT, 'disk full'); END"
        )

    unstored = _orchestrator(db, _sha(3), repo).review_pr(pr_number=_PR)
    assert _budget_dossiers(fired) == []
    assert unstored.round_budget is not None
    assert unstored.round_budget.rounds_used == 1
    assert _sha(3) not in unstored.round_budget.reviewed_heads

    with sqlite3.connect(db) as conn:
        conn.execute("DROP TRIGGER refuse_runs")
    _orchestrator(db, _sha(3), repo).review_pr(pr_number=_PR)
    _orchestrator(db, _sha(3), repo).review_pr(pr_number=_PR)

    assert [d["head_sha"] for d in _budget_dossiers(fired)] == [_sha(3)]


def test_new_blocking_head_fires_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fired = _review_team(monkeypatch)
    db = tmp_path / "review.db"
    _store_run(db, _sha(1))
    _open_blocker(db, _sha(2))
    repo = _repo(tmp_path, 1)

    _orchestrator(db, _sha(2), repo).review_pr(pr_number=_PR)
    _open_blocker(db, _sha(3))
    _orchestrator(db, _sha(3), repo).review_pr(pr_number=_PR)

    dossiers = _budget_dossiers(fired)
    assert [d["head_sha"] for d in dossiers] == [_sha(2), _sha(3)]
    assert [d["rounds_used"] for d in dossiers] == [1, 2]


def test_dry_run_fires_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fired = _review_team(monkeypatch)
    db = tmp_path / "review.db"
    _store_run(db, _sha(1))
    _store_run(db, _sha(2))
    _open_blocker(db, _sha(3))
    forge = _BudgetForge()

    team = _orchestrator(db, _sha(3), _repo(tmp_path, 2), forge=forge, post=False).review_pr(
        pr_number=_PR
    )

    assert team.round_budget is not None
    assert team.round_budget.exhausted is True
    assert fired == []
    assert forge.archive_calls == []


_PR_DISARMS = '[review]\nmax_rounds = 99\nbot_username = "x"\n'
"""The PR's own ``repoach.toml``: it renames the bot and raises the budget."""


def _base_with_bot(max_rounds: int) -> str:
    return f'[review]\nmax_rounds = {max_rounds}\nbot_username = "{_BOT}"\n'


def test_bot_identity_is_read_at_the_base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _based_repo(
        tmp_path / "repo",
        base='[review]\nmax_rounds = 2\nbot_username = "base-bot"\n',
        head=_PR_DISARMS,
    )
    bare = _based_repo(tmp_path / "bare", base=None, head=_PR_DISARMS)

    at_base = trusted_base_config(repo, "develop")
    no_file = trusted_base_config(bare, "develop")
    no_base = trusted_base_config(repo, None)

    assert at_base.from_base is True
    assert at_base.config.review.max_rounds == 2
    assert trusted_bot_username(at_base, forge_name="github", root=repo) == "base-bot"
    assert no_file.from_base is False
    assert no_file.reason
    assert trusted_bot_username(no_file, forge_name="github", root=bare) == _BOT
    assert trusted_bot_username(no_file, forge_name="gitlab", root=bare) == ""
    assert no_base.from_base is False
    assert no_base.config.review.max_rounds == DEFAULT_MAX_ROUNDS
    monkeypatch.setenv("REPOACH_REVIEW_BOT_LOGIN", "operator-bot")
    assert trusted_bot_username(at_base, forge_name="github", root=repo) == "operator-bot"


def test_unknown_forge_name_trusts_nobody(tmp_path: Path) -> None:
    bare = _based_repo(tmp_path / "bare", base=None, head=_PR_DISARMS)
    no_file = trusted_base_config(bare, "develop")

    with capture_logs() as logs:
        github = trusted_bot_username(no_file, forge_name="github", root=bare)
        gitlab = trusted_bot_username(no_file, forge_name="gitlab", root=bare)
        unknown = trusted_bot_username(no_file, forge_name="local", root=bare)

    assert github == _BOT
    assert gitlab == ""
    assert unknown == ""
    [entry] = [log for log in logs if log["event"] == "base_config.unknown_forge"]
    assert entry["forge"] == "local"
    assert entry["log_level"] == "warning"


@pytest.mark.parametrize(
    ("toml", "env", "forge_name", "expected"),
    [
        ('[review]\nbot_username = "file-bot"\n', "operator-bot", "github", "operator-bot"),
        ('[review]\nbot_username = "file-bot"\n', None, "github", "file-bot"),
        ("[review]\nmax_rounds = 2\n", None, "github", _BOT),
        ("[review]\nmax_rounds = 2\n", None, "gitlab", ""),
        ("[review]\nmax_rounds = 2\n", None, "local", ""),
    ],
    ids=["env", "file", "github-default", "gitlab-default", "unknown-forge"],
)
def test_both_bot_identity_callers_share_the_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    toml: str,
    env: str | None,
    forge_name: str,
    expected: str,
) -> None:
    repo = _based_repo(tmp_path / "repo", base=toml, head=toml)
    if env is not None:
        monkeypatch.setenv("REPOACH_REVIEW_BOT_LOGIN", env)
    real = project_resolve.bot_username_precedence
    answers: list[str] = []

    def recording(*args: object, **kwargs: object) -> str:
        answers.append(real(*args, **kwargs))
        return answers[-1]

    monkeypatch.setattr(project_resolve, "bot_username_precedence", recording)
    monkeypatch.setattr(base_config, "bot_username_precedence", recording)

    trusted_login = trusted_bot_username(
        trusted_base_config(repo, "develop"), forge_name=forge_name, root=repo
    )
    resolved_login = project_resolve.effective_bot_username(
        project_resolve.resolve_project_config(repo), forge_name
    )

    assert (trusted_login, resolved_login) == (expected, expected)
    assert answers == [expected, expected]


def test_pr_config_cannot_disarm_the_review_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fired = _review_team(monkeypatch)
    db = tmp_path / "review.db"
    _open_blocker(db, _sha(3))
    repo = _based_repo(tmp_path / "repo", base=_base_with_bot(2), head=_PR_DISARMS)
    forge = _BudgetForge(comments=[_archive_comment([_sha(1), _sha(2)])], bot_login="x")

    team = _orchestrator(db, _sha(3), repo, forge=forge).review_pr(pr_number=_PR)

    assert forge.bot_username == "x"
    assert team.round_budget is not None
    assert team.round_budget.max_rounds == 2
    assert team.round_budget.rounds_used == 2
    assert team.round_budget.exhausted is True
    assert [d["head_sha"] for d in _budget_dossiers(fired)] == [_sha(3)]
    assert team.round_budget.bot_username == _BOT


def test_failed_archive_publish_defers_the_dossier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fired = _review_team(monkeypatch)
    repo = _repo(tmp_path, 2)
    forge = _BudgetForge(
        comments=[_archive_comment([_sha(1), _sha(2)])], archive_fails=True, persist=True
    )
    first = tmp_path / "first.db"
    _open_blocker(first, _sha(3))

    failed = _orchestrator(first, _sha(3), repo, forge=forge).review_pr(pr_number=_PR)
    assert failed.round_budget is not None
    assert failed.round_budget.exhausted is True
    assert _budget_dossiers(fired) == []

    forge.archive_fails = False
    _orchestrator(first, _sha(3), repo, forge=forge, force=True).review_pr(pr_number=_PR)
    assert [d["head_sha"] for d in _budget_dossiers(fired)] == [_sha(3)]

    retry = tmp_path / "retry.db"
    _open_blocker(retry, _sha(3))
    again = _orchestrator(retry, _sha(3), repo, forge=forge).review_pr(pr_number=_PR)

    assert again.round_budget is not None
    assert again.round_budget.exhausted is True
    assert again.round_budget.head_archived is True
    assert [d["head_sha"] for d in _budget_dossiers(fired)] == [_sha(3)]


def test_unknown_bot_identity_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _review_team(monkeypatch)
    db = tmp_path / "review.db"
    _store_run(db, _sha(1))
    _open_blocker(db, _sha(2))
    forge = _BudgetForge(comments=[_archive_comment([_sha(7), _sha(8), _sha(9)])])
    forge.name = "gitlab"
    notice = (
        "round budget: counted from the ledger alone: no bot identity to trust the "
        "archive with (set [review].bot_username in repoach.toml on the base branch)"
    )

    team = _orchestrator(db, _sha(2), _repo(tmp_path, None), forge=forge).review_pr(pr_number=_PR)

    assert team.round_budget is not None
    budget = team.round_budget
    assert budget.bot_username == ""
    assert budget.rounds_used == 1
    assert budget.exhausted is False
    assert budget.as_json()["source"] == "ledger"
    assert budget.as_json()["bot_username"] == ""
    assert notice in budget.lines()
    bodies = [call["body"] for call in forge.archive_calls]
    assert bodies
    assert all("## Round budget" in body and notice in body for body in bodies)


_BASE_NAMES_ITS_BOT = '[review]\nmax_rounds = 2\nbot_username = "repoach-bot"\n'
"""A base that names its own bot, as D9 tells GitLab projects to."""


def test_unknown_base_is_an_unknown_count(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fired = _review_team(monkeypatch)
    db = tmp_path / "review.db"
    _open_blocker(db, _sha(3))
    repo = _based_repo(tmp_path / "repo", base=_BASE_NAMES_ITS_BOT, head=_PR_DISARMS)
    forge = _BudgetForge(
        comments=[_archive_comment([_sha(1), _sha(2)], author="repoach-bot")],
        bot_login="repoach-bot",
        pr_view_fails=True,
    )

    team = _orchestrator(db, _sha(3), repo, forge=forge).review_pr(pr_number=_PR)
    coder_side = read_round_budget(
        db, _PR, head_sha=_sha(3), forge=forge, root=repo, base="no-such-branch", blocking=True
    )
    unparsable = _based_repo(tmp_path / "bad", base="not = [valid", head=_PR_DISARMS)
    bare = _based_repo(tmp_path / "bare", base=None, head=_PR_DISARMS)

    assert team.round_budget is not None
    budget = team.round_budget
    assert budget.rounds_used is None
    assert budget.archive_read is False
    assert budget.spent is True
    assert budget.exhausted is False
    assert budget.lines()[0].startswith("round budget: unknown (base: ")
    assert str(budget.as_json()["error"]).startswith("base: ")
    assert forge.archive_calls == []
    assert _budget_dossiers(fired) == []
    assert coder_side.rounds_used is None
    assert coder_side.spent is True
    assert coder_side.archive_read is False
    assert trusted_base_config(repo, None).known is False
    assert trusted_base_config(repo, "no-such-branch").known is False
    assert trusted_base_config(unparsable, "develop").known is False
    assert trusted_base_config(bare, "develop").known is True
    assert trusted_base_config(repo, "develop").known is True


def test_foreign_archive_blocks_the_rewrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fired = _review_team(monkeypatch)
    db = tmp_path / "review.db"
    _open_blocker(db, _sha(3))
    repo = _based_repo(tmp_path / "repo", base=_base_with_bot(2), head=_PR_DISARMS)
    forge = _BudgetForge(
        comments=[_archive_comment([_sha(1), _sha(2)], author="other-bot")],
        bot_login="other-bot",
    )
    forge_trusts_it = _CommentsForge(
        [Comment(id=1, author="merge-identity", body=_archive_comment([_sha(1)])["body"])],
        bot_username="merge-identity",
    )

    team = _orchestrator(db, _sha(3), repo, forge=forge).review_pr(pr_number=_PR)

    assert team.round_budget is not None
    assert team.round_budget.rounds_used is None
    assert team.round_budget.archive_read is False
    assert "ForeignArchiveError" in team.round_budget.error
    assert forge.archive_calls == []
    assert _budget_dossiers(fired) == []
    with pytest.raises(ForeignArchiveError):
        archive_heads(forge_trusts_it, _PR, bot_username=_BOT)


@pytest.mark.parametrize("forge_name", ["github", "gitlab"])
def test_base_bot_identity_counts_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, forge_name: str
) -> None:
    fired = _review_team(monkeypatch)
    db = tmp_path / "review.db"
    _open_blocker(db, _sha(3))
    repo = _based_repo(tmp_path / "repo", base=_BASE_NAMES_ITS_BOT, head=_PR_DISARMS)
    forge = _BudgetForge(
        comments=[_archive_comment([_sha(1), _sha(2)], author="repoach-bot")],
        bot_login="repoach-bot",
    )
    forge.name = forge_name

    team = _orchestrator(db, _sha(3), repo, forge=forge).review_pr(pr_number=_PR)

    assert team.round_budget is not None
    budget = team.round_budget
    assert budget.bot_username == "repoach-bot"
    assert budget.source == "archive+ledger"
    assert budget.max_rounds == 2
    assert budget.rounds_used == 2
    assert budget.exhausted is True
    assert [d["head_sha"] for d in _budget_dossiers(fired)] == [_sha(3)]
    assert forge.archive_calls
    assert all(_sha(1) in call["body"] for call in forge.archive_calls)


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
        number=_PR,
        base_ref="develop",
        head_ref="feat/x",
        state="open",
        head_sha=head,
        is_cross_repository=False,
    )
    forge.diff.return_value = Diff(text="diff")
    forge.find_marked_comment.return_value = None
    forge.conversation_comments.return_value = []
    return forge


def _coder_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    db: Path,
    repo: Path,
    head: str,
    forge: MagicMock | None = None,
) -> tuple[CoderFindingsResult, MagicMock]:
    monkeypatch.setattr(coder_loop, "fetch_ci_status", lambda *a, **k: (coder_loop.CI_GREEN, []))
    monkeypatch.setattr(coder_findings, "get_settings", lambda: _settings(db))
    coder = MagicMock()
    res = run_coder_fix_from_findings(
        _PR, forge=forge or _forge_at(head), repo_root=repo, coder=coder, db_path=db
    )
    return res, coder


def test_pr_config_cannot_disarm_the_coder_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "f.db"
    _open_blocker(db, _sha(4))
    repo = _based_repo(tmp_path / "repo", base=_base_with_bot(3), head=_PR_DISARMS)
    archive = _archive_comment([_sha(1), _sha(2), _sha(3)])
    forge = _forge_at(_sha(4))
    forge.bot_username = "x"
    forge.is_trusted_author.side_effect = lambda comment: comment.author == "x"
    forge.conversation_comments.return_value = [
        Comment(id=archive["id"], author=_BOT, body=archive["body"])
    ]

    res, coder = _coder_run(tmp_path, monkeypatch, db=db, repo=repo, head=_sha(4), forge=forge)

    coder.respond_to_findings.assert_not_called()
    assert res.pushed is False
    assert res.round_budget_exhausted is True
    assert res.no_op_reason is not None
    assert "3 of 3 fix rounds used ([review].max_rounds = 3)" in res.no_op_reason


def test_coder_refuses_when_spent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "f.db"
    for n in range(1, 5):
        _store_run(db, _sha(n))
    _open_blocker(db, _sha(4))
    repo = _based_repo(
        tmp_path / "repo", base="[review]\nmax_rounds = 3\n", head="[review]\nmax_rounds = 3\n"
    )

    res, coder = _coder_run(tmp_path, monkeypatch, db=db, repo=repo, head=_sha(4))

    coder.respond_to_findings.assert_not_called()
    assert res.pushed is False
    assert res.round_budget_exhausted is True
    assert res.stuck is False
    assert res.no_op_reason == (
        "round budget exhausted: 3 of 3 fix rounds used ([review].max_rounds = 3); "
        "the Coder will not push again; a human decides the next step"
    )
    assert len(fetch_findings(db, _PR, status=FindingStatus.OPEN)) == 1


def test_coder_reads_max_rounds_at_the_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "f.db"
    for n in range(1, 5):
        _store_run(db, _sha(n))
    _open_blocker(db, _sha(4))
    repo = _based_repo(
        tmp_path / "repo", base="[review]\nmax_rounds = 3\n", head="[review]\nmax_rounds = 99\n"
    )

    res, coder = _coder_run(tmp_path, monkeypatch, db=db, repo=repo, head=_sha(4))

    coder.respond_to_findings.assert_not_called()
    assert res.round_budget_exhausted is True
    assert res.no_op_reason is not None
    assert "3 of 3 fix rounds used ([review].max_rounds = 3)" in res.no_op_reason


@pytest.mark.usefixtures("base_resolves")
def test_coder_refuses_when_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "f.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE pr_review_runs (id INTEGER PRIMARY KEY, pr_number INTEGER)")
    _open_blocker(db, _sha(1))
    repo = tmp_path / "repo"
    repo.mkdir()

    res, coder = _coder_run(tmp_path, monkeypatch, db=db, repo=repo, head=_sha(1))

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
