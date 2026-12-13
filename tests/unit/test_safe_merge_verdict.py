"""SP-SAFE-MERGE-NAMES-AN-ALREADY-MERGED-PR AC1, AC2, AC13, AC17, AC28, AC30, AC31 — the verdicts safe_merge dispatches on.

The payloads are the shapes ``repoach review gate`` prints
(``src/repoach/cli/review_cmds.py``) and ``gh pr view --json
state,mergedAt,mergeCommit,mergedBy`` returns. The AC13 tests drive the
real ``evaluate_merge_gate`` behind a GitLab boundary fake.
"""

from __future__ import annotations

import io
import json
import sqlite3
from pathlib import Path

import pytest

from repoach.forge.gitlab import GitLabForge
from repoach.forge.runner import CommandResult
from repoach.review.auto_merge import (
    OUTCOME_ALREADY_MERGED,
    OUTCOME_SKIP_LEDGER_SKEW,
    OUTCOME_SKIP_STALE_HEAD,
    UNEVALUATED_OUTCOMES,
    _unknown_facts,
    evaluate_merge_gate,
)
from repoach.review.ledger_format import stamp
from repoach.review.persistence import init_schema
from repoach.review.safe_merge_verdict import (
    FailedAt,
    PassedThrough,
    facts_line,
    gate_verdict,
    main,
    pr_state_verdict,
)

_HEAD = "0123456789abcdef0123456789abcdef01234567"

_EVALUATED_FACTS: dict[str, object] = {
    "ci_green": True,
    "open_blocking_findings": 0,
    "spec_coverage": "not_applicable",
    "spec_covered": True,
    "spec_coverage_known": True,
    "review_complete": True,
    "review_integrity_known": True,
    "unresolved_threads": 0,
    "threads_read": True,
}

_UNKNOWN_FACTS: dict[str, object] = {
    "ci_green": False,
    "open_blocking_findings": 0,
    "spec_coverage": "not_applicable",
    "spec_covered": False,
    "spec_coverage_known": False,
    "review_complete": False,
    "review_integrity_known": False,
    "unresolved_threads": 0,
    "threads_read": False,
}


def _payload(outcome: str, *, merge: bool, reasons: list[str], facts: dict[str, object]) -> str:
    return json.dumps(
        {
            "pr_number": 396,
            "outcome": outcome,
            "head_sha": _HEAD,
            "merge": merge,
            "reasons": reasons,
            "facts": facts,
        }
    )


def _shown_facts(line: str) -> dict[str, object]:
    return json.loads(line.split("facts=", 1)[1])


def test_satisfied_payload_is_merge_ready_with_its_facts() -> None:
    verdict = gate_verdict(
        _payload("APPROVE", merge=True, reasons=[], facts=_EVALUATED_FACTS), 0, pr_number=396
    )

    assert verdict.word == "merge-ready"
    assert verdict.lines[0].startswith(f"  head={_HEAD[:12]}")
    shown = _shown_facts(verdict.lines[0])
    assert shown == {
        "ci_green": True,
        "open_blocking_findings": 0,
        "spec_coverage": "not_applicable",
        "spec_covered": True,
        "review_complete": True,
        "unresolved_threads": 0,
    }


def test_already_merged_payload_names_the_reason_and_prints_facts_unknown() -> None:
    reason = "ALREADY_MERGED: #396 is already merged into 'develop'"
    verdict = gate_verdict(
        _payload("ALREADY_MERGED", merge=False, reasons=[reason], facts=_UNKNOWN_FACTS),
        0,
        pr_number=396,
    )

    assert verdict.word == "already-merged"
    assert verdict.lines[0] == f"PR #396 already merged ({reason})"
    shown = _shown_facts(verdict.lines[1])
    assert set(shown.values()) == {"unknown"}
    assert "false" not in verdict.lines[1]


def test_already_merged_multi_line_reason_keeps_the_fixed_layout() -> None:
    reason = "ALREADY_MERGED: #396 is already merged\n  into 'develop'\n\tby the lane"
    verdict = gate_verdict(
        _payload("ALREADY_MERGED", merge=False, reasons=[reason], facts=_UNKNOWN_FACTS),
        0,
        pr_number=396,
    )

    rendered = verdict.render().split("\n")
    assert len(rendered) == 3
    assert rendered[0] == "already-merged"
    assert rendered[1] == (
        "PR #396 already merged (ALREADY_MERGED: #396 is already merged into 'develop' by the lane)"
    )
    assert rendered[2].startswith(f"  head={_HEAD[:12]}  facts=")
    assert set(_shown_facts(rendered[2]).values()) == {"unknown"}


