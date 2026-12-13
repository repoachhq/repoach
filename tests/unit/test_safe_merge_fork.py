"""SP-SAFE-MERGE-FORK-ISOLATION — fork PR path in safe_merge.sh.

These tests drive the real script as a subprocess (the path an
operator actually exercises), stubbing only the true external
boundaries (``gh``, ``git``, ``repoach``, ``sleep``, ``ci_local.sh``)
via a self-contained fixture tree. The verdict helper the script calls
(``python -m repoach.review.safe_merge_verdict``) is the real one.

AC1 (T11): Fork PR → ``gh pr checkout`` never called, ``ci_local.sh``
never invoked, merge reached when gate is green.

AC2 (T11): Fork PR → ``repoach review pr/gate`` called from trusted
checkout (no checkout performed).

AC3 (T7/F18): Step 6 reads ``git ls-remote origin refs/pull/<N>/head``;
step 7 calls ``gh pr merge <N> --squash --match-head-commit <sha>
--body-file -`` **without** ``--delete-branch``.

AC4 (T7): Moving head between step 1 and step 6 → non-overridable
refusal (exit 1, no merge, no override prompt).

AC5 (non-regression): Same-repo PR keeps ``--delete-branch`` and gains
``--match-head-commit``.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_REAL_SAFE_MERGE = _REPO_ROOT / "scripts" / "safe_merge.sh"

_FAKE_HEAD_BRANCH = "fork-head-branch"
_FAKE_SHA = "cafefeed0000cafefeed0000cafefeed0000cafe"
_OTHER_SHA = "deadbeef0000deadbeef0000deadbeef0000beef"

_FAKE_GH = """#!/usr/bin/env bash
set -euo pipefail
printf 'gh %s\\n' "$*" >> "$FAKE_CALL_LOG"
case "$*" in
    "pr merge"*)
        printf 'MERGE_FAKE_INVOKED\\n' >> "$FAKE_CALL_LOG"
        exit 0
        ;;
    "pr view"*"--json baseRefName"*)
        echo "develop"
        ;;
    "pr view"*"--json state,mergedAt"*)
        echo '{"state": "OPEN", "mergedAt": null, "mergeCommit": null, "mergedBy": null}'
        ;;
    "pr view"*"--json state"*)
        echo "OPEN"
        ;;
    "pr view"*"--json headRefName"*)
        echo "${FAKE_HEAD_BRANCH}"
        ;;
    "pr view"*"--json headRefOid"*)
        echo "${FAKE_HEAD_SHA}"
        ;;
    "pr view"*"--json isCrossRepository"*)
        echo "${FAKE_IS_FORK:-false}"
        ;;
    "pr view"*"--json commits"*)
        echo '{"commits": []}'
        ;;
    "pr checkout"*)
        printf 'CHECKOUT_INVOKED\\n' >> "$FAKE_CALL_LOG"
        echo "${FAKE_HEAD_BRANCH}" > "$FAKE_BRANCH_FILE"
        exit 0
        ;;
    *)
        exit 0
        ;;
