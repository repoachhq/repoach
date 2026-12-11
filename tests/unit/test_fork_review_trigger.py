"""SP-FORK-REVIEW-TRIGGER (S7) tests for auto-review.yml.

`.github/workflows/*` is bot-forbidden and has no runtime test, so these
parse the committed workflow, then substitute the GitHub expressions in the
gate step's shell script and execute it with bash to prove behavior: on a
fork PR only a `/repoach review` comment sets proceed=true; anything else is
a no-op that skips every step up to the LLM proxy.  Same-repo PRs and
non-comment events are untouched.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import yaml

_WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "auto-review.yml"

GATE_STEP = "Require /repoach review on fork issue_comment"
GATED_STEPS = [
    "Checkout PR head (data only)",
    "Materialize job proxy helper",
    "Start LLM proxy sidecar",
    "Run review-bot team",
]


def _review_steps() -> list[dict]:
    workflow = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))
    return workflow["jobs"]["review"]["steps"]


def _step_names() -> list[str]:
    return [str(step.get("name", "")) for step in _review_steps()]


def _gate_step() -> dict:
    for step in _review_steps():
        if step.get("name") == GATE_STEP:
            return step
    raise AssertionError(f"review job has no step named {GATE_STEP!r}")


def _rendered_script(event_name: str, is_cross_repository: str, comment_body: str) -> str:
    script = _gate_step()["run"]
    script = script.replace("${{ github.event_name }}", event_name)
    script = script.replace("${{ steps.pr.outputs.is_cross_repository }}", is_cross_repository)
    script = script.replace("${{ github.event.comment.body }}", comment_body)
    assert "${{" not in script
    return script


def _run_gate(event_name: str, is_cross_repository: str, comment_body: str) -> bool:
    script = _rendered_script(event_name, is_cross_repository, comment_body)
    import tempfile

    with tempfile.NamedTemporaryFile("r+") as out:
        env = {"COMMENT_BODY": comment_body, "PATH": "/usr/bin:/bin", "GITHUB_OUTPUT": out.name}
        proc = subprocess.run(
            ["bash", "-c", script + '\ncat "$GITHUB_OUTPUT"'],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        return "proceed=true" in proc.stdout


def test_workflow_yaml_parses() -> None:
    workflow = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))
    assert "review" in workflow["jobs"]


def test_gate_step_positioned_after_resolve_before_proxy() -> None:
    names = _step_names()
    assert GATE_STEP in names
    assert names.index(GATE_STEP) > names.index("Resolve PR number")
    assert names.index(GATE_STEP) < names.index("Start LLM proxy sidecar")


def test_expensive_steps_are_gated() -> None:
    steps = _review_steps()
    by_name = {str(s.get("name", "")): s for s in steps}
    for name in GATED_STEPS:
        assert by_name[name].get("if") == "steps.gate.outputs.proceed == 'true'", name


def test_fork_ordinary_comment_is_noop() -> None:
    assert _run_gate("issue_comment", "true", "Thanks!") is False


def test_fork_review_command_proceeds() -> None:
    assert _run_gate("issue_comment", "true", "/repoach review please") is True
    assert _run_gate("issue_comment", "true", "   /repoach review") is True


def test_same_repo_comment_unaffected() -> None:
    assert _run_gate("issue_comment", "false", "Thanks!") is True


def test_non_comment_events_unaffected() -> None:
    assert _run_gate("pull_request", "true", "") is True
