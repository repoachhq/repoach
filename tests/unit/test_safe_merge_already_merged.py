"""SP-SAFE-MERGE-NAMES-AN-ALREADY-MERGED-PR AC3-AC9, AC11-AC12, AC14-AC16, AC18-AC27, AC29, AC30, AC32 — safe_merge.sh.

Issue #396: ``repoach review gate`` exits 0 for an already-merged PR,
``safe_merge.sh`` printed "pure gate satisfied — merge-ready" with facts
the gate never read, then refused on the deleted branch as a stale head.

These tests drive the real script as a subprocess, like
``test_safe_merge_skip_review_warns.py``: only the external boundaries
(``gh``, ``git``, ``repoach``, ``sleep``, ``scripts/ci_local.sh``) are
fakes, scripted per test through environment variables. The verdict
helper the script calls (``python -m repoach.review.safe_merge_verdict``)
is the real one.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_REAL_SAFE_MERGE = _REPO_ROOT / "scripts" / "safe_merge.sh"

_HEAD_BRANCH = "fix/some-branch"
_ORIGINAL_BRANCH = "feat/original-work"
_HEAD_SHA = "cafefeed0000cafefeed0000cafefeed0000cafe"
_OTHER_SHA = "deadbeef0000deadbeef0000deadbeef0000beef"
_MERGE_SHA = "abcdef1234567890abcdef1234567890abcdef12"

_FAKE_GH = f"""#!/usr/bin/env bash
set -euo pipefail
printf 'gh %s\\n' "$*" >> "$FAKE_CALL_LOG"
case "$*" in
    "pr checkout"*)
        echo "{_HEAD_BRANCH}" > "$FAKE_BRANCH_FILE"
        ;;
    "pr merge"*)
        printf 'MERGE_FAKE_INVOKED\\n' >> "$FAKE_CALL_LOG"
        if [[ -n "${{FAKE_MERGE_POST_STATE_JSON:-}}" ]] ; then
            cp "$FAKE_MERGE_POST_STATE_JSON" "$FAKE_PR_STATE_JSON"
        fi
        exit "${{FAKE_MERGE_RC:-0}}"
        ;;
    "pr view"*"--json state,mergedAt"*)
        if [[ ! -f "$FAKE_PR_STATE_JSON" ]] ; then
            echo "gh: HTTP 502" >&2
            exit 1
        fi
        cat "$FAKE_PR_STATE_JSON"
        ;;
    "pr view"*"--json baseRefName"*)
        echo "develop"
        ;;
    "pr view"*"--json state"*)
        echo "${{FAKE_INITIAL_STATE:-OPEN}}"
        ;;
    "pr view"*"--json headRefName"*)
        echo "{_HEAD_BRANCH}"
        ;;
    "pr view"*"--json headRefOid"*)
        echo "{_HEAD_SHA}"
        ;;
    "pr view"*"--json commits"*)
        echo '{{"commits": []}}'
        ;;
    *)
        exit 0
        ;;
esac
"""

_FAKE_GIT = f"""#!/usr/bin/env bash
set -euo pipefail
printf 'git %s\\n' "$*" >> "$FAKE_CALL_LOG"
case "$1" in
    symbolic-ref)
        cat "$FAKE_BRANCH_FILE"
        ;;
    checkout)
        echo "$2" > "$FAKE_BRANCH_FILE"
        ;;
    rev-parse)
        echo "${{FAKE_GATED_HEAD:-{_HEAD_SHA}}}"
        ;;
    merge)
        if [[ "${{2:-}}" == "--no-edit" ]] ; then
            if [[ -n "${{FAKE_GIT_MERGE_POST_STATE_JSON:-}}" ]] ; then
                cp "$FAKE_GIT_MERGE_POST_STATE_JSON" "$FAKE_PR_STATE_JSON"
            fi
            exit "${{FAKE_GIT_MERGE_RC:-0}}"
        fi
        ;;
    ls-remote)
        if [[ -n "$FAKE_REMOTE_SHA" ]] ; then
            printf '%s\\trefs/heads/{_HEAD_BRANCH}\\n' "$FAKE_REMOTE_SHA"
        fi
        ;;
    *)
        exit 0
        ;;
esac
"""

_FAKE_REPOACH = """#!/usr/bin/env bash
set -euo pipefail
printf 'repoach %s\\n' "$*" >> "$FAKE_CALL_LOG"
case "$*" in
    "review gate"*)
        cat "$FAKE_GATE_JSON"
        exit "$FAKE_GATE_RC"
        ;;
    "review pr"*)
        if [[ -n "${FAKE_REVIEW_POST_STATE_JSON:-}" ]] ; then
            cp "$FAKE_REVIEW_POST_STATE_JSON" "$FAKE_PR_STATE_JSON"
        fi
        exit "${FAKE_REVIEW_RC:-0}"
        ;;
    *)
        exit 0
        ;;
