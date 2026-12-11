"""Guard tests locking the CI runner wiring (SP-CI-NO-SELF-HOSTED, fork-CI I2).

`.github/workflows/*` is bot-forbidden and hand-maintained. These parse every
committed workflow and assert every job runs on GitHub-hosted `ubuntu-latest`:
the self-hosted runner was removed (I2), so no `runs-on` may carry a
`REPOACH_RUNNER` expression or a `self-hosted` fallback anymore. Fork pull
requests are safe by construction — they only ever execute on GitHub-hosted
runners now.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from tests.github_concurrency_sim import MAINTAINER, SimEvent, Simulator, pull_request_event

_WORKFLOW_DIR = Path(__file__).resolve().parents[2] / ".github" / "workflows"
_HOSTED = "ubuntu-latest"


def _workflow_files() -> list[Path]:
    return sorted(_WORKFLOW_DIR.glob("*.yml"))


@pytest.mark.parametrize("path", _workflow_files(), ids=lambda p: p.name)
def test_every_runs_on_is_github_hosted(path: Path) -> None:
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    for job_id, job in workflow["jobs"].items():
        assert job["runs-on"] == _HOSTED, f"{path.name}:{job_id}"


def test_no_runner_variable_expression_remains() -> None:
    for path in _workflow_files():
        text = path.read_text(encoding="utf-8")
        assert "REPOACH_RUNNER" not in text, path.name
        assert "REPOACH_REVIEW_RUNNER" not in text, path.name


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


# The simulator tests assert that no job is skipped by an actor allowlist:
# since I2 there is no self-hosted runner, every job runs on ubuntu-latest.
# Remaining skips are structural only (event type, or is_cross_repository
# for the secret-bearing auto_fix/auto_merge jobs).

_REPOSITORY = "repoachhq/repoach"
_FORK = "outside/repoach"
_NOT_ALLOWED = "outside-contributor"


def _runners(
    path: str, event: SimEvent, variables: dict[str, str] | None = None
) -> dict[str, str | None]:
    records = Simulator.from_file(
        _WORKFLOW_DIR / path,
        variables=variables,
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


def _assert_all_hosted(runners: dict[str, str | None], wf: str) -> None:
    # None = job skipped by a structural `if:` (event type or cross-repo
    # guard); never a non-hosted runner, never an actor-gate skip.
    assert all(r in (None, "ubuntu-latest") for r in runners.values()), f"{wf}: {runners}"


def test_no_actor_gate_skips_jobs_on_fork_pr() -> None:
    """I2: the review job runs on ubuntu-latest even for a non-allowlisted actor."""
    event = pull_request_event(0, 1, actor=_NOT_ALLOWED, head_repo=_FORK)
    runners = _runners("auto-review.yml", event)
    assert runners["review"] == "ubuntu-latest", runners


def test_every_job_runs_on_ubuntu_latest_for_fork_pr() -> None:
    event = pull_request_event(0, 1, actor=_NOT_ALLOWED, head_repo=_FORK)
    for wf in (
        "ci.yml",
        "shellcheck.yml",
        "auto-review.yml",
        "comparison-check.yml",
        "merge-on-ci.yml",
        "publish.yml",
        "release-verify.yml",
    ):
        _assert_all_hosted(_runners(wf, event), wf)


def test_every_job_runs_on_ubuntu_latest_for_maintainer_pr() -> None:
    event = pull_request_event(0, 1, actor=MAINTAINER)
    for wf in (
        "ci.yml",
        "shellcheck.yml",
        "auto-review.yml",
        "comparison-check.yml",
        "merge-on-ci.yml",
        "publish.yml",
        "release-verify.yml",
    ):
        _assert_all_hosted(_runners(wf, event), wf)


def test_every_job_runs_on_ubuntu_latest_for_push() -> None:
    event = SimEvent(
        at=0, event_name="push", actor=_NOT_ALLOWED, payload={"ref": "refs/heads/develop"}
    )
    for wf in (
        "ci.yml",
        "shellcheck.yml",
        "auto-review.yml",
        "comparison-check.yml",
        "merge-on-ci.yml",
        "publish.yml",
        "release-verify.yml",
    ):
        _assert_all_hosted(_runners(wf, event), wf)


def test_ci_and_shellcheck_declare_read_only_permissions() -> None:
    """The token of an untrusted pull request reads contents and nothing else.

    No job may widen the workflow-level grant with its own ``permissions``.
    """
    for path in ("ci.yml", "shellcheck.yml"):
        workflow = yaml.safe_load((_WORKFLOW_DIR / path).read_text(encoding="utf-8"))
        assert workflow["permissions"] == {"contents": "read"}
        for job_id, job in workflow["jobs"].items():
            assert "permissions" not in job, f"{path}:{job_id}"


def test_no_job_runs_on_reads_needs_outputs() -> None:
    for path in ("ci.yml", "shellcheck.yml"):
        workflow = yaml.safe_load((_WORKFLOW_DIR / path).read_text(encoding="utf-8"))
        for job in workflow["jobs"].values():
            assert "needs." not in str(job["runs-on"])


def test_security_posture_documents_i2_removal() -> None:
    posture = (_WORKFLOW_DIR.parents[1] / "docs" / "security_posture.md").read_text(
        encoding="utf-8"
    )
    # I2: the doc must record that every job runs on ubuntu-latest and that
    # the runner variables were removed. The names are cited in plain text
    # (not backticks) because test_security_posture_names.py refuses backtick
    # citations of symbols the code no longer defines.
    assert "I2" in posture
    assert "REPOACH_RUNNER" in posture
    assert "REPOACH_REVIEW_RUNNER" in posture
