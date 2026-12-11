"""SP-APPROVED-SPEC-WITHOUT-PLAN-GRADES-ITS-ACS G7 — an undeclared PR is graded by ownership.

A PR that declares no spec (no ``--spec``, no ``Spec:`` line, a branch
that names none) used to be ``not_applicable`` on coverage, so not
declaring a spec escaped it. It is now graded against every governed
spec owning a path of its diff, ownership read at the base; changed
code no spec owns is reported, never refused.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

import repoach.core.config as core_config
from repoach.cli.review_cmds import review_app
from repoach.forge import Diff, ForgeWriteBarrier, PullRequest
from repoach.project.spec_source import resolve_spec
from repoach.review.auto_merge import CIGateOutcome, GateEvaluation, decide_at_head
from repoach.review.findings import init_findings_schema, record_review_integrity
from repoach.review.merge_gate import ForkContext, compute_merge_decision, summarise_ledger_facts
from repoach.review.orchestrator import ReviewTeamOrchestrator, TeamOutcome
from repoach.review.plan import ActionPlan, PlanStep, render_plan_markdown
from repoach.review.reviewer import BotRole, ReviewerOutcome, ReviewVerdict
from repoach.review.spec_gate import (
    SPEC_COVERAGE_RULE_VERSION,
    SpecCoverage,
    fetch_spec_coverage,
    record_spec_coverages,
)
from repoach.review.spec_grading import (
    OWNERSHIP_UNRESOLVED,
    coverage_rows_at_head,
    readable_base,
    refresh_stale_coverage,
    specs_owning,
)
from tests.forge_fakes import no_open_threads

_SPEC_PATH = "docs/specs/2026-10-26_SP-A_owner.md"
_OWNED = "src/a.py"
_UNOWNED = "src/z.py"
_SELECTOR = "tests/a.py::test_a"
_BRANCH = "fix/tidy-things"
_BODY = "Tidies a few things.\n"


@pytest.fixture(autouse=True)
def _clean_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("REPOACH_DB_PATH", "REPOACH_FORGE", "REPOACH_PROVIDER"):
        monkeypatch.delenv(name, raising=False)
    core_config._settings = None


def _spec(owns: str) -> str:
    return (
        "---\n"
        "id: SP-A\n"
        "title: Owner\n"
        "version: 0.1\n"
        "status: approved\n"
        "owns:\n"
        f"  code: [{owns}]\n"
        "  resources: []\n"
        "depends_on: []\n"
        "---\n\n"
        "# Owner\n\n"
        "## Acceptance Criteria\n\n"
        f"- [ ] AC1: `pytest -q {_SELECTOR}` -> green.\n\n"
        "## Open Questions\n\nNone.\n"
    )


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _repo(tmp_path: Path, head: dict[str, str]) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "docs/specs").mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "develop")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Test Runner")
    (repo / _SPEC_PATH).write_text(_spec(_OWNED), encoding="utf-8")
    (repo / _OWNED).write_text("A = 1\n", encoding="utf-8")
    (repo / _UNOWNED).write_text("Z = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "checkout", "-q", "-b", _BRANCH)
    for path, content in head.items():
        (repo / path).write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "head")
    return repo, _git(repo, "rev-parse", "HEAD")


def _review(repo: Path, head: str, changed: list[str], body: str = _BODY) -> TeamOutcome:
    forge = MagicMock()
    forge.diff.return_value = Diff(
        text="".join(f"diff --git a/{p} b/{p}\n" for p in changed), files=changed
    )
    forge.pull_request.return_value = PullRequest(
        number=9, head_ref=_BRANCH, base_ref="develop", body=body
    )
    forge.head_sha.return_value = head
    forge.comments.return_value = []
    forge.barrier = ForgeWriteBarrier()
    orch = ReviewTeamOrchestrator(
        forge=forge,
        db_path=repo.parent / "review.db",
        post_to_github=False,
        repo_root=repo,
        head_sha=head,
    )
    with (
        patch("repoach.review.reviewer.AgentLoop", return_value=MagicMock()),
        patch(
            "repoach.review.reviewer.Architect.review_diff",
            return_value=_approve(BotRole.ARCHITECT),
        ),
        patch(
            "repoach.review.reviewer.Sentinel.review_diff",
            return_value=_approve(BotRole.SENTINEL),
        ),
        patch("repoach.review.reviewer.Tester.review_diff", return_value=_approve(BotRole.TESTER)),
        patch("repoach.review.reviewer.Scribe.review_diff", return_value=_approve(BotRole.SCRIBE)),
    ):
        return orch.review_pr(9)


def _approve(role: BotRole) -> ReviewerOutcome:
    return ReviewerOutcome(
        role=role,
        verdict=ReviewVerdict.APPROVE,
        summary="ok",
        comments=[],
        model_used="stub",
        elapsed_s=0.0,
        tokens_used=0,
        raw_response="{}",
    )


def _decide(repo: Path, head: str) -> tuple[object, object]:
    _, facts, decision = decide_at_head(
        9,
        forge=MagicMock(),
        db=repo.parent / "review.db",
        ci_green=True,
        fork_context=ForkContext.SAME_REPO,
        repo_root=repo,
        head_sha=head,
        max_judged=0,
        head_tree=False,
        base_ref="develop",
    )
    return facts, decision


def test_undeclared_pr_touching_owned_code_is_refused_naming_the_selector(
    tmp_path: Path,
) -> None:
    repo, head = _repo(tmp_path, {_OWNED: "A = 2\n", _UNOWNED: "Z = 2\n"})
    declared = resolve_spec(flag=None, description=_BODY, branch=_BRANCH, root=repo)
    assert declared.spec_id is None

    team = _review(repo, head, [_OWNED, _UNOWNED])
    _, decision = _decide(repo, head)

    assert team.spec_source == "ownership"
    assert team.spec_covered is False
    assert "spec resolved by ownership: SP-A (1 paths)" in team.spec_report
    assert f"ungoverned paths: {_UNOWNED}" in team.spec_report
    assert team.spec_resolution == {
        "source": "ownership",
        "specs": ["SP-A"],
        "ungoverned": [_UNOWNED],
    }
    assert decision.merge is False
    assert f"SP-A: spec acceptance selectors not all present: {_SELECTOR} (AC1)" in (
        decision.reasons
    )


def test_undeclared_pr_touching_only_unowned_code_merges_with_the_ungoverned_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, head = _repo(tmp_path, {_UNOWNED: "Z = 2\n"})

    team = _review(repo, head, [_UNOWNED])
    facts, decision = _decide(repo, head)
    assert team.spec_covered is None
    assert team.spec_resolution["source"] == "none"
    assert f"ungoverned paths: {_UNOWNED}" in team.spec_report
    assert decision.merge is True, decision.reasons

    monkeypatch.chdir(repo)
    evaluation = GateEvaluation(
        head_sha=head,
        ci_gate=CIGateOutcome(green=True, outcome_tag="", reason=""),
        facts=facts,
        decision=decision,
        pull_request=PullRequest(number=9, head_ref=_BRANCH, base_ref="develop", body=_BODY),
        changed_files=[_UNOWNED],
    )
    with patch("repoach.cli.review_cmds.evaluate_merge_gate", return_value=evaluation):
        result = CliRunner().invoke(review_app, ["gate", "9"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["merge"] is True
    assert payload["spec_resolution"] == {
        "source": "none",
        "specs": [],
        "ungoverned": [_UNOWNED],
    }
    assert f"ungoverned paths: {_UNOWNED}" in result.stderr.splitlines()


def test_ownership_is_read_at_base(tmp_path: Path) -> None:
    repo, _ = _repo(tmp_path, {_OWNED: "A = 2\n", _SPEC_PATH: _spec("src/elsewhere.py")})

    grading = coverage_rows_at_head(
        repo, spec_id=None, base_ref="develop", changed_files=[_OWNED, _SPEC_PATH]
    )

    assert grading.source == "ownership"
    assert [row.spec_id for row in grading.rows] == ["SP-A"]
    assert grading.rows[0].resolution == "ownership"
    assert grading.rows[0].covered is False
    assert grading.ownership is not None
    assert grading.ownership.specs == {"SP-A": [_OWNED]}


def test_undeclared_pr_with_an_unreadable_base_is_refused(tmp_path: Path) -> None:
    repo, head = _repo(tmp_path, {_UNOWNED: "Z = 2\n"})

    grading = coverage_rows_at_head(
        repo, spec_id=None, base_ref="no-such-branch", changed_files=[_UNOWNED]
    )
    db = repo.parent / "unreadable.db"
    init_findings_schema(db)
    record_review_integrity(db, pr_number=9, head_sha=head, n_reviewers=4, n_unparsed=0)
    record_spec_coverages(db, pr_number=9, head_sha=head, coverages=grading.rows)
    decision = compute_merge_decision(
        no_open_threads(
            summarise_ledger_facts(
                db, pr_number=9, head_sha=head, fork_context=ForkContext.SAME_REPO
            )
        )
    )

    assert grading.source == "ownership"
    assert decision.merge is False
    assert decision.reasons == [
        "spec resolution by ownership not graded: base ref no-such-branch unavailable (fail closed)"
    ]


def test_a_grading_failure_records_a_refusing_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, head = _repo(tmp_path, {_OWNED: "A = 2\n"})

    def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError(
            "git show failed: fatal: https://x-access-token:ghs_abcdefghijklmnopqrstuvwxyz@github.com"
        )

    monkeypatch.setattr("repoach.review.orchestrator.coverage_rows_at_head", broken)
    team = _review(repo, head, [_OWNED])
    _, decision = _decide(repo, head)

    assert team.spec_covered is False
    assert decision.merge is False
    assert decision.reasons == [
        "spec coverage not graded: RuntimeError: git show failed: fatal: "
        "https://***@github.com (fail closed)"
    ]
    assert "ghs_" not in decision.reasons[0]


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []

    def warning(self, event: str, **fields: object) -> None:
        self.calls.append((event, fields))


def test_gate_logs_an_unreadable_diff_without_its_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from repoach.cli import review_cmds

    token = "ghs_" + "b2" * 12

    def unreadable() -> list[str]:
        raise RuntimeError(f"fatal: https://x-access-token:{token}@github.com/o/r")

    recorder = _Recorder()
    monkeypatch.setattr(review_cmds, "_log", recorder)
    evaluation = GateEvaluation(
        head_sha="abc",
        ci_gate=CIGateOutcome(green=True, outcome_tag="", reason=""),
        facts=MagicMock(),
        decision=MagicMock(),
        read_changed_files=unreadable,
    )

    assert review_cmds._gate_changed_files(evaluation) is None
    ((event, fields),) = recorder.calls
    assert event == "gate.diff_unread"
    assert token not in str(fields["error"])
    assert "https://***@github.com/o/r" in str(fields["error"])


def _owner_spec(spec_id: str, owns: str) -> str:
    return (
        "---\n"
        f"id: {spec_id}\n"
        f"title: {spec_id}\n"
        "version: 0.1\n"
        "status: approved\n"
        "owns:\n"
        f"  code: [{owns}]\n"
        "  resources: []\n"
        "depends_on: []\n"
        "---\n\n"
        f"# {spec_id}\n"
    )


def test_specs_owning_picks_the_longest_prefix_and_reports_ungoverned(tmp_path: Path) -> None:
    repo = tmp_path / "owners"
    (repo / "docs/specs").mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "develop")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Test Runner")
    specs = {
        "2026-10-27_SP-OUTER_outer.md": _owner_spec("SP-OUTER", "src/pkg/"),
        "2026-10-27_SP-INNER_inner.md": _owner_spec("SP-INNER", "src/pkg/core"),
        "2026-10-27_SP-DOCS_docs.md": _owner_spec("SP-DOCS", "docs/prompts"),
        "2026-10-27_SP-FRONTIER_frontier.md": "# Frontier\n\nNo frontmatter.\n",
    }
    for name, text in specs.items():
        (repo / "docs/specs" / name).write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")

    ownership = specs_owning(
        [
            "src/pkg/core/a.py",
            "src/pkg/core",
            "src/pkg/other.py",
            "src/pkgx/b.py",
            "docs/prompts/p.md",
            "docs/notes.md",
        ],
        root=repo,
        ref="develop",
    )

    assert ownership.specs == {
        "SP-DOCS": ["docs/prompts/p.md"],
        "SP-INNER": ["src/pkg/core/a.py", "src/pkg/core"],
        "SP-OUTER": ["src/pkg/other.py"],
    }
    assert ownership.ungoverned == ["src/pkgx/b.py"]


def test_a_grading_failure_of_a_declared_spec_records_its_refusing_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, head = _repo(tmp_path, {_OWNED: "A = 2\n"})

    def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("spec frontmatter malformed")

    monkeypatch.setattr("repoach.review.orchestrator.coverage_rows_at_head", broken)
    team = _review(repo, head, [_OWNED], body="Spec: SP-A\n")
    facts, decision = _decide(repo, head)

    (row,) = facts.spec_rows
    assert (team.spec_id, team.spec_covered) == ("SP-A", False)
    assert (row.spec_id, row.resolution, row.contract) == ("SP-A", "declared", "unavailable")
    assert decision.reasons == [
        "spec coverage not graded: RuntimeError: spec frontmatter malformed (fail closed)"
    ]


def test_replayed_run_regrades_by_ownership(tmp_path: Path) -> None:
    repo, head = _repo(tmp_path, {_OWNED: "A = 2\n", _UNOWNED: "Z = 2\n"})
    first = _review(repo, head, [_OWNED, _UNOWNED])
    assert first.cached is False

    replay = _review(repo, head, [_OWNED, _UNOWNED])

    db = repo.parent / "review.db"
    rows = fetch_spec_coverage(db, 9, head_sha=head)
    assert replay.cached is True
    assert replay.spec_source == "ownership"
    assert replay.spec_covered is False
    assert replay.spec_resolution == {
        "source": "ownership",
        "specs": ["SP-A"],
        "ungoverned": [_UNOWNED],
    }
    assert replay.spec_coverage_line.startswith(f"review: spec coverage recomputed at {head[:7]}")
    assert [(row.spec_id, row.resolution) for row in rows] == [("SP-A", "ownership")] * 2
    assert rows[0].batch != rows[1].batch


@pytest.mark.parametrize("stale_resolution", ["ownership", OWNERSHIP_UNRESOLVED])
def test_a_stale_ownership_batch_is_regraded_by_ownership(
    tmp_path: Path, stale_resolution: str
) -> None:
    repo, head = _repo(tmp_path, {_OWNED: "A = 2\n"})
    db = repo.parent / "stale.db"
    stale = SpecCoverage(
        spec_id="SP-A" if stale_resolution == "ownership" else OWNERSHIP_UNRESOLVED,
        n_promised=0,
        n_present=0,
        missing=["plan-absent"],
        covered=False,
        rule_version=1,
        resolution=stale_resolution,
    )
    record_spec_coverages(db, pr_number=9, head_sha=head, coverages=[stale])

    refreshed = refresh_stale_coverage(
        db,
        pr_number=9,
        head_sha=head,
        repo_root=repo,
        base_ref="develop",
        changed_files=lambda: [_OWNED],
    )

    assert refreshed is not None
    assert [(row.spec_id, row.resolution, row.rule_version) for row in refreshed] == [
        ("SP-A", "ownership", SPEC_COVERAGE_RULE_VERSION)
    ]
    assert refreshed[0].missing == [_SELECTOR]


def test_gate_resolution_covers_each_branch(tmp_path: Path) -> None:
    from repoach.cli.review_cmds import _gate_spec_resolution
    from repoach.project.spec_source import SpecResolution

    repo, _ = _repo(tmp_path, {_OWNED: "A = 2\n"})
    undeclared = SpecResolution()

    assert _gate_spec_resolution(
        SpecResolution("SP-A", "description"), changed_files=None, base_ref="develop", root=repo
    ) == ({"source": "declared", "specs": ["SP-A"], "ungoverned": []}, [])
    assert _gate_spec_resolution(undeclared, changed_files=None, base_ref="develop", root=repo) == (
        {"source": "none", "specs": [], "ungoverned": []},
        ["spec resolution by ownership skipped: the diff could not be read"],
    )
    assert _gate_spec_resolution(
        undeclared, changed_files=[_OWNED], base_ref="no-such-branch", root=repo
    ) == (
        {"source": "ownership", "specs": [], "ungoverned": []},
        [
            "spec resolution by ownership not graded: base ref no-such-branch unavailable "
            "(fail closed)"
        ],
    )

    _git(repo, "update-ref", "refs/remotes/origin/main", "develop")
    payload, lines = _gate_spec_resolution(
        undeclared, changed_files=[_OWNED, _UNOWNED], base_ref="main", root=repo
    )
    assert payload == {"source": "ownership", "specs": ["SP-A"], "ungoverned": [_UNOWNED]}
    assert lines == [
        "spec resolved by ownership: SP-A (1 paths)",
        f"ungoverned paths: {_UNOWNED}",
    ]


def test_readable_base_falls_back_to_origin_after_one_fetch(tmp_path: Path) -> None:
    repo, _ = _repo(tmp_path, {_OWNED: "A = 2\n"})
    fetched: list[str] = []

    def fetch(ref: str) -> None:
        fetched.append(ref)
        _git(repo, "update-ref", f"refs/remotes/origin/{ref}", "develop")

    assert readable_base(repo, "develop", fetch) == "develop"
    assert fetched == []
    assert readable_base(repo, "main", fetch) == "origin/main"
    assert fetched == ["main"]
    assert readable_base(repo, None, fetch) is None


def test_resolution_constants_are_the_documented_sources() -> None:
    from repoach.review.spec_gate import (
        RESOLUTION_DECLARED,
        RESOLUTION_NONE,
        RESOLUTION_OWNERSHIP,
    )

    assert (RESOLUTION_DECLARED, RESOLUTION_OWNERSHIP, RESOLUTION_NONE) == (
        "declared",
        "ownership",
        "none",
    )
    assert OWNERSHIP_UNRESOLVED == "ownership-unresolved"


_DRAFT_SPEC_PATH = "docs/specs/2026-12-08_SP-DRAFT_draft.md"


def _draft_spec(selectors: list[str], *, owns: str = _OWNED) -> str:
    criteria = "\n".join(
        f"- [ ] AC{index}: `pytest -q {selector}` -> green."
        for index, selector in enumerate(selectors, start=1)
    )
    return (
        "---\n"
        "id: SP-DRAFT\n"
        "title: Draft owner\n"
        "version: 0.1\n"
        "status: draft\n"
        "owns:\n"
        f"  code: [{owns}]\n"
        "  resources: []\n"
        "depends_on: []\n"
        "---\n\n"
        "# Draft owner\n\n"
        "## Acceptance Criteria\n\n"
        f"{criteria}\n\n"
        "## Open Questions\n\nNone.\n"
    )


def _draft_repo(
    tmp_path: Path,
    *,
    selectors: list[str],
    base_files: dict[str, str],
    head_files: dict[str, str],
    deleted_files: tuple[str, ...] = (),
) -> tuple[Path, str]:
    repo = tmp_path / "draft_repo"
    (repo / "src").mkdir(parents=True)
    (repo / "docs/specs").mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "develop")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Test Runner")
    (repo / _DRAFT_SPEC_PATH).write_text(_draft_spec(selectors), encoding="utf-8")
    (repo / _OWNED).write_text("A = 1\n", encoding="utf-8")
    for relpath, content in base_files.items():
        target = repo / relpath
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "checkout", "-q", "-b", _BRANCH)
    for relpath in deleted_files:
        (repo / relpath).unlink()
    for relpath, content in head_files.items():
        target = repo / relpath
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "head")
    return repo, _git(repo, "rev-parse", "HEAD")


def test_undeclared_pr_on_draft_spec_plans_absent_file_selectors(tmp_path: Path) -> None:
    present_file = "tests/unit/test_present.py"
    present_selector = f"{present_file}::test_ok"
    absent_file_selector = "tests/unit/test_merge_race.py"
    repo, head = _draft_repo(
        tmp_path,
        selectors=[present_selector, absent_file_selector],
        base_files={present_file: "def test_ok() -> None:\n    assert 1 == 1\n"},
        head_files={_OWNED: "A = 2\n"},
    )

    team = _review(repo, head, [_OWNED])
    facts, decision = _decide(repo, head)

    assert team.spec_source == "ownership"
    assert team.spec_covered is True
    assert decision.merge is True, decision.reasons
    assert decision.reasons == []
    assert facts.spec_planned == [absent_file_selector]
    assert facts.spec_missing == []
    (row,) = facts.spec_rows
    assert row.spec_id == "SP-DRAFT"
    assert row.resolution == "ownership"
    assert row.rule_version == SPEC_COVERAGE_RULE_VERSION == 3
    assert row.draft_refusals == []

    stale_db = tmp_path / "stale_v2.db"
    stale_row = SpecCoverage(
        spec_id="SP-DRAFT",
        n_promised=2,
        n_present=1,
        missing=[absent_file_selector],
        covered=False,
        draft_refusals=[
            f"draft spec PR touches code outside docs ({_OWNED}): "
            "its acceptance selectors must be present"
        ],
        rule_version=2,
        resolution="ownership",
    )
    record_spec_coverages(stale_db, pr_number=9, head_sha=head, coverages=[stale_row])
    refreshed = refresh_stale_coverage(
        stale_db,
        pr_number=9,
        head_sha=head,
        repo_root=repo,
        base_ref="develop",
        changed_files=lambda: [_OWNED],
    )
    assert refreshed is not None
    assert [(r.spec_id, r.resolution, r.rule_version, r.covered) for r in refreshed] == [
        ("SP-DRAFT", "ownership", SPEC_COVERAGE_RULE_VERSION, True)
    ]
    assert refreshed[0].planned == [absent_file_selector]
    assert refreshed[0].missing == []
    assert refreshed[0].draft_refusals == []


def test_undeclared_pr_on_draft_spec_still_refuses_missing_test_in_existing_file(
    tmp_path: Path,
) -> None:
    existing_file = "tests/unit/test_existing.py"
    missing_in_existing = f"{existing_file}::test_missing_one"
    absent_file_selector = "tests/unit/test_merge_race.py"
    repo, head = _draft_repo(
        tmp_path,
        selectors=[missing_in_existing, absent_file_selector],
        base_files={existing_file: "def test_other() -> None:\n    assert 1 == 1\n"},
        head_files={_OWNED: "A = 2\n"},
    )

    team = _review(repo, head, [_OWNED])
    facts, decision = _decide(repo, head)

    assert team.spec_source == "ownership"
    assert team.spec_covered is False
    assert decision.merge is False
    assert facts.spec_missing == [missing_in_existing]
    assert facts.spec_planned == [absent_file_selector]
    assert (
        f"SP-DRAFT: spec acceptance selectors not all present: {missing_in_existing} (AC1)"
        in decision.reasons
    )


def test_declared_pr_on_draft_spec_touching_code_still_refuses(tmp_path: Path) -> None:
    present_file = "tests/unit/test_present.py"
    present_selector = f"{present_file}::test_ok"
    absent_file_selector = "tests/unit/test_merge_race.py"
    repo, head = _draft_repo(
        tmp_path,
        selectors=[present_selector, absent_file_selector],
        base_files={present_file: "def test_ok() -> None:\n    assert 1 == 1\n"},
        head_files={_OWNED: "A = 2\n"},
    )

    team = _review(repo, head, [_OWNED], body="Spec: SP-DRAFT\n")
    facts, decision = _decide(repo, head)

    assert team.spec_id == "SP-DRAFT"
    assert team.spec_covered is False
    assert decision.merge is False
    assert facts.spec_planned == []
    assert facts.spec_missing == [absent_file_selector]
    assert any("draft spec PR touches code outside docs" in reason for reason in decision.reasons)


def test_undeclared_pr_on_draft_spec_refuses_deleting_base_test_file(tmp_path: Path) -> None:
    delivered_file = "tests/unit/test_present.py"
    delivered_selector = f"{delivered_file}::test_ok"
    absent_file_selector = "tests/unit/test_merge_race.py"
    repo, head = _draft_repo(
        tmp_path,
        selectors=[delivered_selector, absent_file_selector],
        base_files={delivered_file: "def test_ok() -> None:\n    assert 1 == 1\n"},
        head_files={_OWNED: "A = 2\n"},
        deleted_files=(delivered_file,),
    )

    team = _review(repo, head, [_OWNED, delivered_file])
    facts, decision = _decide(repo, head)

    assert team.spec_source == "ownership"
    assert team.spec_covered is False
    assert decision.merge is False
    assert facts.spec_missing == [delivered_selector]
    assert facts.spec_planned == [absent_file_selector]
    assert (
        f"SP-DRAFT: spec acceptance selectors not all present: {delivered_selector} (AC1)"
        in decision.reasons
    )


def test_undeclared_pr_on_draft_spec_refuses_renaming_base_test_file(tmp_path: Path) -> None:
    delivered_file = "tests/unit/test_present.py"
    renamed_file = "tests/unit/test_present_renamed.py"
    delivered_selector = f"{delivered_file}::test_ok"
    absent_file_selector = "tests/unit/test_merge_race.py"
    repo, head = _draft_repo(
        tmp_path,
        selectors=[delivered_selector, absent_file_selector],
        base_files={delivered_file: "def test_ok() -> None:\n    assert 1 == 1\n"},
        head_files={
            _OWNED: "A = 2\n",
            renamed_file: "def test_ok() -> None:\n    assert 1 == 1\n",
        },
        deleted_files=(delivered_file,),
    )

    team = _review(repo, head, [_OWNED, delivered_file, renamed_file])
    facts, decision = _decide(repo, head)

    assert team.spec_source == "ownership"
    assert team.spec_covered is False
    assert decision.merge is False
    assert facts.spec_missing == [delivered_selector]
    assert facts.spec_planned == [absent_file_selector]
    assert (
        f"SP-DRAFT: spec acceptance selectors not all present: {delivered_selector} (AC1)"
        in decision.reasons
    )


def test_undeclared_pr_on_draft_spec_refuses_deleting_base_test_file_with_owns_edit(
    tmp_path: Path,
) -> None:
    delivered_file = "tests/unit/test_present.py"
    delivered_selector = f"{delivered_file}::test_ok"
    absent_file_selector = "tests/unit/test_merge_race.py"
    selectors = [delivered_selector, absent_file_selector]
    repo, head = _draft_repo(
        tmp_path,
        selectors=selectors,
        base_files={delivered_file: "def test_ok() -> None:\n    assert 1 == 1\n"},
        head_files={
            _OWNED: "A = 2\n",
            _DRAFT_SPEC_PATH: _draft_spec(selectors, owns="src/elsewhere.py"),
        },
        deleted_files=(delivered_file,),
    )

    team = _review(repo, head, [_OWNED, delivered_file, _DRAFT_SPEC_PATH])
    facts, decision = _decide(repo, head)

    assert team.spec_source == "ownership"
    assert team.spec_covered is False
    assert decision.merge is False
    assert facts.spec_missing == [delivered_selector]
    assert facts.spec_planned == [absent_file_selector]
    assert (
        f"SP-DRAFT: spec acceptance selectors not all present: {delivered_selector} (AC1)"
        in decision.reasons
    )


def _draft_plan(selectors: list[str]) -> str:
    return render_plan_markdown(
        ActionPlan(
            spec_id="SP-DRAFT",
            title="Draft owner",
            summary="Introduce a head plan.",
            steps=[
                PlanStep(
                    index=1,
                    title="Plan step",
                    files=sorted({selector.split("::", 1)[0] for selector in selectors}),
                    action="Promise new tests.",
                    commit_message="test(review): add planned test",
                    done_when="green",
                    unit_tests=selectors,
                )
            ],
        )
    )


def test_undeclared_pr_on_draft_spec_refuses_deleting_base_test_when_adding_head_plan(
    tmp_path: Path,
) -> None:
    delivered_file = "tests/unit/test_present.py"
    delivered_selector = f"{delivered_file}::test_ok"
    plan_only_selector = "tests/unit/test_brand_new.py::test_x"
    plan_path = "docs/plans/SP-DRAFT.md"
    repo, head = _draft_repo(
        tmp_path,
        selectors=[delivered_selector],
        base_files={delivered_file: "def test_ok() -> None:\n    assert 1 == 1\n"},
        head_files={
            _OWNED: "A = 2\n",
            plan_path: _draft_plan([plan_only_selector]),
        },
        deleted_files=(delivered_file,),
    )

    team = _review(repo, head, [_OWNED, delivered_file, plan_path])
    facts, decision = _decide(repo, head)

    assert team.spec_source == "ownership"
    assert team.spec_covered is False
    assert decision.merge is False
    assert facts.spec_missing == [delivered_selector]
    assert facts.spec_planned == [plan_only_selector]
    assert (
        f"SP-DRAFT: spec acceptance selectors not all present: {delivered_selector} (AC1)"
        in decision.reasons
    )


def test_undeclared_pr_on_draft_spec_refuses_renaming_base_test_when_adding_head_plan(
    tmp_path: Path,
) -> None:
    delivered_file = "tests/unit/test_present.py"
    renamed_file = "tests/unit/test_present_renamed.py"
    delivered_selector = f"{delivered_file}::test_ok"
    renamed_selector = f"{renamed_file}::test_ok"
    plan_only_selector = "tests/unit/test_brand_new.py::test_x"
    plan_path = "docs/plans/SP-DRAFT.md"
    repo, head = _draft_repo(
        tmp_path,
        selectors=[delivered_selector],
        base_files={delivered_file: "def test_ok() -> None:\n    assert 1 == 1\n"},
        head_files={
            _OWNED: "A = 2\n",
            renamed_file: "def test_ok() -> None:\n    assert 1 == 1\n",
            plan_path: _draft_plan([renamed_selector, plan_only_selector]),
        },
        deleted_files=(delivered_file,),
    )

    team = _review(repo, head, [_OWNED, delivered_file, renamed_file, plan_path])
    facts, decision = _decide(repo, head)

    assert team.spec_source == "ownership"
    assert team.spec_covered is False
    assert decision.merge is False
    assert facts.spec_missing == [delivered_selector]
    assert facts.spec_planned == [plan_only_selector]
    assert (
        f"SP-DRAFT: spec acceptance selectors not all present: {delivered_selector} (AC1)"
        in decision.reasons
    )