esac
"""

_FAKE_SLEEP = """#!/usr/bin/env bash
printf 'sleep %s\\n' "$*" >> "$FAKE_CALL_LOG"
"""

_FAKE_CI_LOCAL = """#!/usr/bin/env bash
if [[ -n "${FAKE_CI_POST_STATE_JSON:-}" ]] ; then
    cp "$FAKE_CI_POST_STATE_JSON" "$FAKE_PR_STATE_JSON"
fi
exit "${FAKE_CI_RC:-0}"
"""

_HELPER_PYTHON = """#!/usr/bin/env bash
if [[ -n "$FAKE_CRASHING_SUBCOMMAND" && " $* " == *" repoach.review.safe_merge_verdict $FAKE_CRASHING_SUBCOMMAND "* ]] ; then
    echo "Traceback (most recent call last): injected $FAKE_CRASHING_SUBCOMMAND helper crash" >&2
    exit 1
fi
exec "$FAKE_REAL_PYTHON" "$@"
"""
"""A PATH shim for pytest's interpreter, optionally crashing one verdict-helper subcommand."""

_UNKNOWN_FACTS = {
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

_SATISFIED_GATE = {
    "pr_number": 42,
    "outcome": "APPROVE",
    "head_sha": _HEAD_SHA,
    "merge": True,
    "reasons": [],
    "facts": {
        **_UNKNOWN_FACTS,
        "ci_green": True,
        "spec_covered": True,
        "spec_coverage_known": True,
        "review_complete": True,
        "review_integrity_known": True,
        "threads_read": True,
    },
}

_ALREADY_MERGED_GATE = {
    "pr_number": 42,
    "outcome": "ALREADY_MERGED",
    "head_sha": _HEAD_SHA,
    "merge": False,
    "reasons": ["ALREADY_MERGED: #42 is already merged into 'develop'"],
    "facts": _UNKNOWN_FACTS,
}

_OPEN_STATE = {"state": "OPEN", "mergedAt": None, "mergeCommit": None, "mergedBy": None}
_CLOSED_STATE = {"state": "CLOSED", "mergedAt": None, "mergeCommit": None, "mergedBy": None}


def _merged_state(head_oid: str | None = _HEAD_SHA) -> dict[str, object]:
    """A ``MERGED`` payload, bound to ``head_oid`` unless it is ``None``."""
    state: dict[str, object] = {
        "state": "MERGED",
        "mergedAt": "2026-12-08T06:00:00Z",
        "mergeCommit": {"oid": _MERGE_SHA},
        "mergedBy": {"login": "app/repoach-merge"},
    }
    if head_oid is not None:
        state["headRefOid"] = head_oid
    return state


_MERGED_STATE = _merged_state()


def _make_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)


