"""SP-PYPI-RELEASE G2: the PR wheel smoke in ``ci.yml`` and ``scripts/wheel_smoke.sh``."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import yaml

_ROOT = Path(__file__).resolve().parents[2]
_CI = _ROOT / ".github" / "workflows" / "ci.yml"
_SCRIPT = _ROOT / "scripts" / "wheel_smoke.sh"


def _jobs() -> dict:
    return yaml.safe_load(_CI.read_text(encoding="utf-8"))["jobs"]


def _step(job: dict, name: str) -> dict:
    matches = [s for s in job["steps"] if s.get("name") == name]
    assert len(matches) == 1, name
    return matches[0]


def _checkout(job: dict) -> dict:
    """Return a job's one checkout step, the first after its ``Selection`` notice.

    Args:
        job: A ``ci.yml`` job gated by SP-CI-JOBS-NO-OP-WHEN-NOT-AFFECTED.

    Returns:
        The step at index 1, asserted to use ``actions/checkout``.
    """
    assert job["steps"][0]["name"] == "Selection"
    checkout = job["steps"][1]
    assert str(checkout.get("uses", "")).startswith("actions/checkout@"), checkout.get("name")
    return checkout


def test_ci_builds_the_wheel_once_with_the_full_history() -> None:
    build = _jobs()["wheel-build"]
    assert _checkout(build)["with"]["fetch-depth"] == 0
    run = _step(build, "Build sdist + wheel")["run"]
    assert "python -m build --sdist --wheel" in run
    assert "twine check dist/*" in run


def test_ci_smokes_the_built_wheel_on_both_pythons() -> None:
    job = _jobs()["wheel-smoke"]
    assert job["name"] == "wheel-smoke (${{ matrix.python-version }})"
    assert job["needs"] == ["gate", "wheel-build"]
    assert job["strategy"]["matrix"]["python-version"] == ["3.11", "3.13"]
    run = _step(job, "pipx install the wheel and run it outside the checkout")["run"]
    assert "scripts/wheel_smoke.sh" in run
    assert "dist/repoach-*.whl" in run


def test_ci_wheel_jobs_share_the_trust_routing_of_gate_and_test() -> None:
    """SP-FORK-CI-HOSTED-RUNNER: the wheel jobs route exactly like ``gate`` and ``test``.

    The trust predicate lives in ``runs-on``, so an untrusted pull request runs
    on ``ubuntu-latest`` instead of being skipped. One job with a different
    expression would send that pull request's code to the self-hosted runner,
    and a job-level ``if`` would skip a required check again.
    """
    jobs = _jobs()
    routing = jobs["test"]["runs-on"]
    assert "github.event.pull_request.head.repo.full_name == github.repository" in routing
    assert "'ubuntu-latest'" in routing
    for job_id in ("gate", "test", "wheel-build", "wheel-smoke"):
        assert jobs[job_id]["runs-on"] == routing, job_id
        assert "if" not in jobs[job_id], job_id


def test_ci_actions_are_pinned_to_a_commit_sha() -> None:
    sha_pin = re.compile(r"^[^@]+@[0-9a-f]{40}(\s+#.*)?$")
    for line in _CI.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith("uses:") or stripped.startswith("- uses:"):
            ref = stripped.split("uses:", 1)[1].strip()
            assert sha_pin.match(ref), f"action not pinned to a 40-hex SHA: {ref}"


def _smoke(*args: str) -> subprocess.CompletedProcess[str]:
    bash = shutil.which("bash")
    assert bash is not None
    return subprocess.run([bash, str(_SCRIPT), *args], capture_output=True, text=True, check=False)


def test_smoke_script_refuses_missing_arguments() -> None:
    done = _smoke()
    assert done.returncode == 2
    assert "usage:" in done.stderr


def test_smoke_script_refuses_a_missing_wheel(tmp_path: Path) -> None:
    done = _smoke("--python", "python3", str(tmp_path / "repoach-0.1.0-py3-none-any.whl"))
    assert done.returncode == 2
    assert "no such wheel" in done.stderr


def test_smoke_script_needs_an_expected_version_for_a_requirement() -> None:
    done = _smoke("--python", "python3", "repoach==0.1.0")
    assert done.returncode == 2
    assert "--expect is required" in done.stderr


def test_smoke_script_checks_the_four_commands_and_the_pin() -> None:
    text = _SCRIPT.read_text(encoding="utf-8")
    for needle in (
        '"$repoach" --version',
        '"$repoach" --help',
        '"$repoach" doctor',
        '"$repoach" init --ci gitlab --print',
        'REPOACH_INSTALL: \\"repoach==$expect\\"',
        "version mismatch: wheel",
    ):
        assert needle in text, needle


def test_smoke_script_makes_its_scratch_tree_private_before_creating_it() -> None:
    """pipx >= 1.19 refuses a PIPX_HOME whose path is group- or other-writable.

    A runner with umask 002 made ``$work/pipx/venvs`` 0775 and every
    wheel-smoke run failed with "Another account can change"; the script
    sets ``umask 077`` before ``mktemp -d`` and every ``mkdir``.
    """
    lines = [line.strip() for line in _SCRIPT.read_text(encoding="utf-8").splitlines()]
    assert "umask 077" in lines
    umask_at = lines.index("umask 077")
    creators = [i for i, line in enumerate(lines) if "mktemp" in line or line.startswith("mkdir")]
    assert creators
    assert all(umask_at < i for i in creators)


def test_no_workflow_checks_out_a_sparse_tree() -> None:
    for path in sorted((_ROOT / ".github" / "workflows").glob("*.yml")):
        assert "sparse-checkout" not in path.read_text(encoding="utf-8"), path.name


def test_wheel_jobs_check_out_a_clean_tree() -> None:
    jobs = _jobs()
    for name in ("wheel-build", "wheel-smoke"):
        checkout = _checkout(jobs[name])
        assert str(checkout["uses"]).startswith("actions/checkout@"), name
        assert checkout["with"]["clean"] is True, name
