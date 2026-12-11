"""``repoach ci approve-fork``: SHA-bound approval of fork CI runs (SP-FORK-CI-SHA-BOUND-APPROVAL).

Pure logic with injected ``gh``/``git`` seams so every decision is testable
with real boundary fakes. The command replaces the GitHub web UI "Approve
and run" button with a fail-closed CLI that enforces the exact commit the
maintainer inspected and the ``.github/**`` freeze before any workflow
executes.
"""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, Field

from ..core.logging import get_logger
from ..forge.runner import CommandResult, spawn

_log = get_logger(__name__)

EXPECTED_BASE_REF = "develop"
DEVELOP_REF = "origin/develop"
PROTECTED_WORKFLOW_PATHS = (
    ".github/workflows/ci.yml",
    ".github/workflows/shellcheck.yml",
    ".github/affected-jobs.toml",
)
APPROVABLE_RUN_PATHS = frozenset({".github/workflows/ci.yml", ".github/workflows/shellcheck.yml"})
_HEAD_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


class GhSeams(Protocol):
    """Process boundary for ``approve-fork``: ``gh`` and ``git`` subprocesses."""

    def run_gh(self, args: list[str]) -> CommandResult:
        """Run a ``gh`` subcommand and return its captured result."""
        ...

    def run_git(self, args: list[str]) -> CommandResult:
        """Run a ``git`` subcommand and return its captured result."""
        ...


class CliGhSeams:
    """Real seams: spawn ``gh`` / ``git`` in the project checkout."""

    def __init__(self, cwd: Path, timeout_s: int = 60) -> None:
        self._cwd = cwd
        self._timeout_s = timeout_s

    def run_gh(self, args: list[str]) -> CommandResult:
        """Run a ``gh`` subcommand and return its captured result."""
        gh = shutil.which("gh")
        if gh is None:
            return CommandResult(
                returncode=127,
                stdout="",
                stderr="gh CLI not installed",
                argv=["gh", *args],
            )
        return spawn([gh, *args], cwd=self._cwd, timeout_s=self._timeout_s)

    def run_git(self, args: list[str]) -> CommandResult:
        """Run a ``git`` subcommand and return its captured result."""
        git = shutil.which("git")
        if git is None:
            return CommandResult(
                returncode=127,
                stdout="",
                stderr="git not installed",
                argv=["git", *args],
            )
        return spawn([git, *args], cwd=self._cwd, timeout_s=self._timeout_s)


class HeldRun(BaseModel):
    """A held run at the target SHA with a disallowed workflow path."""

    run_id: int
    path: str


class ApprovalReport(BaseModel):
    """Report printed as JSON by ``repoach ci approve-fork``."""

    pr_number: int
    head: str
    dry_run: bool
    ok: bool
    refusal: str | None = None
    api_head: str | None = None
    ls_remote_head: str | None = None
    merge_commit_sha: str | None = None
    files_checked: int = 0
    eligible_run_ids: list[int] = Field(default_factory=list)
    held_back: list[HeldRun] = Field(default_factory=list)
    approved_run_ids: list[int] = Field(default_factory=list)


class _ApprovalRefusalError(Exception):
    """Internal: a fail-closed check refused the approval."""

    pass


def _touches_github_dir(path: str) -> bool:
    """True if ``path`` is ``.github`` or lives under ``.github/``."""
    normalized = path.replace("\\", "/").lstrip("/")
    return normalized == ".github" or normalized.startswith(".github/")


def _is_rest_fork_pr(pr: dict[str, Any]) -> bool:
    """True when a REST pull request payload describes a true fork PR.

    The REST ``GET /pulls/<N>`` payload never carries GraphQL's
    ``isCrossRepository``, so provenance is read fail-closed from the
    ``head.repo`` and ``base.repo`` objects. A strict integer ``id`` pair is
    authoritative; when ids are absent the comparison falls back to a
    case-insensitive ``full_name`` pair. Missing or malformed repository
    metadata (deleted fork, ``None``, non-dict, bool ids, empty names) is
    treated as not-a-fork.

    Args:
        pr: Pull request object as returned by the GitHub REST API.

    Returns:
        True only when both repository objects are present and identify
        different repositories; False otherwise.
    """
    base = pr.get("base")
    head = pr.get("head")
    if not isinstance(base, dict) or not isinstance(head, dict):
        return False
    base_repo = base.get("repo")
    head_repo = head.get("repo")
    if not isinstance(base_repo, dict) or not isinstance(head_repo, dict):
        return False
    head_id = head_repo.get("id")
    base_id = base_repo.get("id")
    if head_id is not None or base_id is not None:
        if (
            isinstance(head_id, int)
            and not isinstance(head_id, bool)
            and isinstance(base_id, int)
            and not isinstance(base_id, bool)
        ):
            return head_id != base_id
        return False
    head_name = head_repo.get("full_name")
    base_name = base_repo.get("full_name")
    if isinstance(head_name, str) and head_name and isinstance(base_name, str) and base_name:
        return head_name.casefold() != base_name.casefold()
    return False