def _run(
    tmp_path: Path,
    *,
    gate: dict[str, object],
    gate_rc: int = 0,
    remote_sha: str = _HEAD_SHA,
    pr_state: dict[str, object] | None = None,
    helper_crashes_on: str | None = None,
    stdin: str = "",
    initial_state: str = "OPEN",
    ci_rc: int = 0,
    ci_post_state: dict[str, object] | None = None,
    merge_rc: int = 0,
    merge_post_state: dict[str, object] | None = None,
    git_merge_rc: int = 0,
    git_merge_post_state: dict[str, object] | None = None,
    review_rc: int = 0,
    review_post_state: dict[str, object] | None = None,
    script_args: tuple[str, ...] = (),
) -> tuple[subprocess.CompletedProcess[str], str]:
    fixture_scripts = tmp_path / "fixture_repo" / "scripts"
    fixture_scripts.mkdir(parents=True)
    shutil.copyfile(_REAL_SAFE_MERGE, fixture_scripts / "safe_merge.sh")
    (fixture_scripts / "safe_merge.sh").chmod(0o755)
    _make_executable(fixture_scripts / "ci_local.sh", _FAKE_CI_LOCAL)

    fake_bin = tmp_path / "fake_bin"
    fake_bin.mkdir()
    _make_executable(fake_bin / "gh", _FAKE_GH)
    _make_executable(fake_bin / "git", _FAKE_GIT)
    _make_executable(fake_bin / "repoach", _FAKE_REPOACH)
    _make_executable(fake_bin / "sleep", _FAKE_SLEEP)

    gate_file = tmp_path / "gate.json"
    gate_file.write_text(json.dumps(gate), encoding="utf-8")
    state_file = tmp_path / "pr_state.json"
    if pr_state is not None:
        state_file.write_text(json.dumps(pr_state), encoding="utf-8")
    call_log = tmp_path / "calls.log"
    call_log.write_text("", encoding="utf-8")
    branch_file = tmp_path / "current_branch"
    branch_file.write_text(f"{_ORIGINAL_BRANCH}\n", encoding="utf-8")

    env = dict(os.environ)
    env["FAKE_REAL_PYTHON"] = sys.executable
    env["FAKE_CRASHING_SUBCOMMAND"] = helper_crashes_on or ""
    _make_executable(fake_bin / "python", _HELPER_PYTHON)
    env["PATH"] = f"{fake_bin}{os.pathsep}{env.get('PATH', '')}"
    env["FAKE_CALL_LOG"] = str(call_log)
    env["FAKE_GATE_JSON"] = str(gate_file)
    env["FAKE_GATE_RC"] = str(gate_rc)
    env["FAKE_REMOTE_SHA"] = remote_sha
    env["FAKE_PR_STATE_JSON"] = str(state_file)
    env["FAKE_BRANCH_FILE"] = str(branch_file)
    env["FAKE_INITIAL_STATE"] = initial_state
    env["FAKE_CI_RC"] = str(ci_rc)
    env["FAKE_MERGE_RC"] = str(merge_rc)
    env["FAKE_GIT_MERGE_RC"] = str(git_merge_rc)
    env["FAKE_REVIEW_RC"] = str(review_rc)
    if git_merge_post_state is not None:
        git_merge_post_file = tmp_path / "git_merge_post_state.json"
        git_merge_post_file.write_text(json.dumps(git_merge_post_state), encoding="utf-8")
        env["FAKE_GIT_MERGE_POST_STATE_JSON"] = str(git_merge_post_file)
    if review_post_state is not None:
        review_post_file = tmp_path / "review_post_state.json"
        review_post_file.write_text(json.dumps(review_post_state), encoding="utf-8")
        env["FAKE_REVIEW_POST_STATE_JSON"] = str(review_post_file)
    if ci_post_state is not None:
        ci_post_file = tmp_path / "ci_post_state.json"
        ci_post_file.write_text(json.dumps(ci_post_state), encoding="utf-8")
        env["FAKE_CI_POST_STATE_JSON"] = str(ci_post_file)
    if merge_post_state is not None:
        merge_post_file = tmp_path / "merge_post_state.json"
        merge_post_file.write_text(json.dumps(merge_post_state), encoding="utf-8")
        env["FAKE_MERGE_POST_STATE_JSON"] = str(merge_post_file)
    result = subprocess.run(
        [str(fixture_scripts / "safe_merge.sh"), "42", *script_args],
        input=stdin,
        capture_output=True,
        text=True,
        env=env,
        cwd=fixture_scripts.parent,
        timeout=60,
    )
    return result, call_log.read_text(encoding="utf-8")


def _restored_last(calls: str) -> bool:
    """Whether the last ``git checkout`` of the run went back to the original branch."""
    checkouts = [line for line in calls.splitlines() if line.startswith("git checkout ")]
    return bool(checkouts) and checkouts[-1] == f"git checkout {_ORIGINAL_BRANCH}"


def test_gate_already_merged_exits_zero_without_merging(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, gate=_ALREADY_MERGED_GATE, remote_sha="", pr_state=_MERGED_STATE)

    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert "PR #42 merged by app/repoach-merge at abcdef1; local gate steps 1-4 passed" in out
    assert "merged into develop" not in out
    assert "merge-ready" not in out
    assert "stale head" not in out
    assert '"ci_green": "unknown"' in out
    assert '"ci_green": false' not in out
    assert "MERGE_FAKE_INVOKED" not in calls
    assert _restored_last(calls), calls


@pytest.mark.parametrize("helper_crashes_on", [None, "pr-state"])
def test_verdict_helper_ignores_path_python(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, helper_crashes_on: str | None
) -> None:
    """The Bash fixture uses pytest's interpreter even if the host Python is broken."""
    host_bin = tmp_path / "host_bin"
    host_bin.mkdir()
    _make_executable(host_bin / "python", "#!/usr/bin/env bash\necho 'wrong Python' >&2\nexit 65\n")
    monkeypatch.setenv("PATH", str(host_bin), prepend=os.pathsep)

    result, calls = _run(
        tmp_path,
        gate=_ALREADY_MERGED_GATE,
        remote_sha="",
        pr_state=_MERGED_STATE,
        helper_crashes_on=helper_crashes_on,
    )

    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert "wrong Python" not in out
    if helper_crashes_on is None:
        assert "PR #42 merged by app/repoach-merge at abcdef1; local gate steps 1-4 passed" in out
    else:
        assert "injected pr-state helper crash" in out
        assert "PR #42 already merged (ALREADY_MERGED: #42 is already merged into 'develop')" in out
    assert "MERGE_FAKE_INVOKED" not in calls
    assert _restored_last(calls), calls


def test_gate_already_merged_with_unreadable_state_names_the_gate_reason(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, gate=_ALREADY_MERGED_GATE, remote_sha="", pr_state=None)

    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert "PR #42 already merged (ALREADY_MERGED: #42 is already merged into 'develop')" in out
    assert "already merged by" not in out
    assert "merged into develop" not in out
    assert "merge-ready" not in out
    assert "MERGE_FAKE_INVOKED" not in calls
    assert _restored_last(calls), calls


