"""Guard tests locking the fork-portable CI wiring.

`.github/workflows/*` is bot-forbidden and hand-maintained. These parse every
committed workflow and assert the runner and the actor allowlist stay sourced
from repository variables (`REPOACH_RUNNER`, falling back to `self-hosted`, and
`REPOACH_ALLOWED_ACTORS`, falling back to an empty list), so a fork configures
both in one place each instead of editing hardcoded literals across the
workflow files.

SP-FORK-CI-HOSTED-RUNNER: for `ci.yml` and `shellcheck.yml` they also compare
the five `runs-on` copies of the trust predicate to one reference, replay
pull-request, push and dispatch events through the simulator to read the runner
each job selects, and refuse a secret in any step a pull request can reach.
They judge the committed files: a pull request that edits its own workflow is
outside what they see.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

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


_CI_JOBS = {"gate", "test", "wheel-build", "wheel-smoke"}
_TRUST_RUNS_ON = (
    "${{ (github.event_name != 'pull_request'"
    " || (github.event.pull_request.head.repo.full_name == github.repository"
    " && (contains(fromJSON(vars.REPOACH_ALLOWED_ACTORS || '[]'), github.actor)"
    " || (github.actor == vars.REPOACH_MERGE_ACTOR"
    " && github.event.pull_request.head.ref == 'develop'"
    " && github.event.pull_request.base.ref == 'main'))))"
    " && (vars.REPOACH_RUNNER || 'self-hosted')"
    " || 'ubuntu-latest' }}"
)
"""The one trust predicate of SP-FORK-CI-HOSTED-RUNNER, whitespace collapsed.

