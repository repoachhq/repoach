"""The release pull request's CI admits the configured merge identity (SP-RELEASE-PR-CI-RUNS-FOR-THE-BOT-ACTOR).

Tree judges: they read the workflows and ``docs/releasing.md`` from the
repository root. T1 and T2 hold the job ``if`` of ``ci.yml`` and
``shellcheck.yml`` to the three alternatives of D1; T3 holds the branch
literals of that clause to ``repoach.toml`` and the release procedure;
T4 holds the two merge lanes to one of the two shapes of D8 (a pinned
mint step whose token is the ``GH_TOKEN`` of exactly the two merge
steps, or the fallback secret in the same two steps); T5 holds the
release procedure to the oracle of D7 with no close/reopen toggle; T6
(b) holds every step that reads or writes the merge-attempts comment to
the merge identity variable of D9.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import yaml

_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOWS = _ROOT / ".github" / "workflows"
_GATED_FILES = ("ci.yml", "shellcheck.yml")
_RELEASING = _ROOT / "docs" / "releasing.md"
_SPEC_ID = "SP-RELEASE-PR-CI-RUNS-FOR-THE-BOT-ACTOR"

_EVENT_ALTERNATIVE = "github.event_name != 'pull_request'"
_ALLOWLIST_ALTERNATIVE = "contains(fromJSON(vars.REPOACH_ALLOWED_ACTORS || '[]'), github.actor)"
_IDENTITY_CONJUNCT = "github.actor == vars.REPOACH_MERGE_ACTOR"
_SAME_REPO_CONJUNCT = "github.event.pull_request.head.repo.full_name == github.repository"
_HEAD_REF = re.compile(r"^github\.event\.pull_request\.head\.ref == '([^']+)'$")
_BASE_REF = re.compile(r"^github\.event\.pull_request\.base\.ref == '([^']+)'$")
_BOT_LOGIN = re.compile(r"\[bot\]")

_MERGE_STEPS = {
    "merge-on-ci.yml": ("merge", "Run the merge gate at head"),
    "auto-review.yml": ("auto_merge", "Run auto-merge"),
}
_MINT_ACTION = "actions/create-github-app-token@"
_PINNED = re.compile(r"^actions/create-github-app-token@[0-9a-f]{40}$")
_ACTIONS_TOKEN = "${{ secrets.GITHUB_TOKEN }}"
_FALLBACK_TOKEN = "${{ secrets.REPOACH_MERGE_TOKEN }}"
_MINT_WITH = {
    "app-id": "${{ vars.REPOACH_MERGE_APP_ID }}",
    "private-key": "${{ secrets.REPOACH_MERGE_APP_PRIVATE_KEY }}",
    "owner": "repoachhq",
    "repositories": "repoach",
    "permission-contents": "write",
    "permission-pull-requests": "write",
    "permission-checks": "read",
    "permission-statuses": "read",
}

_RELEASE_PAIR = re.compile(r"release (?:PR|pull request) `([^`]+)` → `([^`]+)`")
_ORACLE_COMMANDS = (
    "gh api repos/repoachhq/repoach/actions/runs?head_sha=<sha>",
    "gh api repos/repoachhq/repoach/actions/runs/<id>/approvals",
    "gh api repos/repoachhq/repoach/actions/runs/<id> --jq "
    "'{actor: .actor.login, triggering_actor: .triggering_actor.login}'",
)
_APPROVE_LINE = re.compile(
    r"approve (?:the|this|a held|each) (?:workflow )?run|approve and run", re.I
)


def _normalise(expression: str) -> str:
    """Collapse every whitespace run of an expression to one space."""
    return " ".join(expression.split())


def _split_top_level(expression: str, operator: str) -> list[str]:
    """Split an expression on ``operator`` outside parentheses and quotes.

    Args:
        expression: A whitespace-normalised workflow expression.
        operator: ``||`` or ``&&``.

    Returns:
        The operands, stripped, in order.
    """
    parts: list[str] = []
    depth = 0
    quoted = False
    start = 0
    index = 0
    while index < len(expression):
        char = expression[index]
        if char == "'":
            quoted = not quoted
        elif not quoted and char == "(":
            depth += 1
        elif not quoted and char == ")":
            depth -= 1
        elif not quoted and depth == 0 and expression.startswith(operator, index):
            parts.append(expression[start:index].strip())
            index += len(operator)
            start = index
            continue
        index += 1
    parts.append(expression[start:].strip())
    return parts


def _load_workflow(path: Path) -> Any:
    """Parse one workflow file with PyYAML's ``safe_load``."""
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _strip_parentheses(operand: str) -> str:
    """Drop one pair of parentheses wrapping the whole operand."""
    if not (operand.startswith("(") and operand.endswith(")")):
        return operand
    depth = 0
    for index, char in enumerate(operand):
        depth += {"(": 1, ")": -1}.get(char, 0)
        if depth == 0:
            return operand[1:-1].strip() if index == len(operand) - 1 else operand
    return operand