def test_merged_during_run_exits_zero_without_merging(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, gate=_SATISFIED_GATE, remote_sha="", pr_state=_MERGED_STATE)

    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert "PR #42 merged by app/repoach-merge at abcdef1; local gate steps 1-5 passed" in out
    assert "merged into develop" not in out
    assert "stale head" not in out
    assert "MERGE_FAKE_INVOKED" not in calls
    assert _restored_last(calls), calls


def test_merged_just_before_the_merge_exits_zero_without_merging(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, gate=_SATISFIED_GATE, pr_state=_MERGED_STATE)

    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert "head verified" in out
    assert "PR #42 merged by app/repoach-merge at abcdef1; local gate steps 1-6 passed" in out
    assert "merged into develop" not in out
    assert "MERGE_FAKE_INVOKED" not in calls
    assert _restored_last(calls), calls


def test_closed_without_merge_before_the_merge_refuses(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, gate=_SATISFIED_GATE, pr_state=_CLOSED_STATE)

    out = result.stdout + result.stderr
    assert result.returncode == 1, out
    assert "head verified" in out
    assert "PR #42 was closed without merge" in out
    assert "MERGE_FAKE_INVOKED" not in calls
    assert _restored_last(calls), calls


def test_truly_stale_head_still_refuses(tmp_path: Path) -> None:
    result, calls = _run(
        tmp_path, gate=_SATISFIED_GATE, remote_sha=_OTHER_SHA, pr_state=_OPEN_STATE
    )

    out = result.stdout + result.stderr
    assert result.returncode == 1, out
    assert "stale head detected — refusing to merge" in out
    assert f"remote_head={_OTHER_SHA}" in out
    assert "already merged" not in out
    assert "MERGE_FAKE_INVOKED" not in calls
    assert _restored_last(calls), calls


def test_stale_head_with_unreadable_state_still_refuses(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, gate=_SATISFIED_GATE, remote_sha=_OTHER_SHA, pr_state=None)

    out = result.stdout + result.stderr
    assert result.returncode == 1, out
    assert "stale head detected — refusing to merge" in out
    assert f"remote_head={_OTHER_SHA}" in out
    assert "already merged" not in out
    assert "MERGE_FAKE_INVOKED" not in calls
    assert _restored_last(calls), calls


def test_closed_pr_with_stale_head_refuses_as_stale(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, gate=_SATISFIED_GATE, remote_sha="", pr_state=_CLOSED_STATE)

    out = result.stdout + result.stderr
    assert result.returncode == 1, out
    assert "stale head detected — refusing to merge" in out
    assert "remote_head=\n" in out
    assert "closed without merge" not in out
    assert "already merged" not in out
    assert "MERGE_FAKE_INVOKED" not in calls
    assert _restored_last(calls), calls


@pytest.mark.parametrize(
    ("remote_sha", "refusal"),
    [
        (_OTHER_SHA, "stale head detected — refusing to merge"),
        (_HEAD_SHA, "could not re-read the state of PR #42 — refusing to merge"),
    ],
    ids=["step6", "step7"],
)
def test_state_helper_crash_lands_in_the_named_refusal(
    tmp_path: Path, remote_sha: str, refusal: str
) -> None:
    result, calls = _run(
        tmp_path,
        gate=_SATISFIED_GATE,
        remote_sha=remote_sha,
        pr_state=_OPEN_STATE,
        helper_crashes_on="pr-state",
    )

    out = result.stdout + result.stderr
    assert result.returncode == 1, out
    assert "injected pr-state helper crash" in out
    assert refusal in out
    assert "MERGE_FAKE_INVOKED" not in calls
    assert _restored_last(calls), calls


def test_gate_already_merged_with_state_helper_crash_names_the_gate_reason(
    tmp_path: Path,
) -> None:
    result, calls = _run(
        tmp_path,
        gate=_ALREADY_MERGED_GATE,
        remote_sha="",
        pr_state=_MERGED_STATE,
        helper_crashes_on="pr-state",
    )

    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert "injected pr-state helper crash" in out
    assert "PR #42 already merged (ALREADY_MERGED: #42 is already merged into 'develop')" in out
    assert "already merged by" not in out
    assert "merge-ready" not in out
    assert "stale head" not in out
    assert "MERGE_FAKE_INVOKED" not in calls
    assert _restored_last(calls), calls


def test_gate_helper_crash_refuses_without_merging(tmp_path: Path) -> None:
    result, calls = _run(
        tmp_path, gate=_SATISFIED_GATE, pr_state=_OPEN_STATE, helper_crashes_on="gate"
    )

    out = result.stdout + result.stderr
    assert result.returncode == 1, out
    assert "injected gate helper crash" in out
    assert "could not read the pure gate verdict — refusing to merge" in out
    assert "merge-ready" not in out
    assert calls.count("repoach review gate 42") == 1
    assert "MERGE_FAKE_INVOKED" not in calls
    assert _restored_last(calls), calls