def test_refused_payload_lists_its_reasons() -> None:
    verdict = gate_verdict(
        _payload(
            "SKIP_CI_RED",
            merge=False,
            reasons=["ci not green", "1 unresolved review thread(s)"],
            facts={**_EVALUATED_FACTS, "ci_green": False, "unresolved_threads": 1},
        ),
        5,
        pr_number=396,
    )

    assert verdict.word == "refused"
    assert verdict.lines[:2] == ["    - ci not green", "    - 1 unresolved review thread(s)"]
    shown = _shown_facts(verdict.lines[2])
    assert shown["ci_green"] is False
    assert shown["unresolved_threads"] == 1


def test_stale_head_payload_is_refused_with_every_fact_unknown() -> None:
    verdict = gate_verdict(
        _payload(
            "SKIP_STALE_HEAD",
            merge=False,
            reasons=["stale head: api=aaa remote=bbb"],
            facts=_UNKNOWN_FACTS,
        ),
        5,
        pr_number=396,
    )

    assert verdict.word == "refused"
    assert verdict.lines[0] == "    - stale head: api=aaa remote=bbb"
    assert set(_shown_facts(verdict.lines[1]).values()) == {"unknown"}


@pytest.mark.parametrize("rc", [0, 1])
def test_garbage_json_is_unevaluable(rc: int) -> None:
    assert gate_verdict("not json {", rc, pr_number=396).word == "unevaluable"


def test_garbage_json_with_exit_5_is_refused_with_the_raw_output() -> None:
    verdict = gate_verdict("Traceback: boom", 5, pr_number=396)

    assert verdict.word == "refused"
    assert verdict.lines == ["Traceback: boom"]


def test_exit_zero_without_merge_true_is_unevaluable() -> None:
    verdict = gate_verdict(
        _payload("SKIP_CI_RED", merge=False, reasons=["ci not green"], facts=_EVALUATED_FACTS),
        0,
        pr_number=396,
    )

    assert verdict.word == "unevaluable"
    assert verdict.lines == ["gate exited 0 with merge=False outcome=SKIP_CI_RED"]


def test_merge_true_with_a_failing_exit_code_is_unevaluable() -> None:
    verdict = gate_verdict(
        _payload("APPROVE", merge=True, reasons=[], facts=_EVALUATED_FACTS), 1, pr_number=396
    )

    assert verdict.word == "unevaluable"


def test_unread_facts_of_an_evaluated_gate_are_unknown() -> None:
    line = facts_line(
        {
            "outcome": "APPROVE",
            "head_sha": _HEAD,
            "facts": {
                **_EVALUATED_FACTS,
                "spec_covered": False,
                "spec_coverage_known": False,
                "unresolved_threads": 0,
                "threads_read": False,
            },
        }
    )

    shown = _shown_facts(line)
    assert shown["spec_covered"] == "unknown"
    assert shown["unresolved_threads"] == "unknown"
    assert shown["ci_green"] is True
    assert shown["review_complete"] is True


def test_pr_state_merged_names_actor_and_commit() -> None:
    verdict = pr_state_verdict(
        json.dumps(
            {
                "state": "MERGED",
                "mergedAt": "2026-12-08T06:00:00Z",
                "mergeCommit": {"oid": "abcdef1234567890"},
                "mergedBy": {"login": "app/repoach-merge"},
            }
        ),
        pr_number=396,
    )

    assert verdict.word == "already-merged"
    assert verdict.lines == ["PR #396 already merged by app/repoach-merge at abcdef1"]


def test_pr_state_merged_without_actor_or_commit_prints_unknown() -> None:
    verdict = pr_state_verdict(
        json.dumps({"state": "MERGED", "mergedAt": None, "mergeCommit": None, "mergedBy": None}),
        pr_number=396,
    )

    assert verdict.word == "already-merged"
    assert verdict.lines == ["PR #396 already merged by unknown at unknown"]


def test_pr_state_merged_with_passed_through_names_passed_steps() -> None:
    verdict = pr_state_verdict(
        json.dumps(
            {
                "state": "MERGED",
                "mergedAt": "2026-12-09T06:00:00Z",
                "mergeCommit": {"oid": "abcdef1234567890"},
                "mergedBy": {"login": "app/repoach-merge"},
            }
        ),
        pr_number=396,
        outcome=PassedThrough(4),
    )

    assert verdict.word == "already-merged"
    assert verdict.lines == [
        "PR #396 merged by app/repoach-merge at abcdef1; local gate steps 1-4 passed"
    ]


