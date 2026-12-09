"""Verdicts ``scripts/safe_merge.sh`` dispatches on (SP-SAFE-MERGE-NAMES-AN-ALREADY-MERGED-PR).

``repoach review gate`` exits 0 both when the gate is satisfied and when
the pull request is already merged, and a merged pull request's branch
may be gone by the time the script checks its head. The script used to
read every exit 0 as merge-ready and every missing branch as a stale
head. This module reads the gate's output, or the pull request's state,
and names one verdict word the script switches on, so every rule that
decides lives here, under unit tests, and the shell only dispatches.

Run as ``python -m repoach.review.safe_merge_verdict gate --pr <N> --rc
<rc>`` (gate stdout on stdin) or ``... pr-state --pr <N>
[--passed-through <k> | --failed-step <step>]`` (the stdout of
``gh pr view --json state,mergedAt,mergeCommit,mergedBy`` on stdin).
The first stdout line is the verdict word, the next ones are the lines
the script prints. The exit code is 0 whatever the verdict.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel

from ..core.logging import get_logger, route_default_logs_to_stderr
from .auto_merge import OUTCOME_ALREADY_MERGED, UNEVALUATED_OUTCOMES

_log = get_logger(__name__)

VerdictWord = Literal["merge-ready", "already-merged", "refused", "unevaluable"]
StateWord = Literal["already-merged", "closed", "not-merged", "unevaluable"]

GATE_REFUSED_RC = 5
"""Exit code of ``repoach review gate`` when the gate refuses the merge."""

UNKNOWN = "unknown"
"""What a fact the gate did not read is printed as."""

_FACT_KNOWN_FLAGS: dict[str, str] = {
    "spec_covered": "spec_coverage_known",
    "review_complete": "review_integrity_known",
    "unresolved_threads": "threads_read",
}
"""A fact mapped to the flag that says whether the gate read it."""

_FLAG_KEYS: frozenset[str] = frozenset(_FACT_KNOWN_FLAGS.values())
"""The flags themselves, left out of the printed facts."""


class SafeMergeVerdict(BaseModel):
    """One verdict word and the lines the script prints with it.

    Attributes:
        word: The word the script dispatches on.
        lines: Human lines, printed as they are.
    """

    word: VerdictWord | StateWord
    lines: list[str] = []

    def render(self) -> str:
        """Return the word on the first line, then the lines."""
        return "\n".join([self.word, *self.lines])


def _decode_object(stdout: str) -> dict[str, object] | None:
    """Return the JSON object in ``stdout``, or ``None`` when there is none."""
    try:
        decoded = json.loads(stdout)
    except ValueError as exc:
        _log.warning("safe_merge_verdict.undecodable_output", error=str(exc), length=len(stdout))
        return None
    return decoded if isinstance(decoded, dict) else None


def facts_line(payload: Mapping[str, object]) -> str:
    """Return the ``head=… facts=…`` line, unread facts shown as ``unknown``.

    Args:
        payload: The decoded ``repoach review gate`` JSON.

    Returns:
        The line, with every fact ``unknown`` for an outcome that read
        none, and a fact whose known-flag is false ``unknown`` otherwise.
    """
    raw_facts = payload.get("facts")
    facts: Mapping[str, object] = raw_facts if isinstance(raw_facts, dict) else {}
    unevaluated = payload.get("outcome") in UNEVALUATED_OUTCOMES
    shown: dict[str, object] = {}
    for key, value in facts.items():
        if key in _FLAG_KEYS:
            continue
        flag = _FACT_KNOWN_FLAGS.get(key)
        read = not unevaluated and (flag is None or facts.get(flag) is True)
        shown[key] = value if read else UNKNOWN
    head = payload.get("head_sha")
    head_text = head[:12] if isinstance(head, str) and head else "?"
    return f"  head={head_text}  facts={json.dumps(shown)}"


def _one_line(text: str) -> str:
    """Return ``text`` with every run of whitespace, newlines included, as one space."""
    return " ".join(text.split())


def _first_reason(payload: Mapping[str, object]) -> str:
    """Return the gate's first reason, or the outcome when it gave none, on one line."""
    reasons = payload.get("reasons")
    if isinstance(reasons, list) and reasons and isinstance(reasons[0], str):
        return _one_line(reasons[0])
    return _one_line(str(payload.get("outcome")))