def test_gate_already_merged_multi_line_reason_prints_one_line_then_facts(
    tmp_path: Path,
) -> None:
    gate = {
        **_ALREADY_MERGED_GATE,
        "reasons": ["ALREADY_MERGED: #42 is already merged\n  into 'develop'\nhead=spoofed"],
    }
    result, calls = _run(tmp_path, gate=gate, remote_sha="", pr_state=None)

    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    lines = result.stdout.splitlines()
    message = next(i for i, line in enumerate(lines) if "already merged (" in line)
    assert lines[message].endswith(
        "PR #42 already merged (ALREADY_MERGED: #42 is already merged into 'develop' head=spoofed)"
        "\033[0m"
    )
    assert lines[message + 1].startswith(f"  head={_HEAD_SHA[:12]}  facts=")
    assert len(lines) == message + 2, lines
    assert "MERGE_FAKE_INVOKED" not in calls
    assert _restored_last(calls), calls


def test_refused_gate_lists_reasons_and_aborts_on_eof(tmp_path: Path) -> None:
    gate = {
        **_SATISFIED_GATE,
        "outcome": "SKIP_CI_RED",
        "merge": False,
        "reasons": ["ci not green", "1 unresolved review thread(s)"],
    }
    result, calls = _run(tmp_path, gate=gate, gate_rc=5, pr_state=_OPEN_STATE)

    out = result.stdout + result.stderr
    assert result.returncode != 0, out
    assert "pure gate refused the merge" in out
    assert "    - ci not green" in out
    assert "    - 1 unresolved review thread(s)" in out
    assert "Override accepted" not in out
    assert "MERGE_FAKE_INVOKED" not in calls
    assert calls.count("repoach review gate 42") == 1
    assert _restored_last(calls), calls


def test_refused_gate_override_typed_merge_reaches_the_guarded_merge(tmp_path: Path) -> None:
    gate = {
        **_SATISFIED_GATE,
        "outcome": "SKIP_CI_RED",
        "merge": False,
        "reasons": ["ci not green"],
    }
    result, calls = _run(tmp_path, gate=gate, gate_rc=5, pr_state=_OPEN_STATE, stdin="merge\n")

    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert "pure gate refused the merge" in out
    assert "    - ci not green" in out
    assert "Override accepted — proceeding." in out
    assert "head verified" in out
    assert calls.count("repoach review gate 42") == 1
    assert "MERGE_FAKE_INVOKED" in calls


def test_satisfied_gate_merges(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, gate=_SATISFIED_GATE, pr_state=_OPEN_STATE)

    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert "pure gate satisfied — merge-ready" in out
    assert '"ci_green": true' in out
    assert "MERGE_FAKE_INVOKED" in calls


def test_exit_zero_without_merge_true_fails_closed(tmp_path: Path) -> None:
    gate = {**_SATISFIED_GATE, "outcome": "SKIP_CI_RED", "merge": False, "reasons": ["ci red"]}
    result, calls = _run(tmp_path, gate=gate, pr_state=_OPEN_STATE)

    out = result.stdout + result.stderr
    assert result.returncode == 1, out
    assert "merge-ready" not in out
    assert "could not evaluate the pure gate after 5 attempts (rc=0)" in out
    assert "gate evaluation failed (gate exited 0 with merge=False outcome=SKIP_CI_RED)" in out
    assert calls.count("repoach review gate 42") == 5
    assert "MERGE_FAKE_INVOKED" not in calls
    assert _restored_last(calls), calls


def test_unreadable_state_before_the_merge_refuses(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, gate=_SATISFIED_GATE, pr_state=None)

    out = result.stdout + result.stderr
    assert result.returncode == 1, out
    assert "could not re-read the state of PR #42 — refusing to merge" in out
    assert "MERGE_FAKE_INVOKED" not in calls
    assert _restored_last(calls), calls


def test_step1_already_merged_exits_three_naming_not_reached(tmp_path: Path) -> None:
    result, calls = _run(
        tmp_path,
        gate=_SATISFIED_GATE,
        initial_state="MERGED",
        pr_state=_MERGED_STATE,
    )

    out = result.stdout + result.stderr
    expected = (
        "PR #42 merged by app/repoach-merge at abcdef1 before the local gate finished;"
        " local gate not reached"
    )
    matching_lines = [line for line in result.stdout.splitlines() if expected in line]
    assert result.returncode == 3, out
    assert len(matching_lines) == 1, result.stdout
    assert "merged into develop" not in out
    assert "MERGE_FAKE_INVOKED" not in calls