def _gh_json(seams: GhSeams, args: list[str]) -> Any:
    """Run ``gh`` with ``args`` and return parsed JSON; raise on failure."""
    res = seams.run_gh(args)
    if not res.ok:
        raise _ApprovalRefusalError(
            f"gh {' '.join(args)} failed ({res.returncode}): {res.stderr[:200]}"
        )
    try:
        return json.loads(res.stdout)
    except json.JSONDecodeError as exc:
        raise _ApprovalRefusalError(f"gh {' '.join(args)} returned invalid JSON: {exc}") from exc


def _gh_list(seams: GhSeams, endpoint: str) -> list[Any]:
    """Run ``gh api --paginate --slurp <endpoint>`` and flatten pages."""
    payload = _gh_json(seams, ["api", "--paginate", "--slurp", endpoint])
    if not isinstance(payload, list):
        raise _ApprovalRefusalError(f"gh api --paginate --slurp {endpoint} did not return a list")
    if payload and all(isinstance(p, list) for p in payload):
        return [item for page in payload for item in page]
    return payload


def _ls_remote_head(seams: GhSeams, pr_number: int) -> str:
    """Return the SHA from ``git ls-remote origin refs/pull/<N>/head``."""
    res = seams.run_git(["ls-remote", "origin", f"refs/pull/{pr_number}/head"])
    if not res.ok:
        raise _ApprovalRefusalError(
            f"git ls-remote origin refs/pull/{pr_number}/head failed ({res.returncode}): {res.stderr[:200]}"
        )
    line = res.stdout.strip().splitlines()
    if not line:
        raise _ApprovalRefusalError(f"pull head 'refs/pull/{pr_number}/head' not found on origin")
    sha = line[0].split()[0]
    if not _HEAD_SHA_RE.fullmatch(sha):
        raise _ApprovalRefusalError(f"ls-remote returned non-SHA: {sha!r}")
    return sha


def _blob_sha_at_ref(seams: GhSeams, ref: str, path: str) -> str:
    """Blob SHA of ``path`` at ``ref`` via GitHub Contents API."""
    payload = _gh_json(seams, ["api", f"repos/:owner/:repo/contents/{path}?ref={ref}"])
    sha = payload.get("sha") if isinstance(payload, dict) else None
    if not isinstance(sha, str) or not sha:
        raise _ApprovalRefusalError(f"blob SHA of {path} at {ref} unavailable")
    return sha


def _blob_sha_on_develop(seams: GhSeams, path: str) -> str:
    """Blob SHA of ``path`` on ``origin/develop`` via local ``git ls-tree``."""
    res = seams.run_git(["ls-tree", DEVELOP_REF, "--", path])
    if not res.ok:
        raise _ApprovalRefusalError(
            f"git ls-tree {DEVELOP_REF} -- {path} failed ({res.returncode}): {res.stderr[:200]}"
        )
    for line in res.stdout.strip().splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[1] == "blob":
            return parts[2]
    raise _ApprovalRefusalError(f"{path} not found on {DEVELOP_REF}")


def _workflow_runs(seams: GhSeams, head: str) -> list[dict[str, Any]]:
    """All workflow runs for ``head`` (paginated, flattened)."""
    pages = _gh_list(
        seams, f"repos/:owner/:repo/actions/runs?head_sha={head}&event=pull_request&per_page=100"
    )
    runs: list[dict[str, Any]] = []
    for page in pages:
        if isinstance(page, dict):
            batch = page.get("workflow_runs")
            if isinstance(batch, list):
                runs.extend(r for r in batch if isinstance(r, dict))
        elif isinstance(page, list):
            runs.extend(r for r in page if isinstance(r, dict))
    return runs


