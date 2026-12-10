"""Guard tests locking the fork-portable CI wiring.

`.github/workflows/*` is bot-forbidden and hand-maintained. These parse every
committed workflow and assert the runner and the actor allowlist stay sourced
from repository variables (`REPOACH_RUNNER`, `REPOACH_ALLOWED_ACTORS`) with the
maintainer defaults as fallbacks, so a fork configures both in one place each
instead of editing hardcoded literals across four files.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from tests.github_concurrency_sim import MAINTAINER, SimEvent, Simulator, pull_request_event

_WORKFLOW_DIR = Path(__file__).resolve().parents[2] / ".github" / "workflows"
_RUNNER_EXPR = "${{ vars.REPOACH_RUNNER || 'self-hosted' }}"
_REVIEW_RUNNER_EXPR = "${{ vars.REPOACH_REVIEW_RUNNER || vars.REPOACH_RUNNER || 'self-hosted' }}"
_REVIEW_RUNNER_JOBS = {
    ("auto-review.yml", "review"),
    ("auto-review.yml", "auto_merge"),
}
"""Jobs that prefer a dedicated review runner when one is configured.

``review`` and ``auto_merge`` execute no PR-authored code (unlike ``auto_fix``), so
they may leave the CI runners free; unset, they fall back to ``REPOACH_RUNNER``.
"""
_GITHUB_HOSTED = {
    ("auto-review.yml", "coalesce"),
    ("auto-review.yml", "rearm"),
    ("auto-review.yml", "retry"),
    ("publish.yml", "build-and-publish"),
}
"""Jobs that run GitHub-hosted on purpose (SP-AUTO-MERGE-WAITS-FOR-CHECKS-NOT-ITSELF D1).

``coalesce`` and ``rearm`` only sleep, and ``retry`` waits 300 s before it
dispatches (SP-REVIEW-SURVIVES-TRANSPORT-FAILURES): none may queue behind
the self-hosted runner, and on the public repository they cost no minutes.
``build-and-publish`` runs ``pypa/gh-action-pypi-publish``, a Docker action:
the self-hosted runner has no Docker (publish run 44044713038 failed with
``docker: command not found``), so the upload job alone is GitHub-hosted.
"""


def _workflow_files() -> list[Path]:
    return sorted(_WORKFLOW_DIR.glob("*.yml"))


_PROVENANCE_ROUTED = ("ci.yml", "shellcheck.yml")
"""Workflows whose jobs pick their runner from the pull request's provenance.