GitHub resolves ``runs-on`` with no ``needs`` context, and the spec forbids
deriving the runner from a value a job wrote, so the predicate is copied into
each job instead of being computed once. This constant is the single
reference every copy is compared to.
"""


def _collapsed(expression: object) -> str:
    return " ".join(str(expression).split())


def _provenance_routed_runs_on() -> dict[str, str]:
    found: dict[str, str] = {}
    for name in _PROVENANCE_ROUTED:
        workflow = yaml.safe_load((_WORKFLOW_DIR / name).read_text(encoding="utf-8"))
        for job_id, job in workflow["jobs"].items():
            found[f"{name}:{job_id}"] = _collapsed(job["runs-on"])
    return found


def test_ci_and_shellcheck_runs_on_expressions_are_identical() -> None:
    """Every ``ci.yml`` and ``shellcheck.yml`` job carries the same trust predicate.

    The five copies share no source, so a copy edited alone would route one
    job differently from the others. Each is compared, whitespace collapsed,
    to the others and to the reference, which names the same-repository
    conjunct, the configurable runner and the ``ubuntu-latest`` fallback; the
    routing itself is judged by the simulated cases below.
    """
    found = _provenance_routed_runs_on()
    assert set(found) == {f"ci.yml:{job_id}" for job_id in _CI_JOBS} | {"shellcheck.yml:shellcheck"}
    assert len(set(found.values())) == 1, found
    assert found == dict.fromkeys(found, _TRUST_RUNS_ON)


def test_security_posture_quotes_the_trust_predicate_of_the_workflows() -> None:
    posture = (_WORKFLOW_DIR.parents[1] / "docs" / "security_posture.md").read_text(
        encoding="utf-8"
    )
    quoted = [
        block for block in re.findall(r"```yaml\n(.*?)```", posture, re.S) if "runs-on:" in block
    ]
    assert len(quoted) == 1
    assert _collapsed(yaml.safe_load(quoted[0])["runs-on"]) == _TRUST_RUNS_ON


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


def test_sim_records_none_runner_when_runs_on_is_absent() -> None:
    workflow = {"jobs": {"probe": {}}}

    (record,) = Simulator(workflow).run([pull_request_event(0, 1)])

    assert record.result == "success"
    assert record.runner is None


def test_sim_records_literal_runs_on() -> None:
    workflow = {"jobs": {"probe": {"runs-on": "ubuntu-latest"}}}

    (record,) = Simulator(workflow).run([pull_request_event(0, 1)])

    assert record.result == "success"
    assert record.runner == "ubuntu-latest"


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


def test_pr_with_null_head_repo_routes_to_ubuntu_latest() -> None:
    """A head repository object whose ``full_name`` is null is not this repository.

    The allowlisted actor is the case that would reach the configured runner
    if a null name compared equal to ``github.repository``. The object itself
    is present here; its absence is the next test.
    """
    event = pull_request_event(0, 1, actor=MAINTAINER, head_repo=None)
    assert event.payload["pull_request"]["head"]["repo"] == {"full_name": None}
    _assert_every_job_runs_on("ubuntu-latest", event)


@pytest.mark.parametrize(
    "event",
    [
        pytest.param(
            pull_request_event(0, 1, actor=MAINTAINER, head_repo_object="absent"), id="absent"
        ),
        pytest.param(
            pull_request_event(0, 1, actor=MAINTAINER, head_repo_object="null"), id="null"
        ),
    ],
)
def test_pr_with_missing_head_repo_routes_to_ubuntu_latest(event: SimEvent) -> None:
    """A pull request with no head repository object is not from this repository.

    ``absent`` is an event whose ``head`` has no ``repo`` key, ``null`` the
    one GitHub sends once the fork is deleted (``"repo": null``). The actor is
    allowlisted, so only the same-repository conjunct can route the jobs away
    from the configured runner.
    """
    head = event.payload["pull_request"]["head"]
    assert head.get("repo") is None
    _assert_every_job_runs_on("ubuntu-latest", event)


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
        pytest.param(
            SimEvent(at=0, event_name="workflow_dispatch", actor=_NOT_ALLOWED, payload={}),
            id="workflow-dispatch",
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
    """The token of an untrusted pull request reads contents and nothing else.

    No job may widen the workflow-level grant with its own ``permissions``.
    """
    for path in _PROVENANCE_ROUTED:
        workflow = yaml.safe_load((_WORKFLOW_DIR / path).read_text(encoding="utf-8"))
        assert workflow["permissions"] == {"contents": "read"}
        for job_id, job in workflow["jobs"].items():
            assert "permissions" not in job, f"{path}:{job_id}"


_SECRETS_CONTEXT = re.compile(r"\bsecrets\b")
_PUSH_ONLY = "github.event_name == 'push'"


def _secret_readers_reachable_from_a_pull_request(workflow: dict[str, Any]) -> list[str]:
    """Name every place of ``workflow`` where a pull request could read a secret.

    A step may name the ``secrets`` context only when its ``if`` is, or ends
    in ``&&``, the push-only condition, with no ``||`` to widen it. Anything
    outside the steps (workflow or job ``env``, ``secrets: inherit``, a
    container credential) is inherited by pull-request steps and is named too.
    """
    found: list[str] = []
    outside_jobs = {key: value for key, value in workflow.items() if key != "jobs"}
    if _SECRETS_CONTEXT.search(json.dumps(outside_jobs)):
        found.append("workflow")
    for job_id, job in workflow["jobs"].items():
        outside_steps = {key: value for key, value in job.items() if key != "steps"}
        if _SECRETS_CONTEXT.search(json.dumps(outside_steps)):
            found.append(job_id)
        for step in job.get("steps", []):
            if not _SECRETS_CONTEXT.search(json.dumps(step)):
                continue
            condition = str(step.get("if", ""))
            push_only = condition == _PUSH_ONLY or condition.endswith(f" && {_PUSH_ONLY}")
            if "||" in condition or not push_only:
                found.append(f"{job_id}/{step.get('name', step.get('uses', '?'))}")
    return found


@pytest.mark.parametrize("name", _PROVENANCE_ROUTED)
def test_no_step_reachable_from_a_pull_request_reads_a_secret(name: str) -> None:
    """SP-FORK-CI-HOSTED-RUNNER: an untrusted pull request runs, so it reads no secret.

    A same-repository pull request from an actor outside the allowlist is no
    longer skipped: it runs its own code on ``ubuntu-latest``, where GitHub
    still hands repository secrets to a same-repository head. No step that can
    run on a ``pull_request`` event may therefore name the ``secrets``
    context.
    """
    workflow = yaml.safe_load((_WORKFLOW_DIR / name).read_text(encoding="utf-8"))
    assert _secret_readers_reachable_from_a_pull_request(workflow) == []


def _step_named(workflow: dict[str, Any], job_id: str, name: str) -> dict[str, Any]:
    step: dict[str, Any] = next(
        s for s in workflow["jobs"][job_id]["steps"] if s.get("name") == name
    )
    return step


def _give_an_unguarded_step_a_secret(workflow: dict[str, Any]) -> None:
    _step_named(workflow, "gate", "Install package + dev deps")["env"] = {
        "TOKEN": "${{ secrets.ANY_NAME }}"
    }


def _give_a_selection_gated_step_a_secret(workflow: dict[str, Any]) -> None:
    step = _step_named(workflow, "test", "Pytest")
    step["env"] = {**step.get("env", {}), "TOKEN": "${{ secrets.ANY_NAME }}"}


def _widen_the_push_guard(workflow: dict[str, Any]) -> None:
    step = _step_named(workflow, "test", "Pytest — fixture deny-list")
    step["if"] = f"{step['if']} || true"


def _drop_the_push_guard(workflow: dict[str, Any]) -> None:
    del _step_named(workflow, "test", "Pytest — fixture deny-list")["if"]


def _give_a_job_env_a_secret(workflow: dict[str, Any]) -> None:
    workflow["jobs"]["wheel-build"]["env"] = {"TOKEN": "${{ secrets.ANY_NAME }}"}


def _give_the_workflow_env_a_secret(workflow: dict[str, Any]) -> None:
    workflow["env"]["TOKEN"] = "${{ secrets.ANY_NAME }}"


def _read_a_secret_by_index(workflow: dict[str, Any]) -> None:
    _step_named(workflow, "gate", "Install package + dev deps")["env"] = {
        "TOKEN": "${{ secrets['ANY_NAME'] }}"
    }


def _dump_the_secrets_context(workflow: dict[str, Any]) -> None:
    _step_named(workflow, "gate", "Install package + dev deps")["env"] = {
        "ALL": "${{ toJSON(secrets) }}"
    }


@pytest.mark.parametrize(
    ("change", "named"),
    [
        pytest.param(
            _give_an_unguarded_step_a_secret,
            ["gate/Install package + dev deps"],
            id="unguarded-step",
        ),
        pytest.param(
            _give_a_selection_gated_step_a_secret, ["test/Pytest"], id="selection-gate-only"
        ),
        pytest.param(
            _widen_the_push_guard, ["test/Pytest — fixture deny-list"], id="widened-guard"
        ),
        pytest.param(_drop_the_push_guard, ["test/Pytest — fixture deny-list"], id="dropped-guard"),
        pytest.param(_give_a_job_env_a_secret, ["wheel-build"], id="job-env"),
        pytest.param(_give_the_workflow_env_a_secret, ["workflow"], id="workflow-env"),
        pytest.param(_read_a_secret_by_index, ["gate/Install package + dev deps"], id="index-form"),
        pytest.param(
            _dump_the_secrets_context, ["gate/Install package + dev deps"], id="whole-context"
        ),
    ],
)
def test_a_secret_reachable_from_a_pull_request_is_named(
    change: Callable[[dict[str, Any]], None], named: list[str]
) -> None:
    """The rule refuses each way a copy of ``ci.yml`` could hand a pull request a secret."""
    workflow = yaml.safe_load((_WORKFLOW_DIR / "ci.yml").read_text(encoding="utf-8"))
    change(workflow)
    assert _secret_readers_reachable_from_a_pull_request(workflow) == named


def test_fork_pr_jobs_conclude_success_not_skipped() -> None:
    """A fork pull request from a non-allowlisted actor concludes every CI job ``success``.

    The invariant is the conclusion, not the runner: no job is ``skipped``,
    so the required checks report. The runner is pinned by
    ``test_fork_pr_routes_every_ci_and_shellcheck_job_to_ubuntu_latest``.
    """
    results = _ci_results(pull_request_event(0, 1, actor=_NOT_ALLOWED, head_repo=_FORK))
    assert results == dict.fromkeys(_CI_JOBS, "success")