def test_step3_failure_when_merged_meanwhile_exits_three(tmp_path: Path) -> None:
    result, calls = _run(
        tmp_path,
        gate=_SATISFIED_GATE,
        initial_state="OPEN",
        pr_state=_OPEN_STATE,
        ci_rc=1,
        ci_post_state=_MERGED_STATE,
    )

    out = result.stdout + result.stderr
    expected = (
        "PR #42 merged by app/repoach-merge at abcdef1 before the local gate finished;"
        " local gate failed at [3/7] scripts/ci_local.sh"
    )
    matching_lines = [line for line in result.stdout.splitlines() if expected in line]
    assert result.returncode == 3, out
    assert len(matching_lines) == 1, result.stdout
    assert "merged into develop" not in out
    assert "MERGE_FAKE_INVOKED" not in calls
    assert _restored_last(calls), calls


def test_step3_failure_when_not_merged_preserves_exit_code(tmp_path: Path) -> None:
    result, calls = _run(
        tmp_path,
        gate=_SATISFIED_GATE,
        initial_state="OPEN",
        pr_state=_OPEN_STATE,
        ci_rc=7,
    )

    out = result.stdout + result.stderr
    assert result.returncode == 7, out
    assert "before the local gate finished" not in out
    assert "merged by" not in out
    assert "merged into develop" not in out
    assert "MERGE_FAKE_INVOKED" not in calls
    assert _restored_last(calls), calls


def test_step3_failure_when_closed_without_merge_preserves_exit_code(tmp_path: Path) -> None:
    result, calls = _run(
        tmp_path,
        gate=_SATISFIED_GATE,
        initial_state="OPEN",
        pr_state=_OPEN_STATE,
        ci_rc=7,
        ci_post_state=_CLOSED_STATE,
    )

    out = result.stdout + result.stderr
    assert result.returncode == 7, out
    assert "before the local gate finished" not in out
    assert "merged by" not in out
    assert "merged into develop" not in out
    assert "MERGE_FAKE_INVOKED" not in calls
    assert _restored_last(calls), calls


def test_step2_merge_conflict_when_merged_meanwhile_exits_three(tmp_path: Path) -> None:
    result, calls = _run(
        tmp_path,
        gate=_SATISFIED_GATE,
        pr_state=_OPEN_STATE,
        git_merge_rc=1,
        git_merge_post_state=_MERGED_STATE,
    )

    out = result.stdout + result.stderr
    expected = (
        "PR #42 merged by app/repoach-merge at abcdef1 before the local gate finished;"
        " local gate failed at [2/7] sync local checkout with PR head + origin/develop"
    )
    matching_lines = [line for line in result.stdout.splitlines() if expected in line]
    assert result.returncode == 3, out
    assert len(matching_lines) == 1, result.stdout
    assert "merged into develop" not in out
    assert "MERGE_FAKE_INVOKED" not in calls
    assert _restored_last(calls), calls


def test_step4_failure_when_merged_meanwhile_exits_three(tmp_path: Path) -> None:
    result, calls = _run(
        tmp_path,
        gate=_SATISFIED_GATE,
        pr_state=_OPEN_STATE,
        review_rc=1,
        review_post_state=_MERGED_STATE,
    )

    out = result.stdout + result.stderr
    expected = (
        "PR #42 merged by app/repoach-merge at abcdef1 before the local gate finished;"
        " local gate failed at [4/7] repoach review pr 42"
    )
    matching_lines = [line for line in result.stdout.splitlines() if expected in line]
    assert result.returncode == 3, out
    assert len(matching_lines) == 1, result.stdout
    assert "merged into develop" not in out
    assert "MERGE_FAKE_INVOKED" not in calls
    assert _restored_last(calls), calls


def test_step_failure_with_unreadable_state_preserves_exit_code(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, gate=_SATISFIED_GATE, pr_state=None, ci_rc=7)

    out = result.stdout + result.stderr
    assert result.returncode == 7, out
    assert "merged by" not in out
    assert "before the local gate finished" not in out
    assert "MERGE_FAKE_INVOKED" not in calls
    assert _restored_last(calls), calls


def test_step_failure_with_crashing_helper_preserves_exit_code(tmp_path: Path) -> None:
    result, calls = _run(
        tmp_path,
        gate=_SATISFIED_GATE,
        pr_state=_MERGED_STATE,
        ci_rc=7,
        helper_crashes_on="pr-state",
    )

    out = result.stdout + result.stderr
    assert result.returncode == 7, out
    assert "injected pr-state helper crash" in out
    assert "before the local gate finished" not in out
    assert "MERGE_FAKE_INVOKED" not in calls
    assert _restored_last(calls), calls