SP-FORK-CI-HOSTED-RUNNER: their ``runs-on`` is the trust predicate, which
selects the configurable runner or ``ubuntu-latest``, so the plain
configurable-runner equality below does not apply to them.
"""


@pytest.mark.parametrize(
    "path",
    [p for p in _workflow_files() if p.name not in _PROVENANCE_ROUTED],
    ids=lambda p: p.name,
)
def test_every_runs_on_is_the_configurable_runner(path: Path) -> None:
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    for job_id, job in workflow["jobs"].items():
        if (path.name, job_id) in _GITHUB_HOSTED:
            assert job["runs-on"] == "ubuntu-latest"
            continue
        if (path.name, job_id) in _REVIEW_RUNNER_JOBS:
            assert job["runs-on"] == _REVIEW_RUNNER_EXPR
            continue
        assert job["runs-on"] == _RUNNER_EXPR


@pytest.mark.parametrize("name", _PROVENANCE_ROUTED)
def test_provenance_routed_runs_on_names_the_same_repo_conjunct_and_both_runners(
    name: str,
) -> None:
    """Every ``ci.yml`` and ``shellcheck.yml`` job routes on the head repository.

    The expression must name the same-repository conjunct, the configurable
    runner and the ``ubuntu-latest`` fallback; the routing itself is judged
    by the simulated cases below.
    """
    workflow = yaml.safe_load((_WORKFLOW_DIR / name).read_text(encoding="utf-8"))
    assert workflow["jobs"]
    for job_id, job in workflow["jobs"].items():
        runs_on = str(job["runs-on"])
        assert "github.event.pull_request.head.repo.full_name == github.repository" in runs_on, (
            job_id
        )
        assert "vars.REPOACH_RUNNER || 'self-hosted'" in runs_on, job_id
        assert "'ubuntu-latest'" in runs_on, job_id


def test_auto_fix_stays_on_the_ci_runner() -> None:
    workflow = yaml.safe_load((_WORKFLOW_DIR / "auto-review.yml").read_text(encoding="utf-8"))
    assert workflow["jobs"]["auto_fix"]["runs-on"] == _RUNNER_EXPR


def test_no_hardcoded_self_hosted_or_actor_literal_remains() -> None:
    for path in _workflow_files():
        text = path.read_text(encoding="utf-8")
        assert "runs-on: self-hosted" not in text
        assert "fromJSON('[\"" not in text


def test_actor_allowlist_has_no_login_fallback() -> None:
    fallbacks = 0
    for path in _workflow_files():
        text = path.read_text(encoding="utf-8")
        for match in re.finditer(r"fromJSON\(vars\.REPOACH_ALLOWED_ACTORS \|\| ([^)]*)\)", text):
            assert match.group(1) == "'[]'", f"{path.name}: {match.group(1)}"
            fallbacks += 1
    assert fallbacks >= 1


def test_actor_gates_source_the_allowlist_variable() -> None:
    gated = 0
    for path in _workflow_files():
        text = path.read_text(encoding="utf-8")
        for line in text.splitlines():
            if "github.actor" in line and "fromJSON" in line:
                assert "vars.REPOACH_ALLOWED_ACTORS" in line
                gated += 1
    assert gated >= 1


_CI_JOBS = {"gate", "test", "wheel-build", "wheel-smoke"}
_REPOSITORY = "repoachhq/repoach"
_FORK = "outside/repoach"
_NOT_ALLOWED = "outside-contributor"
_RUNNER_VARIABLES = {
    "REPOACH_ALLOWED_ACTORS": f'["{MAINTAINER}"]',
    "REPOACH_MERGE_ACTOR": "repoach-merge[bot]",
    "REPOACH_RUNNER": "trusted-self-hosted",
}


def _ci_results(event: SimEvent) -> dict[str, str]:
    records = Simulator.from_file(
        _WORKFLOW_DIR / "ci.yml", variables=_RUNNER_VARIABLES, repository=_REPOSITORY
    ).run([event])
    return {r.job: r.result for r in records}


def _runners(
    path: str, event: SimEvent, variables: dict[str, str] | None = None
) -> dict[str, str | None]:
    records = Simulator.from_file(
        _WORKFLOW_DIR / path,
        variables=_RUNNER_VARIABLES if variables is None else variables,
        repository=_REPOSITORY,
    ).run([event])
    return {record.job: record.runner for record in records}


def _assert_every_job_runs_on(
    runner: str, event: SimEvent, variables: dict[str, str] | None = None
) -> None:
    assert _runners("ci.yml", event, variables) == dict.fromkeys(_CI_JOBS, runner)
    assert _runners("shellcheck.yml", event, variables) == {"shellcheck": runner}


def test_fork_pr_routes_every_ci_and_shellcheck_job_to_ubuntu_latest() -> None:
    event = pull_request_event(0, 1, actor=_NOT_ALLOWED, head_repo=_FORK)
    assert _runners("ci.yml", event) == dict.fromkeys(_CI_JOBS, "ubuntu-latest")
    assert _runners("shellcheck.yml", event) == {"shellcheck": "ubuntu-latest"}


def test_maintainer_event_on_fork_pr_routes_to_ubuntu_latest() -> None:
    event = pull_request_event(0, 1, actor=MAINTAINER, head_repo=_FORK)
    assert _runners("ci.yml", event) == dict.fromkeys(_CI_JOBS, "ubuntu-latest")
    assert _runners("shellcheck.yml", event) == {"shellcheck": "ubuntu-latest"}


@pytest.mark.parametrize(
    "event",
    [
        pytest.param(pull_request_event(0, 1, actor=MAINTAINER), id="same-repo-allowlisted-pr"),
        pytest.param(
            pull_request_event(
                0, 2, actor="repoach-merge[bot]", head_ref="develop", base_ref="main"
            ),
            id="release-pr",
        ),
        pytest.param(
            SimEvent(
                at=0,
                event_name="push",
                actor=_NOT_ALLOWED,
                payload={"ref": "refs/heads/develop"},
            ),
            id="push",
        ),
    ],
)
def test_trusted_event_routes_to_the_configured_runner(event: SimEvent) -> None:
    _assert_every_job_runs_on("trusted-self-hosted", event)


def test_same_repo_pr_from_a_non_allowlisted_actor_routes_to_ubuntu_latest() -> None:
    _assert_every_job_runs_on("ubuntu-latest", pull_request_event(0, 1, actor=_NOT_ALLOWED))


@pytest.mark.parametrize(
    "allowlist",
    [pytest.param({}, id="unset"), pytest.param({"REPOACH_ALLOWED_ACTORS": "[]"}, id="empty")],
)
def test_same_repo_pr_with_empty_allowlist_routes_to_ubuntu_latest(
    allowlist: dict[str, str],
) -> None:
    """The ``'[]'`` fallback fails closed: no actor reaches the configured runner."""
    variables = {
        "REPOACH_MERGE_ACTOR": "repoach-merge[bot]",
        "REPOACH_RUNNER": "trusted-self-hosted",
        **allowlist,
    }
    event = pull_request_event(0, 1, actor=MAINTAINER)
    _assert_every_job_runs_on("ubuntu-latest", event, variables)


def test_no_job_runs_on_reads_needs_outputs() -> None:
    for path in ("ci.yml", "shellcheck.yml"):
        workflow = yaml.safe_load((_WORKFLOW_DIR / path).read_text(encoding="utf-8"))
        for job in workflow["jobs"].values():
            assert "needs." not in str(job["runs-on"])


def test_ci_and_shellcheck_declare_read_only_permissions() -> None:
    for path in ("ci.yml", "shellcheck.yml"):
        workflow = yaml.safe_load((_WORKFLOW_DIR / path).read_text(encoding="utf-8"))
        assert workflow["permissions"] == {"contents": "read"}


def test_fork_event_still_runs_every_ci_job() -> None:
    results = _ci_results(pull_request_event(0, 1, actor=_NOT_ALLOWED, head_repo=_FORK))
    assert results == dict.fromkeys(_CI_JOBS, "success")