def run_approval(
    pr_number: int,
    head: str,
    seams: GhSeams,
    *,
    dry_run: bool = False,
) -> ApprovalReport:
    """Evaluate and (optionally) execute the fork CI approval.

    Args:
        pr_number: Pull request number.
        head: Full 40-hex commit SHA the maintainer inspected.
        seams: Injected ``gh``/``git`` process boundary.
        dry_run: When true, print plan and emit zero ``POST /approve``.

    Returns:
        ``ApprovalReport`` with ``ok`` and either ``refusal`` or ``approved_run_ids``.
    """
    normalized = head.strip().lower()
    report = ApprovalReport(pr_number=pr_number, head=normalized, dry_run=dry_run, ok=False)

    try:
        # 1. --head must be a full 40-hex SHA
        if _HEAD_SHA_RE.fullmatch(normalized) is None:
            raise _ApprovalRefusalError("--head must be a full 40-hex-character SHA")

        # 2. PR view: open, base=develop, is_cross_repository=true
        pr = _gh_json(seams, ["api", f"repos/:owner/:repo/pulls/{pr_number}"])
        if not isinstance(pr, dict):
            raise _ApprovalRefusalError("pull request payload is not an object")

        state = pr.get("state")
        base = pr.get("base") or {}
        head_info = pr.get("head") or {}
        if state != "open":
            raise _ApprovalRefusalError(f"pull request #{pr_number} is {state!r}, not open")
        if base.get("ref") != EXPECTED_BASE_REF:
            raise _ApprovalRefusalError(
                f"pull request #{pr_number} targets {base.get('ref')!r}, expected {EXPECTED_BASE_REF!r}"
            )
        if not _is_rest_fork_pr(pr):
            raise _ApprovalRefusalError(
                "pull request is not a cross-repository (fork) pull request"
            )

        api_head = head_info.get("sha")
        merge_commit_sha = pr.get("merge_commit_sha")
        changed_files = pr.get("changed_files")

        if not isinstance(api_head, str):
            raise _ApprovalRefusalError("pull request head.sha unavailable")
        report.api_head = api_head
        if isinstance(merge_commit_sha, str):
            report.merge_commit_sha = merge_commit_sha
        if api_head != normalized:
            raise _ApprovalRefusalError(f"API head {api_head} != --head {normalized}")

        # 3. ls-remote must match --head
        ls_remote = _ls_remote_head(seams, pr_number)
        report.ls_remote_head = ls_remote
        if ls_remote != normalized:
            raise _ApprovalRefusalError(
                f"ls-remote head {ls_remote} != --head {normalized} (TOCTOU: fork head moved)"
            )

        # 4. Full paginated file list; len == changed_files; no .github/ touch
        files = _gh_list(seams, f"repos/:owner/:repo/pulls/{pr_number}/files?per_page=100")
        if not isinstance(changed_files, int) or len(files) != changed_files:
            raise _ApprovalRefusalError(
                f"file list incomplete: {len(files)} read vs changed_files={changed_files}"
            )
        for f in files:
            for key in ("filename", "previous_filename"):
                p = f.get(key)
                if isinstance(p, str) and _touches_github_dir(p):
                    raise _ApprovalRefusalError(f"pull request touches protected path {p!r}")
        report.files_checked = len(files)

        # 5. Blob SHAs at merge_commit_sha must match origin/develop
        if not isinstance(merge_commit_sha, str) or not merge_commit_sha:
            raise _ApprovalRefusalError(
                "merge_commit_sha unavailable (conflict or not yet computed)"
            )
        for path in PROTECTED_WORKFLOW_PATHS:
            at_merge = _blob_sha_at_ref(seams, merge_commit_sha, path)
            on_develop = _blob_sha_on_develop(seams, path)
            if at_merge != on_develop:
                raise _ApprovalRefusalError(f"{path} at merge commit differs from {DEVELOP_REF}")

        # 6. Filter runs: head_sha == head, action_required, allowed paths
        runs = _workflow_runs(seams, normalized)
        eligible: list[int] = []
        held: list[HeldRun] = []
        for run in runs:
            if run.get("head_sha") != normalized:
                continue
            status = run.get("status")
            conclusion = run.get("conclusion")
            if status != "action_required" and conclusion != "action_required":
                continue
            path = run.get("path")
            run_id = run.get("id")
            if path in APPROVABLE_RUN_PATHS and isinstance(run_id, int):
                eligible.append(run_id)
            else:
                held.append(
                    HeldRun(run_id=run_id if isinstance(run_id, int) else -1, path=str(path))
                )
        report.eligible_run_ids = sorted(eligible)
        report.held_back = held

        # 7. POST /approve for each eligible run (unless dry-run)
        if not dry_run:
            for run_id in sorted(eligible):
                res = seams.run_gh(
                    ["api", "--method", "POST", f"repos/:owner/:repo/actions/runs/{run_id}/approve"]
                )
                if not res.ok:
                    raise _ApprovalRefusalError(
                        f"approve POST failed for run {run_id} ({res.returncode}): {res.stderr[:200]}"
                    )
                report.approved_run_ids.append(run_id)

        report.ok = True

    except _ApprovalRefusalError as exc:
        report.refusal = str(exc)
        _log.warning("approve_fork.refused", pr=pr_number, head=normalized, reason=str(exc))

    return report