def test_pr_state_merged_with_failed_step_names_step() -> None:
    verdict = pr_state_verdict(
        json.dumps(
            {
                "state": "MERGED",
                "mergedAt": "2026-12-09T06:00:00Z",
                "mergeCommit": {"oid": "abcdef1234567890"},
                "mergedBy": {"login": "app/repoach-merge"},
            }
        ),
        pr_number=396,
        outcome=FailedAt("[3/7] scripts/ci_local.sh"),
    )

    assert verdict.word == "already-merged"
    assert verdict.lines == [
        "PR #396 merged by app/repoach-merge at abcdef1 before the local gate finished;"
        " local gate failed at [3/7] scripts/ci_local.sh"
    ]


def test_pr_state_merged_with_empty_failed_step_names_not_reached() -> None:
    verdict = pr_state_verdict(
        json.dumps(
            {
                "state": "MERGED",
                "mergedAt": "2026-12-09T06:00:00Z",
                "mergeCommit": {"oid": "abcdef1234567890"},
                "mergedBy": {"login": "app/repoach-merge"},
            }
        ),
        pr_number=396,
        outcome=FailedAt(""),
    )

    assert verdict.word == "already-merged"
    assert verdict.lines == [
        "PR #396 merged by app/repoach-merge at abcdef1 before the local gate finished;"
        " local gate not reached"
    ]


@pytest.mark.parametrize("steps", [0, -1])
def test_pr_state_rejects_passed_through_below_one(steps: int) -> None:
    with pytest.raises(ValueError, match=">= 1"):
        pr_state_verdict(
            json.dumps(
                {"state": "MERGED", "mergedAt": None, "mergeCommit": None, "mergedBy": None}
            ),
            pr_number=396,
            outcome=PassedThrough(steps),
        )