def test_gh_pr_merge_failure_when_still_open_preserves_exit_code(tmp_path: Path) -> None:
    result, calls = _run(
        tmp_path,
        gate=_SATISFIED_GATE,
        pr_state=_OPEN_STATE,
        merge_rc=1,
        merge_post_state=_OPEN_STATE,
    )

    out = result.stdout + result.stderr
    assert result.returncode == 1, out
    assert "merged by" not in out
    assert "merged into develop" not in out
    assert "MERGE_FAKE_INVOKED" in calls
    assert _restored_last(calls), calls


def test_gh_pr_merge_beaten_by_concurrent_merge_exits_zero_without_success_wording(
    tmp_path: Path,
) -> None:
    result, calls = _run(
        tmp_path,
        gate=_SATISFIED_GATE,
        pr_state=_OPEN_STATE,
        merge_rc=1,
        merge_post_state=_MERGED_STATE,
    )

    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert "PR #42 merged by app/repoach-merge at abcdef1; local gate steps 1-6 passed" in out
    assert "merged into develop" not in out
    assert "MERGE_FAKE_INVOKED" in calls
    assert _restored_last(calls), calls


def test_this_run_merged_prints_success_wording_and_exit_3_is_documented(
    tmp_path: Path,
) -> None:
    result, calls = _run(tmp_path, gate=_SATISFIED_GATE, pr_state=_OPEN_STATE)

    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert "PR #42 merged into develop" in out
    assert "MERGE_FAKE_INVOKED" in calls
    assert "merged by someone else, local gate not passed" in _REAL_SAFE_MERGE.read_text(
        encoding="utf-8"
    )


def test_skipped_review_steps_are_named_when_merged_at_the_fresh_head_guard(
    tmp_path: Path,
) -> None:
    result, calls = _run(
        tmp_path,
        gate=_SATISFIED_GATE,
        remote_sha="",
        pr_state=_MERGED_STATE,
        script_args=("--skip-review", "--i-understand-skip-review"),
    )

    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert (
        "PR #42 merged by app/repoach-merge at abcdef1;"
        " local gate steps 1-3 passed; steps 4-5 skipped (--skip-review)"
    ) in out
    assert "steps 1-5 passed" not in out
    assert "MERGE_FAKE_INVOKED" not in calls


def test_skipped_review_and_lint_only_steps_are_named_when_merged_before_the_merge(
    tmp_path: Path,
) -> None:
    result, calls = _run(
        tmp_path,
        gate=_SATISFIED_GATE,
        pr_state=_MERGED_STATE,
        script_args=("--skip-review", "--skip-tests", "--i-understand-skip-review"),
    )

    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert (
        "PR #42 merged by app/repoach-merge at abcdef1;"
        " local gate steps 1-3 and 6 passed; step 3 lint-only (--skip-tests);"
        " steps 4-5 skipped (--skip-review)"
    ) in out
    assert "MERGE_FAKE_INVOKED" not in calls


_POST_STATES = ("merged", "open", "closed", "unreadable", "helper-crash")

_TRAP_STEPS: dict[str, tuple[dict[str, Any], str, str, int]] = {
    "step2": (
        {"git_merge_rc": 1},
        "git_merge_post_state",
        "[2/7] sync local checkout with PR head + origin/develop",
        1,
    ),
    "step3": ({"ci_rc": 7}, "ci_post_state", "[3/7] scripts/ci_local.sh", 7),
    "step4": ({"review_rc": 9}, "review_post_state", "[4/7] repoach review pr 42", 9),
}
"""Per trap step: the failure injected, the post-state hook, the printed label, the original rc."""

_POST_FILES: dict[str, dict[str, Any] | None] = {
    "merged": _MERGED_STATE,
    "open": _OPEN_STATE,
    "closed": _CLOSED_STATE,
    "unreadable": None,
    "helper-crash": _MERGED_STATE,
}


def _trap_cell(step: str, post: str) -> tuple[dict[str, Any], int, str | None, bool]:
    failure, hook, label, original_rc = _TRAP_STEPS[step]
    kwargs: dict[str, Any] = {"gate": _SATISFIED_GATE, **failure}
    if post in ("merged", "open", "closed"):
        kwargs["pr_state"] = _OPEN_STATE
        kwargs[hook] = _POST_FILES[post]
    elif post == "unreadable":
        kwargs["pr_state"] = None
    else:
        kwargs["pr_state"] = _MERGED_STATE
        kwargs["helper_crashes_on"] = "pr-state"
    if post == "merged":
        return (
            kwargs,
            3,
            f"before the local gate finished; local gate failed at {label}",
            False,
        )
    return kwargs, original_rc, None, False