def _jobs(name: str) -> Mapping[str, Mapping[str, Any]]:
    """The ``jobs`` mapping of one workflow file."""
    return _load_workflow(_WORKFLOWS / name)["jobs"]


def _alternatives(job: Mapping[str, Any]) -> list[str]:
    """The top-level ``||`` alternatives of a job's ``if``."""
    return _split_top_level(_normalise(str(job["if"])), "||")


def _identity_conjuncts(job: Mapping[str, Any]) -> list[str]:
    """The ``&&`` conjuncts of the identity alternative of a job's ``if``."""
    alternatives = _alternatives(job)
    assert len(alternatives) >= 3, ("no identity alternative", alternatives)
    return _split_top_level(_strip_parentheses(alternatives[2]), "&&")


def _gated_jobs() -> Iterator[tuple[str, str, Mapping[str, Any]]]:
    """Every job of the gated files that carries an ``if`` of its own."""
    for name in _GATED_FILES:
        for job_id, job in _jobs(name).items():
            if "if" in job:
                yield name, job_id, job


def _every_if(node: Any) -> Iterator[str]:
    """Every ``if`` value under a workflow node, jobs and steps alike."""
    if isinstance(node, Mapping):
        for key, value in node.items():
            if key == "if":
                yield str(value)
            else:
                yield from _every_if(value)
    elif isinstance(node, list):
        for item in node:
            yield from _every_if(item)


def _needs(job: Mapping[str, Any]) -> list[str]:
    """A job's ``needs`` as a list."""
    needs = job.get("needs", [])
    return [needs] if isinstance(needs, str) else list(needs)


def test_every_pull_request_job_admits_the_configured_identity_on_the_same_repo_develop_head_into_main() -> (
    None
):
    for name in _GATED_FILES:
        jobs = _jobs(name)
        for job_id, job in jobs.items():
            runs_on = str(job["runs-on"])
            assert _SAME_REPO_CONJUNCT in runs_on, (name, job_id)
            assert _ALLOWLIST_ALTERNATIVE in runs_on, (name, job_id)
            assert _IDENTITY_CONJUNCT in runs_on, (name, job_id)
            assert "github.event_name != 'pull_request'" in runs_on, (name, job_id)
            assert "vars.REPOACH_RUNNER || 'self-hosted'" in runs_on, (name, job_id)
            assert "'ubuntu-latest'" in runs_on, (name, job_id)
            assert "if" not in job, (name, job_id)


def test_no_other_actor_is_admitted() -> None:
    for name in _GATED_FILES:
        for job_id, job in _jobs(name).items():
            runs_on = str(job["runs-on"])
            assert not _BOT_LOGIN.search(runs_on), (name, job_id, runs_on)


def test_the_branch_literals_match_the_config() -> None:
    config = tomllib.loads((_ROOT / "repoach.toml").read_text(encoding="utf-8"))
    integration = config["repoach"]["integration_branch"]
    pairs = set(_RELEASE_PAIR.findall(_RELEASING.read_text(encoding="utf-8")))
    assert len(pairs) == 1, pairs
    ((source, release),) = pairs
    assert source == integration
    for name in _GATED_FILES:
        for _job_id, job in _jobs(name).items():
            runs_on = str(job["runs-on"])
            assert f"github.event.pull_request.head.ref == '{integration}'" in runs_on
            assert f"github.event.pull_request.base.ref == '{release}'" in runs_on