def test_main_pr_state_forwards_passed_through_and_failed_step(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    merged = json.dumps(
        {
            "state": "MERGED",
            "mergedAt": "2026-12-09T06:00:00Z",
            "mergeCommit": {"oid": "abcdef1234567890"},
            "mergedBy": {"login": "app/repoach-merge"},
        }
    )

    monkeypatch.setattr("sys.stdin", io.StringIO(merged))
    assert main(["pr-state", "--pr", "396", "--passed-through", "5"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "already-merged",
        "PR #396 merged by app/repoach-merge at abcdef1; local gate steps 1-5 passed",
    ]

    monkeypatch.setattr("sys.stdin", io.StringIO(merged))
    assert main(["pr-state", "--pr", "396", "--failed-step", "[3/7] scripts/ci_local.sh"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "already-merged",
        "PR #396 merged by app/repoach-merge at abcdef1 before the local gate finished;"
        " local gate failed at [3/7] scripts/ci_local.sh",
    ]

    monkeypatch.setattr("sys.stdin", io.StringIO(merged))
    assert main(["pr-state", "--pr", "396", "--failed-step", ""]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "already-merged",
        "PR #396 merged by app/repoach-merge at abcdef1 before the local gate finished;"
        " local gate not reached",
    ]


def test_main_pr_state_rejects_both_passed_through_and_failed_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("{}"))

    with pytest.raises(SystemExit) as excinfo:
        main(["pr-state", "--pr", "396", "--passed-through", "5", "--failed-step", "[3/7] x"])

    assert excinfo.value.code == 2


def test_pr_state_open_is_not_merged() -> None:
    verdict = pr_state_verdict(
        json.dumps({"state": "OPEN", "mergedAt": None, "mergeCommit": None, "mergedBy": None}),
        pr_number=396,
    )

    assert verdict.word == "not-merged"


def test_pr_state_closed_is_closed_without_merge() -> None:
    verdict = pr_state_verdict(
        json.dumps({"state": "CLOSED", "mergedAt": None, "mergeCommit": None, "mergedBy": None}),
        pr_number=396,
    )

    assert verdict.word == "closed"
    assert verdict.lines == ["PR #396 was closed without merge"]


@pytest.mark.parametrize("stdout", ["", "OPEN", "[]", '{"mergedAt": null}'])
def test_pr_state_garbage_is_unevaluable(stdout: str) -> None:
    assert pr_state_verdict(stdout, pr_number=396).word == "unevaluable"


def test_main_prints_the_word_on_the_first_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        "sys.stdin",
        io.StringIO(_payload("APPROVE", merge=True, reasons=[], facts=_EVALUATED_FACTS)),
    )

    assert main(["gate", "--pr", "396", "--rc", "0"]) == 0

    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "merge-ready"
    assert lines[1].startswith("  head=")


def test_main_keeps_the_decode_warning_off_stdout(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("gh: HTTP 502"))

    assert main(["pr-state", "--pr", "396"]) == 0

    captured = capsys.readouterr()
    assert captured.out.splitlines() == ["unevaluable", "PR state unreadable"]
    assert "safe_merge_verdict.undecodable_output" in captured.err


_GATE_SHA = "d" * 40


def _gitlab_forge(tmp_path: Path, *, state: str) -> GitLabForge:
    """A GitLab forge whose ``glab api`` and ``git ls-remote`` answers are scripted.

    The merge request's source branch is gone (``ls-remote`` answers rc 0
    with no output), as it is once the merge request is merged elsewhere.
    """
    mr = {
        "iid": 283,
        "state": state,
        "sha": _GATE_SHA,
        "source_branch": "feat/x",
        "target_branch": "develop",
        "head_pipeline": {"id": 1, "status": "success", "sha": _GATE_SHA},
    }
    glab = tmp_path / "glab"
    glab.write_text("")
    forge = GitLabForge(cwd=tmp_path, glab_path=str(glab), bot_username="bot")

    def spawn(argv: list[str], *, input_data: str | None = None) -> CommandResult:
        if Path(argv[0]).name == "git":
            return CommandResult(0, "", "", argv)
        return CommandResult(0, json.dumps(mr), "", argv)

    forge._spawn = spawn
    return forge


def _skew_the_ledger(db: Path) -> None:
    """Stamp ``db`` with a ledger format newer than this reader's."""
    init_schema(db)
    stamp(db, written_by="9.9.9")
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE ledger_meta SET value = '17' WHERE key = 'format'")


@pytest.mark.parametrize(
    ("state", "skewed", "outcome"),
    [
        ("merged", False, OUTCOME_ALREADY_MERGED),
        ("opened", False, OUTCOME_SKIP_STALE_HEAD),
        ("opened", True, OUTCOME_SKIP_LEDGER_SKEW),
    ],
)
def test_every_unevaluated_outcome_is_a_gate_short_circuit_with_unknown_facts(
    tmp_path: Path, state: str, skewed: bool, outcome: str
) -> None:
    db = tmp_path / "gate.db"
    if skewed:
        _skew_the_ledger(db)
    evaluation = evaluate_merge_gate(
        283,
        forge=_gitlab_forge(tmp_path, state=state),
        db_path=db,
        wait_seconds=0,
        poll_interval=1,
        sleep=lambda _s: None,
        repo_root=tmp_path,
    )

    assert evaluation.ci_gate.outcome_tag == outcome
    assert evaluation.facts == _unknown_facts()
    assert outcome in UNEVALUATED_OUTCOMES


def test_unevaluated_outcomes_hold_only_the_short_circuits() -> None:
    short_circuits = {OUTCOME_ALREADY_MERGED, OUTCOME_SKIP_STALE_HEAD, OUTCOME_SKIP_LEDGER_SKEW}
    assert short_circuits == UNEVALUATED_OUTCOMES


_MERGED_BY_APP = json.dumps(
    {
        "state": "MERGED",
        "mergedAt": "2026-12-09T06:00:00Z",
        "mergeCommit": {"oid": "abcdef1234567890"},
        "mergedBy": {"login": "app/repoach-merge"},
    }
)


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        (
            PassedThrough(5, skipped=(4, 5)),
            "local gate steps 1-3 passed; steps 4-5 skipped (--skip-review)",
        ),
        (
            PassedThrough(6, skipped=(4, 5)),
            "local gate steps 1-3 and 6 passed; steps 4-5 skipped (--skip-review)",
        ),
        (
            PassedThrough(6, skipped=(4, 5), lint_only=True),
            "local gate steps 1-3 and 6 passed; step 3 lint-only (--skip-tests);"
            " steps 4-5 skipped (--skip-review)",
        ),
        (
            PassedThrough(6, lint_only=True),
            "local gate steps 1-6 passed; step 3 lint-only (--skip-tests)",
        ),
        (PassedThrough(3, skipped=(4, 5)), "local gate steps 1-3 passed"),
    ],
)
def test_pr_state_passed_through_names_skipped_and_lint_only_steps(
    outcome: PassedThrough, expected: str
) -> None:
    verdict = pr_state_verdict(_MERGED_BY_APP, pr_number=396, outcome=outcome)

    assert verdict.lines == [f"PR #396 merged by app/repoach-merge at abcdef1; {expected}"]