def gate_verdict(stdout: str, rc: int, *, pr_number: int) -> SafeMergeVerdict:
    """Name what one ``repoach review gate`` run means for the merge.

    Args:
        stdout: The gate's stdout.
        rc: The gate's exit code.
        pr_number: The pull request, for the printed lines.

    Returns:
        ``merge-ready`` for exit 0 with ``merge`` true; ``already-merged``
        for exit 0 with outcome ``ALREADY_MERGED``; ``refused`` for exit
        5; ``unevaluable`` for anything else, which the script retries and
        then fails on.

        The ``already-merged`` verdict has a fixed layout the script reads
        by position: the word, then exactly one message line (``PR #<N>
        already merged (<reason>)``, the reason's whitespace and newline
        runs collapsed to one space), then the facts line, which
        ``json.dumps`` keeps on one line.
    """
    payload = _decode_object(stdout)
    if rc == GATE_REFUSED_RC:
        if payload is None:
            return SafeMergeVerdict(word="refused", lines=[stdout])
        reasons = payload.get("reasons")
        listed = reasons if isinstance(reasons, list) else []
        return SafeMergeVerdict(
            word="refused",
            lines=[*(f"    - {reason}" for reason in listed), facts_line(payload)],
        )
    if rc != 0 or payload is None:
        return SafeMergeVerdict(word="unevaluable", lines=[f"gate rc={rc}, output not a merge"])
    if payload.get("merge") is True:
        return SafeMergeVerdict(word="merge-ready", lines=[facts_line(payload)])
    if payload.get("outcome") == OUTCOME_ALREADY_MERGED:
        return SafeMergeVerdict(
            word="already-merged",
            lines=[
                f"PR #{pr_number} already merged ({_first_reason(payload)})",
                facts_line(payload),
            ],
        )
    return SafeMergeVerdict(
        word="unevaluable",
        lines=[f"gate exited 0 with merge={payload.get('merge')} outcome={payload.get('outcome')}"],
    )


def _nested_text(payload: Mapping[str, object], key: str, field: str) -> str | None:
    """Return ``payload[key][field]`` when it is a non-empty string."""
    nested = payload.get(key)
    if not isinstance(nested, dict):
        return None
    value = nested.get(field)
    return value if isinstance(value, str) and value else None


@dataclass(frozen=True)
class PassedThrough:
    """The winning merge landed after the local gate steps ``1-<steps>`` passed.

    Attributes:
        steps: The last local-gate step reached; at least 1.
        skipped: Steps at or below ``steps`` that never ran (``--skip-review``).
        lint_only: Whether step 3 ran lint-only (``--skip-tests``).

    Raises:
        ValueError: When ``steps`` is less than 1.
    """

    steps: int
    skipped: tuple[int, ...] = ()
    lint_only: bool = False

    def __post_init__(self) -> None:
        """Reject a step count below 1."""
        if self.steps < 1:
            raise ValueError("passed_through must be >= 1")


@dataclass(frozen=True)
class FailedAt:
    """The script exited non-zero at ``step`` and the pull request was found merged.

    Attributes:
        step: The step label (``[k/7] <label>``); an empty string means the
            local gate was not reached.
    """

    step: str


def _ranges(numbers: Sequence[int]) -> str:
    """Render sorted step numbers as ``1-3 and 6``."""
    runs: list[list[int]] = []
    for number in numbers:
        if runs and runs[-1][1] == number - 1:
            runs[-1][1] = number
        else:
            runs.append([number, number])
    parts = [str(a) if a == b else f"{a}-{b}" for a, b in runs]
    if len(parts) <= 2:
        return " and ".join(parts)
    return ", ".join(parts[:-1]) + f" and {parts[-1]}"


def _passed_through_text(outcome: PassedThrough) -> str:
    """Name the steps that passed and the ones that did not run."""
    skipped = sorted(step for step in set(outcome.skipped) if step <= outcome.steps)
    passed = [step for step in range(1, outcome.steps + 1) if step not in skipped]
    text = f"local gate steps {_ranges(passed)} passed"
    if outcome.lint_only and outcome.steps >= 3:
        text += "; step 3 lint-only (--skip-tests)"
    if skipped:
        text += f"; steps {_ranges(skipped)} skipped (--skip-review)"
    return text