esac
"""

_FAKE_GIT = """#!/usr/bin/env bash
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
        echo "{_FAKE_SHA}"
        ;;
    ls-remote)
        if [[ -n "$FAKE_REMOTE_SHA" ]] ; then
            printf '%s\\t%s\\n' "$FAKE_REMOTE_SHA" "$3"
        fi
        ;;
    diff|fetch|merge|status)
        exit 0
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
    "review pr"*)
        exit 0
        ;;
    "review gate"*)
        cat "$FAKE_GATE_JSON"
        exit "$FAKE_GATE_RC"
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
printf 'CI_LOCAL_INVOKED\\n' >> "$FAKE_CALL_LOG"
exit "${FAKE_CI_RC:-0}"
"""

_GATE_JSON_MERGE_READY = """{
    "head_sha": "%s",
    "outcome": "APPROVE",
    "merge": true,
    "reasons": [],
    "facts": {
        "ci_green": true,
        "spec_covered": true,
        "spec_coverage_known": true,
        "review_complete": true,
        "review_integrity_known": true,
        "threads_read": true
    }
}
"""


def _make_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)


def _build_fixture_repo(tmp_path: Path) -> Path:
    fixture_root = tmp_path / "fixture_repo"
    fixture_scripts = fixture_root / "scripts"
    fixture_scripts.mkdir(parents=True)
    shutil.copyfile(_REAL_SAFE_MERGE, fixture_scripts / "safe_merge.sh")
    (fixture_scripts / "safe_merge.sh").chmod(0o755)
    _make_executable(fixture_scripts / "ci_local.sh", _FAKE_CI_LOCAL)
    return fixture_root


def _build_fake_bin(tmp_path: Path) -> Path:
    fake_bin = tmp_path / "fake_bin"
    fake_bin.mkdir()
    _make_executable(fake_bin / "gh", _FAKE_GH)
    _make_executable(fake_bin / "git", _FAKE_GIT)
    _make_executable(fake_bin / "repoach", _FAKE_REPOACH)
    _make_executable(fake_bin / "sleep", _FAKE_SLEEP)
    return fake_bin


def _run_safe_merge(
    fixture_root: Path,
    fake_bin: Path,
    call_log: Path,
    args: list[str],
    stdin_text: str,
    env_overrides: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PATH"] = f"{fake_bin}{os.pathsep}{env.get('PATH', '')}"
    env["FAKE_CALL_LOG"] = str(call_log)
    env["FAKE_HEAD_BRANCH"] = _FAKE_HEAD_BRANCH
    env["FAKE_HEAD_SHA"] = _FAKE_SHA
    branch_file = fixture_root / "current_branch"
    branch_file.write_text("develop\n", encoding="utf-8")
    env["FAKE_BRANCH_FILE"] = str(branch_file)
    if env_overrides:
        env.update(env_overrides)
    # Ensure repoach module is importable for the verdict helpers
    src_path = str(_REPO_ROOT / "src")
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = src_path + (os.pathsep + existing_pp if existing_pp else "")
    return subprocess.run(
        [str(fixture_root / "scripts" / "safe_merge.sh"), *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        env=env,
        cwd=fixture_root,
        timeout=30,
    )


class TestForkPrNeverChecksOutNorRunsCiLocalAndMerges:
    """AC1 + AC2: fork PR skips checkout and local CI, merges on green gate."""

    def test_fork_pr_skips_checkout_and_ci_local_and_merges(self, tmp_path: Path) -> None:
        fixture_root = _build_fixture_repo(tmp_path)
        fake_bin = _build_fake_bin(tmp_path)
        call_log = tmp_path / "calls.log"
        gate_file = tmp_path / "gate.json"
        gate_file.write_text(_GATE_JSON_MERGE_READY % _FAKE_SHA, encoding="utf-8")

        result = _run_safe_merge(
            fixture_root,
            fake_bin,
            call_log,
            ["42"],
            stdin_text="",
            env_overrides={
                "FAKE_IS_FORK": "true",
                "FAKE_REMOTE_SHA": _FAKE_SHA,
                "FAKE_GATE_JSON": str(gate_file),
                "FAKE_GATE_RC": "0",
            },
        )

        combined = result.stdout + result.stderr
        calls = call_log.read_text() if call_log.exists() else ""

        assert result.returncode == 0, combined
        assert "CHECKOUT_INVOKED" not in calls, f"gh pr checkout called: {calls}"
        assert "CI_LOCAL_INVOKED" not in calls, f"ci_local.sh called: {calls}"
        assert "repoach review pr 42" in calls, calls
        assert "repoach review gate 42" in calls, calls
        assert "MERGE_FAKE_INVOKED" in calls, calls
        assert "fork PR" in combined
        assert "local checkout stays on trusted branch" in combined
        assert "local CI disabled" in combined


class TestForkPrStep6UsesRefsPullHeadAndOmitsDeleteBranch:
    """AC3: fork PR uses refs/pull/<N>/head for fresh-head check and omits --delete-branch."""

    def test_fork_pr_ls_remote_refs_pull_head_and_merge_no_delete_branch(
        self, tmp_path: Path
    ) -> None:
        fixture_root = _build_fixture_repo(tmp_path)
        fake_bin = _build_fake_bin(tmp_path)
        call_log = tmp_path / "calls.log"
        gate_file = tmp_path / "gate.json"
        gate_file.write_text(_GATE_JSON_MERGE_READY % _FAKE_SHA, encoding="utf-8")

        result = _run_safe_merge(
            fixture_root,
            fake_bin,
            call_log,
            ["42"],
            stdin_text="",
            env_overrides={
                "FAKE_IS_FORK": "true",
                "FAKE_REMOTE_SHA": _FAKE_SHA,
                "FAKE_GATE_JSON": str(gate_file),
                "FAKE_GATE_RC": "0",
            },
        )

        calls = call_log.read_text()

        assert result.returncode == 0, result.stdout + result.stderr
        assert "git ls-remote origin refs/pull/42/head" in calls, calls
        merge_lines = [line for line in calls.splitlines() if line.startswith("gh pr merge 42")]
        assert merge_lines, f"no gh pr merge call: {calls}"
        merge_cmd = merge_lines[0]
        assert "--match-head-commit" in merge_cmd, merge_cmd
        assert _FAKE_SHA in merge_cmd, merge_cmd
        assert "--delete-branch" not in merge_cmd, merge_cmd
        assert "--body-file -" in merge_cmd, merge_cmd


class TestForkPrHeadMovingRefusesWithoutOverride:
    """AC4: head moving between step 1 and step 6 → non-overridable refusal."""

    def test_fork_pr_moving_head_refuses_non_overridable(self, tmp_path: Path) -> None:
        fixture_root = _build_fixture_repo(tmp_path)
        fake_bin = _build_fake_bin(tmp_path)
        call_log = tmp_path / "calls.log"
        gate_file = tmp_path / "gate.json"
        gate_file.write_text(_GATE_JSON_MERGE_READY % _FAKE_SHA, encoding="utf-8")

        result = _run_safe_merge(
            fixture_root,
            fake_bin,
            call_log,
            ["42"],
            stdin_text="",
            env_overrides={
                "FAKE_IS_FORK": "true",
                "FAKE_REMOTE_SHA": _OTHER_SHA,
                "FAKE_GATE_JSON": str(gate_file),
                "FAKE_GATE_RC": "0",
            },
        )

        combined = result.stdout + result.stderr
        calls = call_log.read_text()

        assert result.returncode == 1, combined
        assert "stale head detected" in combined, combined
        assert "initial_head=" in combined, combined
        assert "api_head=" in combined, combined
        assert "remote_head=" in combined, combined
        assert "Type 'merge' to proceed" not in combined, combined
        assert "MERGE_FAKE_INVOKED" not in calls, calls


class TestSameRepoPrKeepsDeleteBranchAndAddsMatchHeadCommit:
    """AC5 + AC6: same-repo PR keeps --delete-branch and gains --match-head-commit."""

    def test_same_repo_keeps_delete_branch_and_adds_match_head_commit(self, tmp_path: Path) -> None:
        fixture_root = _build_fixture_repo(tmp_path)
        fake_bin = _build_fake_bin(tmp_path)
        call_log = tmp_path / "calls.log"
        gate_file = tmp_path / "gate.json"
        gate_file.write_text(_GATE_JSON_MERGE_READY % _FAKE_SHA, encoding="utf-8")

        result = _run_safe_merge(
            fixture_root,
            fake_bin,
            call_log,
            ["42"],
            stdin_text="",
            env_overrides={
                "FAKE_IS_FORK": "false",
                "FAKE_REMOTE_SHA": _FAKE_SHA,
                "FAKE_GATE_JSON": str(gate_file),
                "FAKE_GATE_RC": "0",
            },
        )

        combined = result.stdout + result.stderr
        calls = call_log.read_text()

        assert result.returncode == 0, combined
        assert "CHECKOUT_INVOKED" in calls, calls
        assert "CI_LOCAL_INVOKED" in calls, calls
        assert "git ls-remote origin refs/heads/fork-head-branch" in calls, calls
        merge_lines = [line for line in calls.splitlines() if line.startswith("gh pr merge 42")]
        assert merge_lines, f"no gh pr merge call: {calls}"
        merge_cmd = merge_lines[0]
        assert "--match-head-commit" in merge_cmd, merge_cmd
        assert _FAKE_SHA in merge_cmd, merge_cmd
        assert "--delete-branch" in merge_cmd, merge_cmd
        assert "--body-file -" in merge_cmd, merge_cmd