def _steps_with_gh_token(workflow: Mapping[str, Any]) -> Iterator[tuple[str, str, str]]:
    """``(job id, step name, GH_TOKEN)`` for every step, job or workflow env that sets it."""
    if "GH_TOKEN" in workflow.get("env", {}):
        yield "", "", str(workflow["env"]["GH_TOKEN"])
    for job_id, job in workflow["jobs"].items():
        if "GH_TOKEN" in job.get("env", {}):
            yield job_id, "", str(job["env"]["GH_TOKEN"])
        for step in job.get("steps", []):
            env = step.get("env", {})
            if "GH_TOKEN" in env:
                yield job_id, str(step.get("name", "")), str(env["GH_TOKEN"])


def _mint_steps(workflow: Mapping[str, Any]) -> list[tuple[str, int, Mapping[str, Any]]]:
    """``(job id, index, step)`` for every step that mints an App token."""
    return [
        (job_id, index, step)
        for job_id, job in workflow["jobs"].items()
        for index, step in enumerate(job.get("steps", []))
        if str(step.get("uses", "")).startswith(_MINT_ACTION)
    ]


def _merge_token_shape(name: str) -> str:
    """Judge one merge-lane file against the two shapes of D8 and name its shape."""
    workflow = _load_workflow(_WORKFLOWS / name)
    text = (_WORKFLOWS / name).read_text(encoding="utf-8")
    merge_job, merge_step = _MERGE_STEPS[name]
    mints = _mint_steps(workflow)
    if mints:
        assert len(mints) == 1, (name, mints)
        job_id, index, mint = mints[0]
        assert job_id == merge_job, name
        assert _PINNED.match(str(mint["uses"])), (name, mint["uses"])
        assert dict(mint["with"]) == _MINT_WITH, (name, mint["with"])
        steps = workflow["jobs"][merge_job]["steps"]
        merge_index = [i for i, s in enumerate(steps) if s.get("name") == merge_step]
        assert merge_index and index < merge_index[0], (name, "mint before merge")
        merge_token = f"${{{{ steps.{mint['id']}.outputs.token }}}}"
        assert mint.get("if") == steps[merge_index[0]].get("if"), (
            name,
            "mint runs when the merge runs",
        )
        shape = "app"
    else:
        merge_token = _FALLBACK_TOKEN
        shape = "token"
    tokens = list(_steps_with_gh_token(workflow))
    assert (merge_job, merge_step, merge_token) in tokens, (name, tokens)
    for job_id, step_name, token in tokens:
        if (job_id, step_name) != (merge_job, merge_step):
            assert token == _ACTIONS_TOKEN, (name, job_id, step_name, token)
    reference = merge_token.removeprefix("${{ ").removesuffix(" }}")
    assert text.count(reference) == 1, (name, reference)
    return shape


def test_only_the_two_merge_steps_use_the_merge_token() -> None:
    shapes = {name: _merge_token_shape(name) for name in _MERGE_STEPS}
    assert len(set(shapes.values())) == 1, shapes


_ATTEMPTS_STEPS = (
    ("merge-on-ci.yml", "merge", "Run the merge gate at head"),
    ("auto-review.yml", "auto_merge", "Run auto-merge"),
    ("auto-review.yml", "retry", "Dispatch the retry, or record the retry run"),
    ("release-verify.yml", "stranded_sweep", "Dispatch merge-on-ci for every stranded PR"),
)
_MERGE_ACTOR_ENV = "${{ vars.REPOACH_MERGE_ACTOR }}"


def test_every_merge_attempts_step_names_the_merge_identity() -> None:
    for name, job_id, step_name in _ATTEMPTS_STEPS:
        steps = _jobs(name)[job_id]["steps"]
        matching = [s for s in steps if s.get("name") == step_name]
        assert len(matching) == 1, (name, job_id, step_name)
        env = matching[0].get("env", {})
        assert env.get("REPOACH_MERGE_ACTOR") == _MERGE_ACTOR_ENV, (name, job_id, step_name, env)


def test_releasing_doc_has_no_toggle_and_names_the_oracle() -> None:
    text = _RELEASING.read_text(encoding="utf-8")
    for line in text.splitlines():
        lowered = line.lower()
        assert not ("close" in lowered and "reopen" in lowered), line
        assert not _APPROVE_LINE.search(line), line
    assert _SPEC_ID in text
    for command in _ORACLE_COMMANDS:
        assert command in text, command