StateOutcome = PassedThrough | FailedAt
"""How the local gate ended; ``None`` at the call site means a plain state read."""


def pr_state_verdict(
    stdout: str,
    *,
    pr_number: int,
    outcome: StateOutcome | None = None,
) -> SafeMergeVerdict:
    """Name whether the pull request is already merged.

    Args:
        stdout: The output of ``gh pr view --json
            state,mergedAt,mergeCommit,mergedBy``.
        pr_number: The pull request, for the printed line.
        outcome: ``PassedThrough`` renders ``local gate steps 1-<k>
            passed``; ``FailedAt`` renders ``local gate failed at
            <step>`` (an empty step renders ``local gate not reached``);
            ``None`` renders the plain line.

    Returns:
        ``already-merged`` with the single operator-facing line naming
        actor and commit (``unknown`` for a missing actor or commit)
        when the state is ``MERGED``; ``closed`` with ``PR #<N> was
        closed without merge`` when the state is ``CLOSED``;
        ``not-merged`` for any other state; ``unevaluable`` when the
        output carries no state.
    """
    payload = _decode_object(stdout)
    state = payload.get("state") if payload is not None else None
    if payload is None or not isinstance(state, str):
        return SafeMergeVerdict(word="unevaluable", lines=["PR state unreadable"])
    if state == "CLOSED":
        return SafeMergeVerdict(word="closed", lines=[f"PR #{pr_number} was closed without merge"])
    if state != "MERGED":
        return SafeMergeVerdict(word="not-merged", lines=[f"PR #{pr_number} state is {state}"])
    actor = _nested_text(payload, "mergedBy", "login") or UNKNOWN
    commit = _nested_text(payload, "mergeCommit", "oid")
    sha7 = commit[:7] if commit else UNKNOWN
    if isinstance(outcome, FailedAt):
        step_text = _one_line(outcome.step)
        suffix = f"local gate failed at {step_text}" if step_text else "local gate not reached"
        line = (
            f"PR #{pr_number} merged by {actor} at {sha7} before the local gate finished; {suffix}"
        )
    elif isinstance(outcome, PassedThrough):
        line = f"PR #{pr_number} merged by {actor} at {sha7}; {_passed_through_text(outcome)}"
    else:
        line = f"PR #{pr_number} already merged by {actor} at {sha7}"
    return SafeMergeVerdict(word="already-merged", lines=[line])


def main(argv: Sequence[str] | None = None) -> int:
    """Read stdin, print the verdict word and its lines.

    Args:
        argv: ``gate --pr <N> --rc <rc>`` or ``pr-state --pr <N>
            [--passed-through <k> | --failed-step <step>]``.

    Returns:
        0; the verdict is the first stdout line. Logs go to stderr, so
        stdout carries the verdict alone.
    """
    route_default_logs_to_stderr()
    parser = argparse.ArgumentParser(prog="python -m repoach.review.safe_merge_verdict")
    sub = parser.add_subparsers(dest="command", required=True)
    gate = sub.add_parser("gate")
    gate.add_argument("--pr", type=int, required=True)
    gate.add_argument("--rc", type=int, required=True)
    state = sub.add_parser("pr-state")
    state.add_argument("--pr", type=int, required=True)
    state_mode = state.add_mutually_exclusive_group()
    state_mode.add_argument("--passed-through", type=int, default=None)
    state.add_argument("--skipped-steps", type=str, default="")
    state.add_argument("--lint-only-step3", action="store_true")
    state_mode.add_argument("--failed-step", type=str, default=None)
    args = parser.parse_args(argv)
    stdin = sys.stdin.read()
    if args.command == "gate":
        verdict = gate_verdict(stdin, args.rc, pr_number=args.pr)
    else:
        outcome: StateOutcome | None = None
        if args.passed_through is not None:
            skipped = tuple(int(item) for item in args.skipped_steps.split(",") if item)
            outcome = PassedThrough(
                args.passed_through, skipped=skipped, lint_only=args.lint_only_step3
            )
        elif args.failed_step is not None:
            outcome = FailedAt(args.failed_step)
        verdict = pr_state_verdict(stdin, pr_number=args.pr, outcome=outcome)
    print(verdict.render())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