def test_main_pr_state_forwards_skipped_steps_and_lint_only_flag(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(_MERGED_BY_APP))
    argv = [
        "pr-state",
        "--pr",
        "396",
        "--passed-through",
        "6",
        "--skipped-steps",
        "4,5",
        "--lint-only-step3",
    ]
    assert main(argv) == 0
    assert capsys.readouterr().out.splitlines() == [
        "already-merged",
        "PR #396 merged by app/repoach-merge at abcdef1;"
        " local gate steps 1-3 and 6 passed; step 3 lint-only (--skip-tests);"
        " steps 4-5 skipped (--skip-review)",
    ]


@pytest.mark.parametrize(
    "bad_args",
    [
        pytest.param(["--passed-through", "0"], id="passed-through-zero"),
        pytest.param(["--passed-through", "8"], id="passed-through-eight"),
        pytest.param(["--passed-through", "-1"], id="passed-through-negative"),
        pytest.param(["--passed-through", "x"], id="passed-through-word"),
        pytest.param(["--passed-through", "٤"], id="passed-through-non-ascii-digit"),
        pytest.param(["--passed-through", "6", "--skipped-steps", "4,x"], id="skipped-word"),
        pytest.param(["--passed-through", "6", "--skipped-steps", "0"], id="skipped-zero"),
        pytest.param(["--passed-through", "6", "--skipped-steps", "9"], id="skipped-nine"),
        pytest.param(["--passed-through", "6", "--skipped-steps", "-1"], id="skipped-negative"),
        pytest.param(["--passed-through", "6", "--skipped-steps", ""], id="skipped-empty"),
        pytest.param(["--passed-through", "6", "--skipped-steps", "4,,5"], id="skipped-empty-item"),
        pytest.param(
            ["--passed-through", "6", "--skipped-steps", "4,"], id="skipped-trailing-comma"
        ),
        pytest.param(
            ["--passed-through", "6", "--skipped-steps", "٤"], id="skipped-non-ascii-digit"
        ),
        pytest.param(["--skipped-steps", "4,5"], id="skipped-without-passed-through"),
        pytest.param(["--lint-only-step3"], id="lint-only-without-passed-through"),
        pytest.param(
            ["--failed-step", "[3/7] x", "--lint-only-step3"], id="lint-only-with-failed-step"
        ),
        pytest.param(["--passed-through", "3", "--skipped-steps", "1,2,3"], id="no-passed-step"),
        pytest.param(
            ["--passed-through", "2", "--skipped-steps", "1,2,5"], id="no-passed-step-extra-skip"
        ),
    ],
)
def test_main_pr_state_rejects_bad_input_with_exit_two(
    monkeypatch: pytest.MonkeyPatch, bad_args: list[str]
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(_MERGED_BY_APP))

    with pytest.raises(SystemExit) as excinfo:
        main(["pr-state", "--pr", "396", *bad_args])

    assert excinfo.value.code == 2


@pytest.mark.parametrize("skipped", ["4, 5", "5,4"])
def test_main_pr_state_accepts_spaced_and_unordered_skipped_steps(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    skipped: str,
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(_MERGED_BY_APP))
    argv = ["pr-state", "--pr", "396", "--passed-through", "5", "--skipped-steps", skipped]

    assert main(argv) == 0

    assert capsys.readouterr().out.splitlines() == [
        "already-merged",
        "PR #396 merged by app/repoach-merge at abcdef1;"
        " local gate steps 1-3 passed; steps 4-5 skipped (--skip-review)",
    ]


def _one_printable_line(lines: list[str]) -> str:
    assert len(lines) == 1, lines
    (line,) = lines
    assert all(ord(char) >= 0x20 and ord(char) != 0x7F for char in line), repr(line)
    return line