def _late_cell(path: str, post: str) -> tuple[dict[str, Any], int, str | None, bool] | None:
    """Return the cell for step 6, step 7 before the merge, or step 7 after a failed merge.

    ``None`` marks a cell that cannot be reached: a crashing ``pr-state`` helper
    fails the step 7 re-read before ``gh pr merge`` runs, so it cannot fail
    only the re-read that follows a failed merge.
    """
    kwargs: dict[str, Any] = {"gate": _SATISFIED_GATE}
    if path == "step6":
        kwargs["remote_sha"] = ""
        passed = "local gate steps 1-5 passed"
    else:
        passed = "local gate steps 1-6 passed"
    if path == "step7-post-failure":
        if post == "helper-crash":
            return None
        kwargs["pr_state"] = _OPEN_STATE
        kwargs["merge_rc"] = 4
        kwargs["merge_post_state"] = {} if post == "unreadable" else _POST_FILES[post]
        return (kwargs, 0, passed, False) if post == "merged" else (kwargs, 4, None, False)
    if post == "helper-crash":
        kwargs["pr_state"] = _MERGED_STATE
        kwargs["helper_crashes_on"] = "pr-state"
    else:
        kwargs["pr_state"] = _POST_FILES[post]
    if post == "merged":
        return kwargs, 0, passed, False
    if post == "open" and path == "step7-pre-merge":
        return kwargs, 0, None, True
    return kwargs, 1, None, False


def _matrix_cells() -> list[object]:
    cells: list[object] = []
    for step in _TRAP_STEPS:
        for post in _POST_STATES:
            cells.append(pytest.param(*_trap_cell(step, post), id=f"{step}-{post}"))
    for path in ("step6", "step7-pre-merge", "step7-post-failure"):
        for post in _POST_STATES:
            cell = _late_cell(path, post)
            if cell is not None:
                cells.append(pytest.param(*cell, id=f"{path}-{post}"))
    return cells


@pytest.mark.parametrize(("kwargs", "expected_rc", "expected_line", "merges"), _matrix_cells())
def test_exit_code_and_winning_merge_line_across_steps_and_post_states(
    tmp_path: Path,
    kwargs: dict[str, Any],
    expected_rc: int,
    expected_line: str | None,
    merges: bool,
) -> None:
    result, calls = _run(tmp_path, **kwargs)

    out = result.stdout + result.stderr
    assert result.returncode == expected_rc, out
    if expected_line is None:
        assert "merged by" not in out
        assert "before the local gate finished" not in out
    else:
        matching = [line for line in result.stdout.splitlines() if expected_line in line]
        assert len(matching) == 1, result.stdout
    assert ("PR #42 merged into develop" in out) is merges
    if not merges:
        assert _restored_last(calls), calls


_OTHER_HEAD = "9" * 40
"""A merged head that differs from the head this run gated."""


def _other_head_cell(path: str, head_oid: str | None) -> dict[str, Any]:
    """Reach one of the four winning-merge paths with a merge from ``head_oid``."""
    merged = _merged_state(head_oid)
    if path == "step5":
        return {"gate": _ALREADY_MERGED_GATE, "remote_sha": "", "pr_state": merged}
    if path == "step6":
        return {"gate": _SATISFIED_GATE, "remote_sha": "", "pr_state": merged}
    if path == "step7-pre-merge":
        return {"gate": _SATISFIED_GATE, "remote_sha": _HEAD_SHA, "pr_state": merged}
    return {
        "gate": _SATISFIED_GATE,
        "remote_sha": _HEAD_SHA,
        "pr_state": _OPEN_STATE,
        "merge_rc": 4,
        "merge_post_state": merged,
    }


@pytest.mark.parametrize("path", ["step5", "step6", "step7-pre-merge", "step7-post-failure"])
@pytest.mark.parametrize("head_oid", [_OTHER_HEAD, None], ids=["other", "missing"])
def test_safe_merge_exits_4_when_merged_from_other_head_at_all_four_paths(
    tmp_path: Path, path: str, head_oid: str | None
) -> None:
    result, calls = _run(tmp_path, **_other_head_cell(path, head_oid))

    out = result.stdout + result.stderr
    assert result.returncode == 4, out
    shown = _OTHER_HEAD[:7] if head_oid is not None else "unknown"
    expected = (
        f"PR #42 merged by app/repoach-merge at abcdef1 from head {shown},"
        f" not gated head {_HEAD_SHA[:7]}"
    )
    matching = [line for line in result.stdout.splitlines() if expected in line]
    assert len(matching) == 1, result.stdout
    assert "merged into develop" not in out
    assert _restored_last(calls), calls


def test_step3_exit_4_when_merged_meanwhile_still_reconciles_to_exit_3(tmp_path: Path) -> None:
    result, calls = _run(
        tmp_path,
        gate=_SATISFIED_GATE,
        initial_state="OPEN",
        pr_state=_OPEN_STATE,
        ci_rc=4,
        ci_post_state=_MERGED_STATE,
    )

    out = result.stdout + result.stderr
    expected = (
        "PR #42 merged by app/repoach-merge at abcdef1 before the local gate finished;"
        " local gate failed at [3/7] scripts/ci_local.sh"
    )
    assert result.returncode == 3, out
    assert expected in result.stdout, result.stdout
    assert _restored_last(calls), calls