def test_pr_state_failed_step_collapses_newlines_and_drops_control_characters() -> None:
    verdict = pr_state_verdict(
        _MERGED_BY_APP,
        pr_number=396,
        outcome=FailedAt("[3/7] a\n\x1b[31mb\x00"),
    )

    line = _one_printable_line(verdict.lines)
    assert line.endswith("local gate failed at [3/7] a [31mb")


def test_pr_state_merged_by_login_drops_control_characters_and_collapses_newlines() -> None:
    hostile = json.dumps(
        {
            "state": "MERGED",
            "mergedAt": "2026-12-09T06:00:00Z",
            "mergeCommit": {"oid": "abcdef1234567890"},
            "mergedBy": {"login": "evil\n\x1b[31mbot\x00\x7f"},
        }
    )

    verdict = pr_state_verdict(hostile, pr_number=396, outcome=PassedThrough(5))

    line = _one_printable_line(verdict.lines)
    assert line.startswith("PR #396 merged by evil [31mbot at abcdef1;")


def test_pr_state_login_made_only_of_control_characters_prints_unknown() -> None:
    hostile = json.dumps(
        {
            "state": "MERGED",
            "mergeCommit": {"oid": "abcdef1234567890"},
            "mergedBy": {"login": "\x1b\x00"},
        }
    )

    verdict = pr_state_verdict(hostile, pr_number=396)

    assert verdict.lines == ["PR #396 already merged by unknown at abcdef1"]


@pytest.mark.parametrize(
    ("steps", "skipped", "message"),
    [
        (8, (), "<= 7"),
        (5, (0,), "within 1..7"),
        (5, (8,), "within 1..7"),
        (3, (1, 2, 3), "no passed step"),
    ],
)
def test_passed_through_rejects_out_of_range_steps(
    steps: int, skipped: tuple[int, ...], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        PassedThrough(steps, skipped=skipped)


_GATED_HEAD = "a" * 40
"""The head a run gated, reused across the binding assertions."""


def _merged_with_head(head_oid: object = ...) -> str:
    """A ``MERGED`` payload carrying ``headRefOid``; ``...`` omits the field."""
    payload: dict[str, object] = {
        "state": "MERGED",
        "mergedAt": "2026-12-09T06:00:00Z",
        "mergeCommit": {"oid": "abcdef1234567890"},
        "mergedBy": {"login": "app/repoach-merge"},
    }
    if head_oid is not ...:
        payload["headRefOid"] = head_oid
    return json.dumps(payload)


def test_pr_state_binds_winning_merge_to_gated_head(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gated = PassedThrough(6, gated_head=_GATED_HEAD)

    for head in (_GATED_HEAD, _GATED_HEAD.upper()):
        verdict = pr_state_verdict(_merged_with_head(head), pr_number=7, outcome=gated)
        assert verdict.word == "already-merged"
        assert verdict.lines == [
            "PR #7 merged by app/repoach-merge at abcdef1; local gate steps 1-6 passed"
        ]

    other = pr_state_verdict(_merged_with_head("b" * 40), pr_number=7, outcome=gated)
    assert other.word == "already-merged-other-head"
    other_line = other.lines[0]
    assert "bbbbbbb" in other_line
    assert "aaaaaaa" in other_line
    assert "local gate steps 1-6 passed" in other_line

    shorter = PassedThrough(5, gated_head=_GATED_HEAD)
    for head_oid in (..., None, "", 123):
        verdict = pr_state_verdict(_merged_with_head(head_oid), pr_number=7, outcome=shorter)
        assert verdict.word == "already-merged-other-head"
        line = verdict.lines[0]
        assert "unknown" in line
        assert "aaaaaaa" in line

    for bad in ("   ", "\x00"):
        with pytest.raises(ValueError, match="gated_head"):
            PassedThrough(5, gated_head=bad)

    with pytest.raises(SystemExit) as excinfo:
        main(["pr-state", "--pr", "7", "--gated-head", _GATED_HEAD])
    assert excinfo.value.code == 2

    monkeypatch.setattr("sys.stdin", io.StringIO(_merged_with_head("b" * 40)))
    argv = ["pr-state", "--pr", "7", "--passed-through", "6", "--gated-head", _GATED_HEAD]
    assert main(argv) == 0
    assert capsys.readouterr().out.splitlines()[0] == "already-merged-other-head"

    monkeypatch.setattr("sys.stdin", io.StringIO(_merged_with_head(_GATED_HEAD)))
    assert main(argv) == 0
    assert capsys.readouterr().out.splitlines()[0] == "already-merged"
