"""Auto-merge gate: squash-merge a merge-ready PR into ``develop``.

The gate verifies, in order:

1. **Base branch** is exactly ``develop``.  Bots NEVER auto-merge to
   ``main`` — that promotion is reserved for the human owner.
2. **PR state** is ``OPEN`` and ``mergeable``.  Already-merged or
   conflicted PRs short-circuit with an idempotent no-op.
3. **CI gate** (SP-AUTOMERGE-CI-GATE, SP-AUTO-MERGE-WAITS-FOR-CHECKS-NOT-ITSELF)
   — the committed list of required checks
   (:func:`~repoach.review.merge_wait.required_checks`: ``[auto_merge]``,
   else every job of the ``CI`` workflow) is judged name by name at the
   head by :func:`~repoach.review.merge_wait.judge_required_checks`. A
   check outside the list (the merge job's own run, a review-bot job)
   never makes the merge wait, and a cancelled placeholder next to a real
   run of the same name is ignored. A pending required check skips with
   ``SKIP_CI_PENDING`` naming the check and the workflow whose completion
   re-runs the merge; a check with only cancelled runs skips with
   ``SKIP_CI_CANCELLED``; failures and missing checks are refused with
   ``required_check_failed`` / ``required_check_missing``.
4. **Pure merge gate** (SP-PURE-MERGE-GATE / SP-VERDICT-FLIP 10a) —
   :func:`decide_at_head` re-verifies the findings ledger at the exact
   head: CI green ∧ zero open blocking findings ∧ a complete review ∧
   spec coverage present-when-known ∧ zero open review threads read from
   the forge (SP-OPEN-THREADS-BLOCK-THE-MERGE; an unreadable listing
   refuses).  The self-reported archive verdict
   is NOT consulted (it was a forgeable, stale signal — audit CRITICAL
   #1); the sticky comment is report-only.

When all gates pass, the forge merges with the configured method
(``squash`` by default — ``gh pr merge --squash --delete-branch`` on
GitHub) and the outcome is persisted to L4 ``pr_merges``.

Module-level constants :
    - The ``OUTCOME_*`` names are kept stable so historical L4
      queries keep working.  ``OUTCOME_SKIP_CI`` is the legacy
      umbrella tag preserved for back-compat; new refused-on-CI
      paths emit one of the more specific tags
      (``OUTCOME_SKIP_CI_FAILED``, ``OUTCOME_SKIP_CI_TIMEOUT``,
      ``OUTCOME_SKIP_CI_MISSING``, ``OUTCOME_SKIP_CI_PENDING``,
      ``OUTCOME_SKIP_CI_CANCELLED``).
    - Every attempt is recorded with its head, pending checks, trigger
      and rule version, in ``pr_merges`` and in the PR's
      ``<!-- repoach-merge-attempts:v1 -->`` comment (G5).
    - CI facts come from :meth:`repoach.forge.protocol.Forge.ci_status`
      (SP-UNIVERSAL-FORGE G5): on GitHub the required checks of the
      branch protection when readable, else
      :data:`DEFAULT_REQUIRED_CHECK_NAMES` (re-exported here, it mirrors
      the matrix in ``.github/workflows/ci.yml``); on GitLab the MR's
      ``head_pipeline.status``.
    - The CI-gate wait budget and poll cadence are sourced from
      :class:`repoach.core.config.Settings` at call time
      (``automerge_ci_wait_seconds`` / ``automerge_ci_poll_interval``,
      env-tunable as ``REPOACH_AUTOMERGE_CI_WAIT_SECONDS`` /
      ``REPOACH_AUTOMERGE_CI_POLL_INTERVAL``).  ``wait_seconds=0`` is
      a defined fail-fast contract: exactly one rollup evaluation,
      zero ``sleep`` calls (SP-AUTOMERGE-EVENT-DRIVEN).
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from ..core.config import get_settings
from ..core.logging import get_logger
from ..forge import (
    Forge,
    ForgeError,
    ForgeMergeRefusedError,
    ForgeStateRefusedError,
    MergeMethod,
    PullRequest,
    merge_preferences,
    select_forge,
)
from ..forge.github import DEFAULT_REQUIRED_CHECK_NAMES, classify_required_checks
from ..forge.protocol import WRITABLE_STATES, diff_files
from ..gates.config import (
    GatesConfig,
    RefuterBudget,
    load_gates_config,
    resolve_refuter_budget,
    resolve_refuter_max_judged,
)
from .base_ref import FULL_SHA, BaseRefUnresolvableError, require_forge_pr_base
from .generated_git import resolve_commit
from .git_run import run_git
from .head_reverify import NO_HEAD_TREE, reverify_older_findings, skipped_reverification
from .ledger_format import LedgerCheck, LedgerSkewError
from .ledger_format import check as check_ledger
from .merge_gate import (
    ForkContext,
    ForkFreezeError,
    MergeDecision,
    MergeFacts,
    compute_merge_decision,
    fork_forbidden_paths,
    gather_merge_facts,
)
from .merge_wait import (
    MERGE_RULE_VERSION,
    MergeAttempt,
    check_producers,
    judge_required_checks,
    required_checks,
    trigger_from_env,
    unrearmed_checks,
    upsert_attempt,
)
from .open_threads import OpenThreads, read_open_threads
from .persistence import init_schema, record_merge
from .refuter import Judge, make_refuter_judge
from .review_head import (
    HeadUnavailableError,
    HeadUnresolvedError,
    materialise_head,
    require_head_sha,
)
from .spec_grading import StaleCoverageRecomputeError, refresh_stale_coverage

_log = get_logger(__name__)


@dataclass
class AutoMergeResult:
    """Outcome of one :func:`run_auto_merge` invocation."""

    pr_number: int
    outcome: str
    merged_sha: str | None = None
    notes: str = ""


OUTCOME_MERGED: str = "APPROVE"
OUTCOME_ALREADY_MERGED: str = "ALREADY_MERGED"
OUTCOME_SKIP_BASE: str = "SKIP_BASE"
OUTCOME_SKIP_GATE: str = "SKIP_GATE"
OUTCOME_SKIP_CI: str = "SKIP_CI_RED"
OUTCOME_SKIP_CI_FAILED: str = "SKIP_CI_FAILED"
OUTCOME_SKIP_CI_TIMEOUT: str = "SKIP_CI_TIMEOUT"
OUTCOME_SKIP_CI_MISSING: str = "SKIP_CI_MISSING"
OUTCOME_SKIP_CI_PENDING: str = "SKIP_CI_PENDING"
OUTCOME_SKIP_CI_CANCELLED: str = "SKIP_CI_CANCELLED"
OUTCOME_SKIP_NOT_APPROVED: str = "SKIP_NOT_APPROVED"
OUTCOME_SKIP_DISCUSSIONS: str = "SKIP_DISCUSSIONS_UNRESOLVED"
OUTCOME_SKIP_CONFLICT: str = "SKIP_CONFLICT"
OUTCOME_SKIP_STATE: str = "SKIP_STATE"
OUTCOME_SKIP_CHANGES_REQUESTED: str = "SKIP_CHANGES_REQUESTED"
OUTCOME_SKIP_DRAFT: str = "SKIP_DRAFT"
OUTCOME_SKIP_BLOCKED: str = "SKIP_BLOCKED"
OUTCOME_SKIP_BEHIND: str = "SKIP_BEHIND"
OUTCOME_SKIP_MERGE_STATUS_UNRECOGNIZED: str = "SKIP_MERGE_STATUS_UNRECOGNIZED"
OUTCOME_SKIP_STALE_HEAD: str = "SKIP_STALE_HEAD"
OUTCOME_SKIP_LEDGER_SKEW: str = "SKIP_LEDGER_SKEW"
OUTCOME_SKIP_FORK_MANUAL_MERGE: str = "SKIP_FORK_MANUAL_MERGE"
OUTCOME_FAILED: str = "FAILED"

SUCCESS_OUTCOMES: frozenset[str] = frozenset({OUTCOME_MERGED, OUTCOME_ALREADY_MERGED})
NON_FATAL_SKIP_OUTCOMES: frozenset[str] = frozenset(
    {
        OUTCOME_SKIP_BASE,
        OUTCOME_SKIP_GATE,
        OUTCOME_SKIP_CI,
        OUTCOME_SKIP_CI_FAILED,
        OUTCOME_SKIP_CI_TIMEOUT,
        OUTCOME_SKIP_CI_MISSING,
        OUTCOME_SKIP_CI_PENDING,
        OUTCOME_SKIP_CI_CANCELLED,
        OUTCOME_SKIP_NOT_APPROVED,
        OUTCOME_SKIP_DISCUSSIONS,
        OUTCOME_SKIP_CONFLICT,
        OUTCOME_SKIP_STATE,
        OUTCOME_SKIP_CHANGES_REQUESTED,
        OUTCOME_SKIP_DRAFT,
        OUTCOME_SKIP_BLOCKED,
        OUTCOME_SKIP_BEHIND,
        OUTCOME_SKIP_MERGE_STATUS_UNRECOGNIZED,
        OUTCOME_SKIP_STALE_HEAD,
        OUTCOME_SKIP_LEDGER_SKEW,
        OUTCOME_SKIP_FORK_MANUAL_MERGE,
    }
)

_REFUSAL_OUTCOMES: dict[str, str] = {
    "pending": OUTCOME_SKIP_CI_PENDING,
    "not_approved": OUTCOME_SKIP_NOT_APPROVED,
    "discussions_not_resolved": OUTCOME_SKIP_DISCUSSIONS,
    "conflict": OUTCOME_SKIP_CONFLICT,
    "head_moved": OUTCOME_SKIP_STALE_HEAD,
    "not_open": OUTCOME_SKIP_STATE,
    "requested_changes": OUTCOME_SKIP_CHANGES_REQUESTED,
    "draft": OUTCOME_SKIP_DRAFT,
    "blocked": OUTCOME_SKIP_BLOCKED,
    "behind": OUTCOME_SKIP_BEHIND,
    "unrecognized": OUTCOME_SKIP_MERGE_STATUS_UNRECOGNIZED,
}
"""Forge merge refusals read from facts → non-fatal outcomes; ``refused`` stays FAILED."""

_NAMED_CI_SKIPS: frozenset[str] = frozenset({OUTCOME_SKIP_CI_PENDING, OUTCOME_SKIP_CI_CANCELLED})
"""CI skips whose notes are exactly the verdict's named reason, no rollup dump (G2, G3)."""

__all__ = [
    "DEFAULT_REQUIRED_CHECK_NAMES",
    "classify_required_checks",
]


def merge_exit_code(outcome: str) -> int:
    """Return the process exit code for an auto-merge outcome.

    Returns 0 for success outcomes (merged or already-merged), 5 for
    non-fatal skip outcomes (every gate refusal), and 1 for FAILED or
    any unrecognised string.
    """
    if outcome in SUCCESS_OUTCOMES:
        return 0
    if outcome in NON_FATAL_SKIP_OUTCOMES:
        return 5
    return 1


def _resolve_wait_poll(wait_seconds: int | None, poll_interval: int | None) -> tuple[int, int]:
    """Resolve the CI-gate wait/poll knobs at call time.

    Returns the explicit argument when not ``None``; otherwise reads
    the value from :func:`repoach.core.config.get_settings`
    (``automerge_ci_wait_seconds`` / ``automerge_ci_poll_interval``).
    An explicit argument always wins over the settings default so
    callers (tests, the ``merge-on-ci.yml`` workflow) can override
    the env-sourced budget without mutating the process environment.
    """
    settings = get_settings()
    resolved_wait = wait_seconds if wait_seconds is not None else settings.automerge_ci_wait_seconds
    resolved_poll = (
        poll_interval if poll_interval is not None else settings.automerge_ci_poll_interval
    )
    return resolved_wait, resolved_poll


@dataclass
class CIGateOutcome:
    """Result of :func:`evaluate_ci_gate` — green or refused with reason."""

    green: bool
    outcome_tag: str
    reason: str
    rollup_snapshot: list[dict] = field(default_factory=list)
    pending: list[str] = field(default_factory=list)


def evaluate_ci_gate(
    forge: Forge,
    pr_number: int,
    *,
    required_names: Sequence[str] | None = None,
    wait_seconds: int | None = None,
    poll_interval: int | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    head_sha: str | None = None,
    producers: Mapping[str, str] | None = None,
) -> CIGateOutcome:
    """Block until every required check succeeds, fails, or times out.

    SP-AUTOMERGE-CI-GATE: refuses to merge when any required status
    check is in FAILURE / CANCELLED / TIMED_OUT / ACTION_REQUIRED.
    Pending checks are polled every ``poll_interval`` seconds for up
    to ``wait_seconds`` total before timing out.  Both default from
    :class:`repoach.core.config.Settings` (``REPOACH_AUTOMERGE_CI_WAIT_SECONDS``
    / ``REPOACH_AUTOMERGE_CI_POLL_INTERVAL``) when not given explicitly;
    ``wait_seconds=0`` means exactly one rollup evaluation with zero
    ``sleep`` calls (SP-AUTOMERGE-EVENT-DRIVEN).  Facts come from the
    head commit's check-runs (``head_sha`` when given, else resolved
    per poll so a mid-poll push is still judged at the fresh head);
    the PR ``statusCheckRollup`` is only a fallback when the commit
    API fails. Both live behind :meth:`Forge.ci_status`; ``required_names``
    ``None`` lets the forge resolve them (SP-UNIVERSAL-FORGE G5).

    On GitHub the forge's buckets are not trusted: the check runs are
    re-judged by :func:`~repoach.review.merge_wait.judge_required_checks`
    over ``required_names`` only (SP-AUTO-MERGE-WAITS-FOR-CHECKS-NOT-ITSELF
    G1). Still pending at the deadline is ``SKIP_CI_PENDING`` with
    ``wait_seconds=0`` (the event-driven contract: the producing
    workflow's completion re-runs the merge, ``producers`` names it) and
    ``SKIP_CI_TIMEOUT`` after a real wait. GitLab keeps its one pipeline
    fact.
    """
    wait_seconds, poll_interval = _resolve_wait_poll(wait_seconds, poll_interval)
    deadline = monotonic() + wait_seconds
    last_snapshot: list[dict] = []
    poll_count = 0

    _log.info(
        "auto_merge.ci_gate_started",
        pr_number=pr_number,
        wait_seconds=wait_seconds,
        poll_interval=poll_interval,
        required_names=list(required_names) if required_names is not None else None,
    )

    while True:
        try:
            status = forge.ci_status(pr_number, head_sha=head_sha, required=required_names)
        except ForgeError as exc:
            poll_count += 1
            _log.error(
                "auto_merge.ci_gate_fetch_failed",
                pr_number=pr_number,
                poll=poll_count,
                error=exc.message[:200],
            )
            return CIGateOutcome(
                green=False,
                outcome_tag=OUTCOME_SKIP_CI,
                reason=exc.message,
                rollup_snapshot=[],
            )
        poll_count += 1
        last_snapshot = [
            {
                "name": check.name,
                "status": check.status,
                "conclusion": check.conclusion,
                "startedAt": check.started_at,
            }
            for check in status.checks
        ]
        failed, pending, missing = status.failed, status.pending, status.missing
        cancelled: list[str] = []
        pending_note = ""
        failed_note = ""
        if getattr(forge, "name", "") == "github":
            verdict = judge_required_checks(
                status.checks,
                status.required or list(required_names or ()),
                head_sha or "",
                producers=producers,
            )
            failed, pending, missing = verdict.failed, verdict.pending, verdict.missing
            cancelled = verdict.cancelled
            pending_note = verdict.note() if verdict.state == "pending" else ""
            failed_note = verdict.note() if verdict.state == "failed" else ""
        _log.info(
            "auto_merge.ci_gate_poll",
            pr_number=pr_number,
            poll=poll_count,
            n_failed=len(failed),
            n_pending=len(pending),
            n_missing=len(missing),
            failed=failed[:5],
            pending=pending[:5],
        )
        if failed:
            return CIGateOutcome(
                green=False,
                outcome_tag=OUTCOME_SKIP_CI_FAILED,
                reason=failed_note or f"required_check_failed: {', '.join(failed)}",
                rollup_snapshot=last_snapshot,
            )
        if cancelled and not pending:
            return CIGateOutcome(
                green=False,
                outcome_tag=OUTCOME_SKIP_CI_CANCELLED,
                reason=f"cancelled with no other run: {', '.join(cancelled)}",
                rollup_snapshot=last_snapshot,
            )
        if missing and not pending:
            return CIGateOutcome(
                green=False,
                outcome_tag=OUTCOME_SKIP_CI_MISSING,
                reason=f"required_check_missing: {', '.join(missing)}",
                rollup_snapshot=last_snapshot,
            )
        if not pending and not missing:
            return CIGateOutcome(
                green=True,
                outcome_tag=OUTCOME_MERGED,
                reason="all required checks succeeded",
                rollup_snapshot=last_snapshot,
            )
        if monotonic() >= deadline and wait_seconds == 0 and pending:
            return CIGateOutcome(
                green=False,
                outcome_tag=OUTCOME_SKIP_CI_PENDING,
                reason=pending_note or f"pending: {', '.join(pending)}",
                rollup_snapshot=last_snapshot,
                pending=list(pending),
            )
        if monotonic() >= deadline:
            return CIGateOutcome(
                green=False,
                outcome_tag=OUTCOME_SKIP_CI_TIMEOUT,
                reason=(
                    "required_check_timed_out: "
                    + ", ".join(pending + missing)
                    + f" (deadline {wait_seconds}s)"
                ),
                rollup_snapshot=last_snapshot,
                pending=list(pending),
            )
        sleep(poll_interval)


def required_checks_green(
    forge: Forge,
    pr_number: int,
    *,
    required_names: Sequence[str] | None = None,
    wait_seconds: int | None = None,
    poll_interval: int | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[bool, str]:
    """Backward-compatible wrapper around :func:`evaluate_ci_gate`.

    Returns ``(green, reason)``.  Callers that need the structured
    outcome tag or rollup snapshot should call ``evaluate_ci_gate``
    directly.
    """
    wait_seconds, poll_interval = _resolve_wait_poll(wait_seconds, poll_interval)
    outcome = evaluate_ci_gate(
        forge,
        pr_number,
        required_names=required_names,
        wait_seconds=wait_seconds,
        poll_interval=poll_interval,
        monotonic=monotonic,
        sleep=sleep,
    )
    return outcome.green, outcome.reason


def resolve_required_checks(
    forge: Forge, required_names: Sequence[str] | None, root: Path, *, read_forge: bool = True
) -> tuple[list[str] | None, dict[str, str]]:
    """The required check names the merge waits on, and which workflow re-arms each.

    GitHub: ``required_names`` when given, else the committed list
    (:func:`~repoach.review.merge_wait.required_checks`). A required check
    no re-arming workflow produces is logged
    (``auto_merge.required_check_not_rearmed``), and so is a check the
    forge enforces that the list lacks:
    ``forge requires <names> not in [auto_merge].required_checks``. The
    decision still runs on the list; ``read_forge`` False (the read-only
    ``review gate``) skips that protection read. GitLab keeps its one pipeline fact:
    the names pass through unchanged and nothing is re-armed by name.
    """
    if getattr(forge, "name", "") == "gitlab":
        return (list(required_names) if required_names is not None else None), {}
    names = list(required_names) if required_names is not None else required_checks(root)
    for problem in unrearmed_checks(root, names):
        _log.warning("auto_merge.required_check_not_rearmed", problem=problem)
    protection = forge.branch_protection(get_settings().integration_branch) if read_forge else None
    if protection is not None and protection.readable:
        unlisted = [name for name in protection.required_checks if name not in names]
        if unlisted:
            _log.warning(
                "auto_merge.forge_requires_unlisted",
                detail=f"forge requires {unlisted} not in [auto_merge].required_checks",
            )
    return names, check_producers(root)


def _summarise_rollup(rollup: Sequence[dict]) -> str:
    """Compact JSON summary of a status-check rollup for L4 ``notes``.

    Keeps only ``name`` + ``status`` + ``conclusion`` to avoid blowing
    up the 1000-char ``notes`` cap and to stay grep-friendly.
    """
    summary = [
        {
            "name": str(entry.get("name") or ""),
            "status": str(entry.get("status") or ""),
            "conclusion": str(entry.get("conclusion") or ""),
        }
        for entry in rollup
    ]
    return json.dumps(summary, separators=(",", ":"))


def merge_change(
    forge: Forge,
    pr_number: int,
    *,
    method: MergeMethod = MergeMethod.SQUASH,
    delete_branch: bool = True,
    head_sha: str | None = None,
) -> tuple[bool, str | None, str, str]:
    """Merge through the forge and return ``(ok, merge_sha, log, refusal)``.

    On GitHub this runs ``gh pr merge --<method> [--match-head-commit
    <sha>] [--delete-branch]``; the merge commit SHA is extracted from
    its output when present so callers can persist it to L4 for audit.

    Args:
        forge: The forge the PR lives on.
        pr_number: PR / MR to merge.
        method: The configured merge method.
        delete_branch: When True, also delete the head branch.
        head_sha: The head the gate decided at; the forge refuses to
            merge any other.

    Returns:
        ``(ok, merge_sha_or_None, log_tail, refusal)`` — ``refusal`` is
        ``""`` on success, else the forge's
        :attr:`~repoach.forge.ForgeMergeRefusedError.reason`
        (``refused`` for any other forge error).
    """
    try:
        result = forge.merge(
            pr_number, method=method, delete_branch=delete_branch, head_sha=head_sha
        )
    except ForgeMergeRefusedError as exc:
        return False, None, exc.message[-500:], exc.reason
    except ForgeStateRefusedError as exc:
        return False, None, exc.message[-500:], "not_open"
    except ForgeError as exc:
        return False, None, exc.message[-500:], "refused"
    return True, result.sha, result.message[-500:], ""


def _head_sha_or_empty(forge: Forge, pr_number: int) -> str:
    """The forge's head SHA for ``pr_number``, ``""`` when it cannot be read."""
    try:
        return forge.head_sha(pr_number)
    except ForgeError as exc:
        _log.warning(
            "auto_merge.head_sha_unavailable", pr_number=pr_number, error=exc.message[:200]
        )
        return ""


def _pull_request_or_none(forge: Forge, pr_number: int) -> PullRequest | None:
    """The PR metadata, ``None`` when it cannot be read (callers fail closed)."""
    try:
        return forge.pull_request(pr_number)
    except ForgeError as exc:
        _log.warning("auto_merge.pr_view_failed", pr_number=pr_number, error=exc.message[:200])
        return None


def _fork_context_of(pr: PullRequest | None) -> ForkContext:
    """Derive the single explicit :class:`ForkContext` for a pull request."""
    return ForkContext.from_cross_repository(None if pr is None else pr.is_cross_repository)


def _resolve_trusted_fork_base(
    repo_root: Path | None,
    base_ref: str | None,
    verified_head: str,
    *,
    forge: Forge,
) -> str | None:
    """Resolve an immutable merge-base SHA from a fresh ``origin/<base_ref>`` fetch.

    Always refreshes ``refs/remotes/origin/<base_ref>`` via ``forge.git`` and
    never falls back to a stale remote-tracking ref or a local
    ``refs/heads/<base_ref>``. Binds the merge-base explicitly against
    ``verified_head``.

    Args:
        repo_root: The local checkout pinned at ``verified_head``.
        base_ref: The PR's bare target branch name on ``origin``.
        verified_head: The full commit SHA already verified by the gate.
        forge: The forge whose clone fetches ``origin/<base_ref>``.

    Returns:
        The full merge-base commit SHA, or ``None`` when any check or fetch
        fails (callers fail closed).
    """
    if repo_root is None or not base_ref or not FULL_SHA.fullmatch(verified_head):
        return None
    if resolve_commit(repo_root, "HEAD") != verified_head:
        return None
    branch = base_ref.strip()
    if not branch or branch.startswith(("-", "refs/")):
        return None
    if run_git(repo_root, "check-ref-format", f"refs/heads/{branch}").returncode != 0:
        return None
    remote_ref = f"refs/remotes/origin/{branch}"
    fetched = forge.git(["fetch", "--quiet", "origin", f"+refs/heads/{branch}:{remote_ref}"])
    if not fetched.ok:
        return None
    base_tip = resolve_commit(repo_root, remote_ref)
    if base_tip is None or not FULL_SHA.fullmatch(base_tip):
        return None
    found = run_git(repo_root, "merge-base", base_tip, verified_head)
    if found.returncode != 0:
        return None
    merge_base_sha = found.stdout.decode("utf-8", errors="replace").strip()
    if not FULL_SHA.fullmatch(merge_base_sha):
        return None
    return merge_base_sha


def _read_fork_protected_paths(
    repo_root: Path | None, verified_head: str, trusted_base: str | None
) -> tuple[bool, list[str], ForkFreezeError | None]:
    """Read complete changed paths from an immutable verified head and base.

    Args:
        repo_root: The trusted local checkout materialised at ``verified_head``.
        verified_head: The full SHA already verified by the gate.
        trusted_base: The full merge-base SHA resolved from the trusted base.

    Returns:
        ``(checked, protected_paths, error)``. ``checked`` is true only when
        local git proved that ``repo_root`` is exactly ``verified_head``,
        ``trusted_base`` is an ancestor commit of ``verified_head``, and
        returned complete NUL-delimited paths from ``trusted_base`` to that
        head with rename detection disabled.
    """
    if repo_root is None or not FULL_SHA.fullmatch(verified_head):
        return False, [], ForkFreezeError.HEAD_UNAVAILABLE
    if resolve_commit(repo_root, "HEAD") != verified_head:
        return False, [], ForkFreezeError.HEAD_UNAVAILABLE
    if not trusted_base or not FULL_SHA.fullmatch(trusted_base):
        return False, [], ForkFreezeError.BASE_UNAVAILABLE
    if resolve_commit(repo_root, trusted_base) != trusted_base:
        return False, [], ForkFreezeError.BASE_UNAVAILABLE
    ancestor = run_git(repo_root, "merge-base", "--is-ancestor", trusted_base, verified_head)
    if ancestor.returncode != 0:
        return False, [], ForkFreezeError.BASE_UNAVAILABLE
    result = run_git(
        repo_root,
        "diff",
        "--name-only",
        "--no-renames",
        "-z",
        trusted_base,
        verified_head,
        "--",
    )
    if result.returncode != 0:
        return False, [], ForkFreezeError.PATHS_UNAVAILABLE
    if not result.stdout:
        return True, [], None
    if not result.stdout.endswith(b"\0"):
        return False, [], ForkFreezeError.PATHS_INCOMPLETE
    raw_paths = result.stdout[:-1].split(b"\0")
    if any(not raw for raw in raw_paths):
        return False, [], ForkFreezeError.PATHS_INCOMPLETE
    try:
        paths = [path.decode("utf-8") for path in raw_paths]
    except UnicodeDecodeError:
        _log.warning("auto_merge.fork_paths_invalid_utf8", head_sha=verified_head[:12])
        return False, [], ForkFreezeError.PATHS_INCOMPLETE
    return True, fork_forbidden_paths(paths), None


@dataclass
class GateEvaluation:
    """The pure-gate evaluation shared by auto-merge and the gate CLI.

    Both paths reach the same :func:`decide_at_head` unit, so the merge
    decision is byte-identical whether it is computed by the CI
    ``auto_merge`` job or by the operator's ``safe_merge.sh`` tool — the
    two can never drift into different answers.

    Attributes:
        head_sha: The head the gate decided against.
        ci_gate: The CI-gate outcome (green flag, outcome tag, reason).
        facts: The merge facts re-verified at ``head_sha``.
        decision: The pure-gate decision over those facts.
        pull_request: The PR / MR as read for this evaluation, when the
            forge answered (its description and branch declare the spec).
        tree: ``worktree`` / ``checkout`` when the ledger was re-verified
            on a pinned head tree (SP-REVIEW-PINS-HEAD), else None.
        changed_files: The paths the PR diff touches, when already known.
        read_changed_files: Reads them from the forge on demand; the gate
            CLI calls it only for a PR declaring no spec, whose specs it
            resolves by ownership (SP-APPROVED-SPEC-WITHOUT-PLAN-GRADES-ITS-ACS G7).
        open_threads: The open review threads the decision counted
            (SP-OPEN-THREADS-BLOCK-THE-MERGE); ``None`` when the gate
            stopped before deciding.
        ledger: The ledger's stamp as :func:`~repoach.review.ledger_format.check`
            read it (SP-LEDGER-FORMAT-IS-VERSIONED); ``None`` when the gate
            stopped before the check or the check refused.
    """

    head_sha: str
    ci_gate: CIGateOutcome
    facts: MergeFacts
    decision: MergeDecision
    pull_request: PullRequest | None = None
    tree: str | None = None
    changed_files: list[str] | None = None
    read_changed_files: Callable[[], list[str]] | None = None
    open_threads: OpenThreads | None = None
    ledger: LedgerCheck | None = None


def _unknown_facts() -> MergeFacts:
    """Return merge facts for a gate that stopped before reading the ledger."""
    return MergeFacts(
        head_sha="",
        ci_green=False,
        open_blocking_findings=0,
        spec_covered=False,
        spec_coverage_known=False,
        review_complete=False,
        review_integrity_known=False,
    )


_FORK_MISSING_REPO_ROOT_REASON: str = (
    f"fork freeze evidence unavailable: {ForkFreezeError.HEAD_UNAVAILABLE.value}"
)
"""Fixed refusal reason when a known fork PR has no explicit ``repo_root``."""

_UNKNOWN_REPO_CONTEXT_REASON: str = "fork context unknown"
"""Fixed refusal reason when repository or fork context cannot be established."""


def _unknown_repo_context_facts() -> MergeFacts:
    """Return fail-closed facts when repository or fork context is unknown."""
    return MergeFacts(
        head_sha="",
        ci_green=False,
        open_blocking_findings=0,
        spec_covered=False,
        spec_coverage_known=False,
        review_complete=False,
        review_integrity_known=False,
        fork_context=ForkContext.UNKNOWN,
        fork_protected_paths_checked=False,
        fork_diff_error=ForkFreezeError.CONTEXT_UNKNOWN,
    )


def _fork_missing_repo_root_facts(*, head_sha: str = "", ci_green: bool = False) -> MergeFacts:
    """Return fail-closed facts for a known fork without an explicit ``repo_root``."""
    return MergeFacts(
        head_sha=head_sha,
        ci_green=ci_green,
        open_blocking_findings=0,
        spec_covered=False,
        spec_coverage_known=False,
        review_complete=False,
        review_integrity_known=False,
        fork_context=ForkContext.FORK,
        fork_protected_paths_checked=False,
        fork_diff_error=ForkFreezeError.HEAD_UNAVAILABLE,
    )


UNEVALUATED_OUTCOMES: frozenset[str] = frozenset(
    {OUTCOME_ALREADY_MERGED, OUTCOME_SKIP_STALE_HEAD, OUTCOME_SKIP_LEDGER_SKEW}
)
"""Gate outcomes :func:`evaluate_merge_gate` returns with :func:`_unknown_facts`.

The facts of these outcomes were never read, so a reader prints them as
unknown, not false (``safe_merge_verdict``,
SP-SAFE-MERGE-NAMES-AN-ALREADY-MERGED-PR). A new short-circuit that
returns ``_unknown_facts()`` adds its outcome here. The CI outcomes
(``SKIP_CI_RED`` and the like) are not in this set: they come from an
evaluated gate whose facts are real.
"""


def _ls_remote_tip(
    forge: Forge, head_ref: str, *, pr_number: int, fork_context: ForkContext = ForkContext.UNKNOWN
) -> tuple[str | None, str]:
    """Resolve the PR's head tip via ``git ls-remote origin <ref>``.

    Shared by :func:`resolve_verified_head` and the pre-squash re-read in
    :func:`run_auto_merge` — both need the exact same ``ls-remote`` parsing
    and the exact same fail-closed contract (``None`` plus a reason string
    on any transport or parse failure).

    The ref is ``refs/heads/<head_ref>`` for a same-repository PR. A fork
    (``ForkContext.FORK``) has no branch on ``origin``: its tip is read
    from :meth:`~Forge.head_ref_spec` (``refs/pull/<N>/head`` on GitHub,
    ``refs/merge-requests/<N>/head`` on GitLab), SP-FORK-GATE-HEAD-REF.

    Args:
        forge: The forge; its local :meth:`~Forge.git` and, for a fork,
            :meth:`~Forge.head_ref_spec` are used.
        head_ref: The branch name to resolve (``headRefName``).
        pr_number: The PR whose pull head ref a fork is read from.
            Required, so a fork can never be read at ``refs/pull/0/head``.
        fork_context: The explicit PR fork classification. Unknown is read
            conservatively through the fork head ref and never authorizes a
            merge gate.

    Returns:
        ``(sha, "")`` on success, ``(None, reason)`` on failure.  The
        reason always names its cause (SP-GATE-MERGED-MR-NAMED-REASON):
        no head branch read, the branch or pull head ref absent from
        origin (deleted after merge, or never pushed), or the
        ``ls-remote`` exit code when git printed nothing — never an
        empty string after a colon.
    """
    if fork_context is not ForkContext.SAME_REPO:
        ref = forge.head_ref_spec(pr_number)
        absent = f"pull head {ref!r} not found on origin"
    elif not head_ref:
        return None, "no head branch: the pull request's source branch could not be read"
    else:
        ref = f"refs/heads/{head_ref}"
        absent = f"branch {head_ref!r} not found on origin (deleted, or never pushed)"
    ls_remote = forge.git(["ls-remote", "origin", ref])
    if ls_remote.ok and not ls_remote.stdout.strip():
        return None, absent
    if not ls_remote.ok:
        error = (ls_remote.stderr or ls_remote.stdout).strip()
        detail = error[:200] if error else f"exit {ls_remote.returncode}, no output"
        return None, f"ls-remote failed: {detail}"
    first_line = ls_remote.stdout.strip().splitlines()[0]
    tokens = first_line.split()
    remote_sha = tokens[0] if tokens else ""
    if not remote_sha:
        return None, f"ls-remote returned no SHA: {first_line[:200]}"
    return remote_sha, ""


def resolve_verified_head(
    forge: Forge,
    pr_number: int,
    head_ref: str,
    *,
    fork_context: ForkContext = ForkContext.UNKNOWN,
    repo_root: Path,
    attempts: int = 4,
    delay_s: float = 30.0,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[str | None, str]:
    """Cross-check the PR API head against ``git ls-remote`` ground truth.

    SP-AUTOMERGE-FRESH-HEAD (PR #50 orphaned-commit incident,
    2026-07-06): ``gh pr view --json headRefOid`` was observed 40+
    minutes stale, so a merge computed at that head silently orphaned
    a newer commit already sitting on the real branch tip.  This
    helper resolves the branch tip with
    ``git ls-remote origin refs/heads/<head_ref>`` — the git backend's
    own ground truth — and compares it against
    :meth:`Forge.head_sha`, re-polling up to ``attempts`` times with
    ``sleep(delay_s)`` between polls until the two agree.

    The contract is fail-closed: a persistent mismatch, or an
    ``ls-remote`` transport failure, returns ``None`` rather than a
    best-guess SHA — callers must refuse to merge, not merge at a
    head that cannot be verified.

    Args:
        forge: The forge; both :meth:`~Forge.head_sha` and the local
            :meth:`~Forge.git` are used.
        pr_number: PR whose head is under verification.
        head_ref: The PR's head branch name (``headRefName``).
        fork_context: The PR fork classification; a fork or unknown context
            reads from
            :meth:`~Forge.head_ref_spec` instead of
            ``refs/heads/<head_ref>`` (SP-FORK-GATE-HEAD-REF).
        repo_root: The checkout the caller is verifying against; kept
            explicit in the signature even though ``gh``'s own working
            directory drives the actual ``git`` invocation, so callers
            state unambiguously which clone they mean.
        attempts: Maximum number of API-vs-``ls-remote`` comparisons
            before failing closed.
        delay_s: Seconds passed to ``sleep`` between re-polls.
        sleep: Injectable sleep so tests run instantly.

    Returns:
        ``(converged_sha, "")`` once the API head and the ``ls-remote``
        tip agree.  ``(None, reason)`` fail-closed otherwise: ``reason``
        carries the ``ls-remote`` error text on a transport failure, or
        both 12-char SHA prefixes (``api=...``, ``ls_remote=...``) on a
        persistent mismatch.
    """
    _ = repo_root
    api_sha = ""
    remote_sha = ""
    for attempt in range(attempts):
        tip, reason = _ls_remote_tip(
            forge, head_ref, pr_number=pr_number, fork_context=fork_context
        )
        if tip is None:
            return None, reason
        remote_sha = tip
        api_sha = _head_sha_or_empty(forge, pr_number)
        if api_sha == remote_sha:
            return remote_sha, ""
        if attempt < attempts - 1:
            sleep(delay_s)
    return (
        None,
        "head verification failed after "
        f"{attempts} attempts: api={api_sha[:12]}, ls_remote={remote_sha[:12]}",
    )


def decide_at_head(
    pr_number: int,
    *,
    forge: Forge,
    db: Path,
    ci_green: bool,
    repo_root: Path | None = None,
    head_sha: str | None = None,
    gates_config: GatesConfig | None = None,
    max_judged: int | None = None,
    judge_factory: Callable[[], Judge] | None = None,
    head_tree: bool = False,
    base_ref: str | None = None,
    trusted_base: str | None = None,
    budget: RefuterBudget | None = None,
    fork_context: ForkContext = ForkContext.UNKNOWN,
) -> tuple[str, MergeFacts, MergeDecision]:
    """Resolve the head, re-verify the ledger there, and decide.

    The pull request's open review threads are read from the forge last,
    after the re-check and the ledger read and right before the decision
    (:func:`~repoach.review.open_threads.read_open_threads`,
    SP-OPEN-THREADS-BLOCK-THE-MERGE), so a thread opened while the
    refuter ran is still counted: one open thread refuses with
    ``<n> unresolved review thread(s)``, a failed read with
    ``review threads unreadable: <why>``. Every merge path reaches this
    function, so none merges with an open thread.

    Before the facts are gathered, every unsettled blocking finding
    raised at an older head is re-checked at this head
    (:func:`~repoach.review.head_reverify.reverify_older_findings`,
    SP-GATE-REVERIFIES-AT-HEAD): the ones the head no longer supports
    become ``resolved_at_head``, the others are named in the reasons. A
    judged finding is re-judged by the refuter, so the gate can make up
    to ``max_judged`` model calls. The re-check runs only when
    ``head_tree`` says ``repo_root`` is the materialised head tree;
    otherwise it is skipped with a named reason and the findings of
    older heads keep blocking — a checkout on another branch must never
    settle one.

    On the head tree too, a spec-coverage row at head graded by a retired
    rule is recomputed and rewritten first
    (:func:`~repoach.review.spec_gate.refresh_stale_coverage`, no model
    call), so the decision reads what the current rule says. A failed
    recomputation records nothing and refuses whatever the stored verdict
    (``spec coverage recompute failed at <sha7>: <error>; stored verdict
    from rule <v> not trusted``) until a recompute succeeds; a row at the
    current rule is unaffected.

    The single source of the pure merge decision. Both
    :func:`run_auto_merge` (after its CI short-circuit) and
    :func:`evaluate_merge_gate` (for the read-only CLI) call this and
    nothing else to obtain ``(head_sha, facts, decision)`` — extracting
    it is what keeps the CI auto-merge and the local gate from drifting.

    Args:
        pr_number: The PR under decision.
        forge: The forge used to resolve the head SHA when
            ``head_sha`` is not supplied.
        db: The findings + coverage ledger.
        ci_green: Whether required checks are green at head (folded into
            the facts so the decision reasons include CI state).
        trusted_base: The full merge-base SHA resolved from the trusted base
            branch. Required for fork-freeze authorization.
        fork_context: The explicit fork classification. ``UNKNOWN`` is the
            secure default and refuses without reading a mutable diff.
        repo_root: The head checkout the mechanical verifiers resolve
            against; defaults to the current working directory for
            same-repository pull requests. A known fork
            (``ForkContext.FORK``) with ``repo_root=None`` fails closed
            immediately (``ForkFreezeError.HEAD_UNAVAILABLE``) before head
            resolution, ambient CWD use, or any git action.
        head_sha: An explicit head to decide at, overriding
            :meth:`Forge.head_sha`.  SP-AUTOMERGE-FRESH-HEAD:
            :func:`run_auto_merge` passes the ``resolve_verified_head``
            SHA here so gate facts are computed at the exact commit
            about to be merged, not whatever the API happens to be
            serving.  ``None`` (the default) keeps today's behaviour for
            other callers such as :func:`evaluate_merge_gate`.
        gates_config: The trusted gate configuration (the checkout's,
            never the PR head tree's); read from ``repo_root`` when omitted.
        max_judged: Refuter calls the re-check may make; ``None`` reads
            :func:`~repoach.gates.config.resolve_refuter_max_judged` at
            ``repo_root``.
        judge_factory: Builds the refuter judge on its first call;
            ``None`` means :func:`~repoach.review.refuter.make_refuter_judge`.
        head_tree: Whether ``repo_root`` is the tree of ``head_sha``
            (:func:`~repoach.review.review_head.materialise_head`).
        base_ref: The PR's base branch, read by the recomputation of a
            stale coverage row (SP-PLAN-SELECTOR-AUDIT-WIRE 0.3).
        budget: The refuter's floor and ceiling for the re-check of
            older findings, read from the checkout
            (:func:`~repoach.gates.config.resolve_refuter_budget`).
            Required when ``head_tree`` is True: ``repo_root`` is then the
            PR's head tree, and a pull request never sizes its own
            refuter. Unused otherwise.

    Returns:
        ``(head_sha, facts, decision)``.

    Raises:
        ValueError: ``head_tree`` is True and ``budget`` is None.
    """
    if fork_context is ForkContext.FORK and repo_root is None:
        resolved_head = head_sha or ""
        return (
            resolved_head,
            _fork_missing_repo_root_facts(head_sha=resolved_head, ci_green=ci_green),
            MergeDecision(merge=False, reasons=[_FORK_MISSING_REPO_ROOT_REASON]),
        )
    resolved_head = head_sha if head_sha is not None else _head_sha_or_empty(forge, pr_number)
    root = repo_root or Path.cwd()
    config = gates_config if gates_config is not None else load_gates_config(root)
    cap = max_judged if max_judged is not None else resolve_refuter_max_judged(root)[0]
    if head_tree:
        if budget is None:
            raise ValueError(
                "decide_at_head: head_tree=True needs an explicit refuter budget "
                "(the checkout's resolve_refuter_budget); the PR head tree never sizes it"
            )
        reverified = reverify_older_findings(
            db,
            pr_number=pr_number,
            repo_root=root,
            head_sha=resolved_head,
            ci_green=ci_green,
            config=config,
            max_judged=cap,
            judge_factory=judge_factory or make_refuter_judge,
            budget=budget,
        )
    else:
        reverified = skipped_reverification(
            db, pr_number=pr_number, head_sha=resolved_head, reason=NO_HEAD_TREE
        )
    recompute_failure = ""
    if head_tree and resolved_head:
        recompute_failure = _refresh_coverage(
            db,
            forge=forge,
            pr_number=pr_number,
            head_sha=resolved_head,
            root=root,
            base_ref=base_ref,
        )
    facts = gather_merge_facts(
        db,
        pr_number=pr_number,
        repo_root=root,
        head_sha=resolved_head,
        ci_green=ci_green,
        gates_config=config,
        fork_context=fork_context,
    ).model_copy(
        update={
            "reverified": reverified.counts(),
            "reverify_reasons": reverified.reasons(),
            "reverify_line": reverified.summary_line(),
            "spec_recompute_failure": recompute_failure,
        }
    )
    if fork_context is ForkContext.FORK:
        checked, touched, diff_error = _read_fork_protected_paths(
            repo_root, resolved_head, trusted_base
        )
        facts = facts.model_copy(
            update={
                "fork_protected_paths_checked": checked,
                "fork_protected_paths_touched": touched,
                "fork_diff_error": diff_error,
            }
        )
    facts = facts.with_threads(read_open_threads(forge, pr_number))
    return resolved_head, facts, compute_merge_decision(facts)


def _refresh_coverage(
    db: Path, *, forge: Forge, pr_number: int, head_sha: str, root: Path, base_ref: str | None
) -> str:
    """Recompute a stale coverage row at *head_sha* on the head tree *root*.

    Returns:
        ``""`` when nothing was stale or the row was recomputed; else the
        refusal reason naming the failure and the untrusted stored rule.
    """

    def fetch_base(ref: str) -> None:
        forge.git(["fetch", "--quiet", "origin", f"+refs/heads/{ref}:refs/remotes/origin/{ref}"])

    try:
        refresh_stale_coverage(
            db,
            pr_number=pr_number,
            head_sha=head_sha,
            repo_root=root,
            base_ref=base_ref,
            changed_files=lambda: diff_files(forge.diff(pr_number).text),
            fetch_base=fetch_base,
        )
    except StaleCoverageRecomputeError as exc:
        _log.warning(
            "auto_merge.stale_coverage_refresh_failed",
            pr_number=pr_number,
            reason=exc.reason,
            consequence="the gate refuses until a recompute succeeds",
        )
        return exc.reason
    return ""


def evaluate_merge_gate(
    pr_number: int,
    *,
    forge: Forge | None = None,
    db_path: Path | None = None,
    required_names: Sequence[str] | None = None,
    wait_seconds: int | None = None,
    poll_interval: int | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    repo_root: Path | None = None,
    pin_tree: bool = False,
    keep_tree: bool = False,
    announce: Callable[[str], None] | None = None,
    judge_factory: Callable[[], Judge] | None = None,
) -> GateEvaluation:
    """Run the CI gate and the pure merge decision, without merging.

    The read-only evaluation behind ``repoach review gate <N>``: it
    waits on required CI the same way the auto-merge does, then reaches
    :func:`decide_at_head`. It performs no base/state check and never
    merges or posts — ``safe_merge.sh`` keeps ownership of the actual
    merge.

    SP-AUTOMERGE-FRESH-HEAD: before any of that, the PR API head is
    cross-checked against ``git ls-remote`` ground truth through
    :func:`resolve_verified_head` — the exact same bounded, fail-closed
    convergence check :func:`run_auto_merge` performs before squashing.
    A stale or unverifiable head short-circuits with a refused
    decision (``merge`` False, a reason containing "stale head" and
    both 12-char SHA prefixes) instead of reaching
    :func:`decide_at_head` at all, so ``repoach review gate`` exits 5
    through the existing exit-code mapping and ``safe_merge.sh``
    aborts on the same signal the CI auto-merge would refuse on.

    A pull request the forge reports ``merged`` short-circuits before
    any of that with ``outcome_tag = ALREADY_MERGED``, ``merge`` False
    and that reason (SP-GATE-MERGED-MR-NAMED-REASON): its source branch
    may be gone, and there is nothing left to gate.

    Next, before any ledger row is read, the ledger's format is checked
    (:func:`~repoach.review.ledger_format.check`,
    SP-LEDGER-FORMAT-IS-VERSIONED): a skew short-circuits with
    ``outcome_tag = SKIP_LEDGER_SKEW``, ``merge`` False and its reason;
    otherwise ``ledger`` carries the stamp read.

    With ``pin_tree`` (``repoach review gate``), the verifiers re-check
    the ledger on the tree of the verified head
    (:func:`~repoach.review.review_head.materialise_head`), not on the
    checkout's branch; ``keep_tree`` keeps that worktree and ``announce``
    receives the ``reviewing <N> at <sha7> (<tree> <path>)`` line.

    The refuter cap of the re-check of older findings
    (SP-GATE-REVERIFIES-AT-HEAD) is read from the checkout, never from
    the head tree; ``judge_factory`` replaces the refuter judge (tests).

    With ``pin_tree``, the PR's base must have a merge base with the head
    tree before any finding is re-verified
    (:func:`~repoach.review.base_ref.require_forge_pr_base`, Yoob B-221).

    When neither ``forge`` nor ``repo_root`` is supplied, the gate refuses
    fail-closed (``OUTCOME_SKIP_GATE``, ``ForkContext.UNKNOWN``,
    ``ForkFreezeError.CONTEXT_UNKNOWN``) before forge discovery or ambient
    working-directory use. With an explicit ``forge`` and ``repo_root=None``,
    a known fork (``ForkContext.FORK``) refuses fail-closed
    (``ForkFreezeError.HEAD_UNAVAILABLE``) and an unknown context
    (``ForkContext.UNKNOWN``) refuses fail-closed
    (``ForkFreezeError.CONTEXT_UNKNOWN``) before head resolution, ambient CWD
    use, or any git action; only a supplied forge with explicit
    same-repository metadata keeps the existing CWD fallback.

    Raises:
        BaseRefUnresolvableError: With ``pin_tree``, the base is absent,
            ambiguous, or beyond the depth of a shallow clone.
    """
    if forge is None and repo_root is None:
        _log.warning("auto_merge.gate_missing_forge_and_repo_root", pr_number=pr_number)
        return GateEvaluation(
            head_sha="",
            ci_gate=CIGateOutcome(
                green=False,
                outcome_tag=OUTCOME_SKIP_GATE,
                reason=_UNKNOWN_REPO_CONTEXT_REASON,
            ),
            facts=_unknown_repo_context_facts(),
            decision=MergeDecision(merge=False, reasons=[_UNKNOWN_REPO_CONTEXT_REASON]),
            pull_request=None,
        )
    forge = forge or select_forge(cwd=repo_root)
    pr = _pull_request_or_none(forge, pr_number)
    head_ref = pr.head_ref if pr is not None else ""
    fork_context = _fork_context_of(pr)

    if fork_context is ForkContext.FORK and repo_root is None:
        _log.warning("auto_merge.gate_fork_missing_repo_root", pr_number=pr_number)
        return GateEvaluation(
            head_sha="",
            ci_gate=CIGateOutcome(
                green=False,
                outcome_tag=OUTCOME_SKIP_GATE,
                reason=_FORK_MISSING_REPO_ROOT_REASON,
            ),
            facts=_fork_missing_repo_root_facts(),
            decision=MergeDecision(merge=False, reasons=[_FORK_MISSING_REPO_ROOT_REASON]),
            pull_request=pr,
        )
    if fork_context is ForkContext.UNKNOWN and repo_root is None:
        _log.warning("auto_merge.gate_unknown_fork_missing_repo_root", pr_number=pr_number)
        return GateEvaluation(
            head_sha="",
            ci_gate=CIGateOutcome(
                green=False,
                outcome_tag=OUTCOME_SKIP_GATE,
                reason=_UNKNOWN_REPO_CONTEXT_REASON,
            ),
            facts=_unknown_repo_context_facts(),
            decision=MergeDecision(merge=False, reasons=[_UNKNOWN_REPO_CONTEXT_REASON]),
            pull_request=pr,
        )

    wait_seconds, poll_interval = _resolve_wait_poll(wait_seconds, poll_interval)
    settings = get_settings()
    db = db_path or Path(settings.db_path)
    init_schema(db)

    if pr is not None and pr.state == "merged":
        reason = f"{OUTCOME_ALREADY_MERGED}: #{pr_number} is already merged into {pr.base_ref!r}"
        _log.info("auto_merge.gate_already_merged", pr_number=pr_number, base=pr.base_ref)
        return GateEvaluation(
            head_sha=pr.head_sha,
            ci_gate=CIGateOutcome(green=False, outcome_tag=OUTCOME_ALREADY_MERGED, reason=reason),
            facts=_unknown_facts(),
            decision=MergeDecision(merge=False, reasons=[reason]),
            pull_request=pr,
        )

    try:
        ledger = check_ledger(db, pr_number)
    except LedgerSkewError as exc:
        _log.warning("auto_merge.gate_ledger_skew", pr_number=pr_number, reason=exc.reason)
        return GateEvaluation(
            head_sha=pr.head_sha if pr is not None else "",
            ci_gate=CIGateOutcome(
                green=False, outcome_tag=OUTCOME_SKIP_LEDGER_SKEW, reason=exc.reason
            ),
            facts=_unknown_facts(),
            decision=MergeDecision(merge=False, reasons=[exc.reason]),
            pull_request=pr,
        )

    verified_head, stale_reason = resolve_verified_head(
        forge,
        pr_number,
        head_ref,
        fork_context=fork_context,
        repo_root=repo_root or Path.cwd(),
        sleep=sleep,
    )
    if verified_head is None:
        reason = f"stale head: {stale_reason}"
        _log.warning(
            "auto_merge.gate_stale_head",
            pr_number=pr_number,
            head_ref=head_ref,
            reason=stale_reason,
        )
        return GateEvaluation(
            head_sha="",
            ci_gate=CIGateOutcome(
                green=False,
                outcome_tag=OUTCOME_SKIP_STALE_HEAD,
                reason=reason,
            ),
            facts=_unknown_facts(),
            decision=MergeDecision(merge=False, reasons=[reason]),
            pull_request=pr,
        )

    names, producers = resolve_required_checks(
        forge, required_names, repo_root or Path.cwd(), read_forge=False
    )
    ci_gate = evaluate_ci_gate(
        forge,
        pr_number,
        required_names=names,
        wait_seconds=wait_seconds,
        poll_interval=poll_interval,
        monotonic=monotonic,
        sleep=sleep,
        head_sha=verified_head,
        producers=producers,
    )
    tree_kind: str | None = None
    if pin_tree:
        checkout = repo_root or Path.cwd()
        with materialise_head(
            forge,
            pr_number,
            require_head_sha(verified_head, pr_number),
            repo_root=checkout,
            state_dir=db.parent,
            keep=keep_tree,
        ) as tree:
            if announce is not None:
                announce(tree.announcement(pr_number))
            trusted_base = None
            if fork_context is ForkContext.FORK:
                trusted_base = _resolve_trusted_fork_base(
                    tree.root,
                    pr.base_ref if pr is not None else None,
                    verified_head,
                    forge=forge,
                )
            elif pr is not None and pr.base_ref:
                require_forge_pr_base(tree.root, pr.base_ref, verified_head, forge=forge)
            budget = resolve_refuter_budget(checkout)
            head_sha, facts, decision = decide_at_head(
                pr_number,
                forge=forge,
                db=db,
                ci_green=ci_gate.green,
                fork_context=fork_context,
                repo_root=tree.root,
                head_sha=verified_head,
                gates_config=load_gates_config(checkout),
                max_judged=resolve_refuter_max_judged(checkout)[0],
                judge_factory=judge_factory,
                head_tree=True,
                base_ref=pr.base_ref if pr is not None else None,
                trusted_base=trusted_base,
                budget=budget,
            )
        tree_kind = tree.tree
    else:
        trusted_base = (
            _resolve_trusted_fork_base(
                repo_root,
                pr.base_ref if pr is not None else None,
                verified_head,
                forge=forge,
            )
            if fork_context is ForkContext.FORK
            else None
        )
        head_sha, facts, decision = decide_at_head(
            pr_number,
            forge=forge,
            db=db,
            ci_green=ci_gate.green,
            fork_context=fork_context,
            repo_root=repo_root,
            head_sha=verified_head,
            trusted_base=trusted_base,
            judge_factory=judge_factory,
        )
    _log.info(
        "auto_merge.gate_evaluated",
        pr_number=pr_number,
        merge=decision.merge,
        ci_green=ci_gate.green,
        open_blocking=facts.open_blocking_findings,
        unresolved_threads=facts.unresolved_threads,
        reasons=decision.reasons[:5],
    )
    return GateEvaluation(
        head_sha=head_sha,
        ci_gate=ci_gate,
        facts=facts,
        decision=decision,
        pull_request=pr,
        tree=tree_kind,
        read_changed_files=(
            (lambda: diff_files(forge.diff(pr_number).text)) if pr is not None else None
        ),
        open_threads=facts.open_threads,
        ledger=ledger,
    )


def run_auto_merge(
    pr_number: int,
    *,
    forge: Forge | None = None,
    db_path: Path | None = None,
    required_names: Sequence[str] | None = None,
    wait_seconds: int | None = None,
    poll_interval: int | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    repo_root: Path | None = None,
    merge_method: MergeMethod | None = None,
    delete_branch: bool | None = None,
    pin_tree: bool = False,
    judge_factory: Callable[[], Judge] | None = None,
    trigger: str | None = None,
    clock: Callable[[], datetime] | None = None,
) -> AutoMergeResult:
    """Evaluate the merge gates and (if all green) merge with the configured method.

    Every outcome is an attempt (SP-AUTO-MERGE-WAITS-FOR-CHECKS-NOT-ITSELF
    G5): one ``pr_merges`` row with the head, the pending required checks,
    ``trigger`` (default: read from the GitHub Actions environment, else
    ``cli``) and the rule version, stamped by ``clock``; and one upsert of
    the PR's attempts comment through the write barrier. A green attempt
    is written to the comment just before the merge, since a merged PR
    refuses writes, and replaced if the forge then refuses.

    With ``pin_tree`` (``repoach review merge``), the ledger is
    re-verified on the tree of the verified head exactly as
    ``review gate`` does (:func:`evaluate_merge_gate`), so the findings
    of older heads are re-checked there (SP-GATE-REVERIFIES-AT-HEAD);
    without it the re-check is skipped and they keep blocking.

    The function is the unit invoked by ``repoach review merge
    <N>`` and the ``auto_merge`` job in the GitHub Actions workflow.

    SP-PURE-MERGE-GATE (redesign slice 7b, the flip): the archive's
    self-reported 4/4 verdict is no longer a merge gate — it is read
    for report context only. After the base-branch and idempotency
    checks, the decision is the pure function
    :func:`compute_merge_decision` of facts re-verified at the exact
    head: CI green, a fresh complete review (every reviewer parsed,
    zero unparsed), zero blocking findings surviving re-verification,
    and (when recorded) spec coverage present. This closes the
    forgeable-archive hole (audit CRITICAL #1, the verdict no longer
    gates) and the parse_failed-promote hole (audit CRITICAL #2, an
    unparsed reviewer fails the review-integrity fact). A refused pure
    gate persists ``OUTCOME_SKIP_GATE`` with the failing reasons, so a
    green PR with an open review thread is not merged and its attempts
    comment says ``<n> unresolved review thread(s)``
    (SP-OPEN-THREADS-BLOCK-THE-MERGE).

    After the base and state checks and before any ledger row is read,
    the ledger's format is checked (:func:`~repoach.review.ledger_format.check`,
    SP-LEDGER-FORMAT-IS-VERSIONED): a format, column or enum value this
    release does not define is ``OUTCOME_SKIP_LEDGER_SKEW`` (exit 5),
    recorded with a reason naming the value, the writer version and this
    reader's version, never a traceback.

    A pull request from a fork (``PullRequest.is_cross_repository``) is
    verified at :meth:`~repoach.forge.Forge.head_ref_spec` and judged by
    the same gates, but never merged here: a refused gate keeps its own
    outcome, and a green one is ``OUTCOME_SKIP_FORK_MANUAL_MERGE`` (exit
    5) before the pre-squash re-read, so neither the merge nor a branch
    deletion is ever asked of the forge for a fork. Merging outside code
    is a maintainer's decision, taken by hand once ``review gate`` is
    green at the pull head (SP-FORK-GATE-HEAD-REF G4). When neither
    ``forge`` nor ``repo_root`` is supplied, ``run_auto_merge`` fails closed
    immediately with ``OUTCOME_SKIP_GATE`` (``fork context unknown``) before
    forge discovery, merge-preference lookup, ambient CWD use, or any git
    action. With an explicit ``forge`` and ``repo_root=None``, a known fork
    fails closed immediately with ``OUTCOME_SKIP_GATE``
    (``ForkFreezeError.HEAD_UNAVAILABLE``) and an unknown context fails closed
    with ``OUTCOME_SKIP_GATE`` (``fork context unknown``) before
    merge-preference lookup, head resolution, ambient CWD use, or any git
    action; only a supplied forge with explicit same-repository metadata keeps
    the existing CWD fallback.

    The function never raises on a "we should not merge" outcome —
    the caller (CLI) maps the outcome to an exit code.  An
    already-merged or closed PR is treated as idempotent success
    (``OUTCOME_ALREADY_MERGED``).
    """
    if forge is None and repo_root is None:
        _log.warning("auto_merge.missing_forge_and_repo_root", pr_number=pr_number)
        return AutoMergeResult(
            pr_number=pr_number,
            outcome=OUTCOME_SKIP_GATE,
            notes=f"pure gate refused: {_UNKNOWN_REPO_CONTEXT_REASON}",
        )
    forge = forge or select_forge(cwd=repo_root)
    now = clock or (lambda: datetime.now(UTC))
    attempt_trigger = trigger if trigger is not None else trigger_from_env(os.environ)

    pr = _pull_request_or_none(forge, pr_number)
    base = pr.base_ref if pr is not None else ""
    head = pr.head_ref if pr is not None else ""
    state = pr.state.upper() if pr is not None else ""
    decided_head = pr.head_sha if pr is not None else ""
    fork_context = _fork_context_of(pr)
    pending_checks: list[str] = []
    persist_db: Path | None = db_path

    def _attempt(outcome: str, notes: str, recorded_at: datetime) -> MergeAttempt:
        """The attempt record of one outcome at the decided head."""
        return MergeAttempt(
            pr_number=pr_number,
            head_sha=decided_head,
            outcome=outcome,
            reason=notes[:1000],
            pending_checks=list(pending_checks),
            trigger=attempt_trigger,
            rule_version=MERGE_RULE_VERSION,
            recorded_at=recorded_at,
        )

    def _persist(
        result: AutoMergeResult, *, recorded_at: datetime | None = None, comment: bool = True
    ) -> AutoMergeResult:
        """Record the attempt in ``pr_merges`` and the PR comment, then return it."""
        attempt = _attempt(result.outcome, result.notes, recorded_at or now())
        if persist_db is not None:
            try:
                record_merge(
                    persist_db,
                    pr_number=pr_number,
                    outcome=result.outcome,
                    base_ref=base,
                    head_ref=head,
                    merged_sha=result.merged_sha,
                    notes=result.notes,
                    recorded_at=attempt.recorded_at,
                    head_sha=attempt.head_sha,
                    pending_checks=attempt.pending_checks,
                    trigger=attempt.trigger,
                    rule_version=attempt.rule_version,
                )
            except Exception as exc:
                _log.warning("auto_merge.persist_failed", pr_number=pr_number, exc=str(exc))
        if comment and state == "OPEN":
            upsert_attempt(forge, attempt, replace_last=recorded_at is not None)
        log_method = _log.info if result.outcome in SUCCESS_OUTCOMES else _log.warning
        log_method(
            "auto_merge.gate_decision",
            pr_number=pr_number,
            outcome=result.outcome,
            merged_sha=result.merged_sha,
            base=base,
            head=head,
            notes_preview=result.notes[:200],
        )
        return result

    if fork_context is ForkContext.FORK and repo_root is None:
        if persist_db is not None:
            init_schema(persist_db)
        _log.warning("auto_merge.fork_missing_repo_root", pr_number=pr_number)
        return _persist(
            AutoMergeResult(
                pr_number=pr_number,
                outcome=OUTCOME_SKIP_GATE,
                notes=f"pure gate refused: {_FORK_MISSING_REPO_ROOT_REASON}",
            )
        )
    if fork_context is ForkContext.UNKNOWN and repo_root is None:
        if persist_db is not None:
            init_schema(persist_db)
        _log.warning("auto_merge.unknown_fork_missing_repo_root", pr_number=pr_number)
        return _persist(
            AutoMergeResult(
                pr_number=pr_number,
                outcome=OUTCOME_SKIP_GATE,
                notes=f"pure gate refused: {_UNKNOWN_REPO_CONTEXT_REASON}",
            )
        )

    if merge_method is None or delete_branch is None:
        configured_method, configured_delete = merge_preferences(repo_root)
        merge_method = merge_method if merge_method is not None else configured_method
        delete_branch = delete_branch if delete_branch is not None else configured_delete
    wait_seconds, poll_interval = _resolve_wait_poll(wait_seconds, poll_interval)
    settings = get_settings()
    db = db_path or Path(settings.db_path)
    persist_db = db
    init_schema(db)

    _log.info(
        "auto_merge.run_started",
        pr_number=pr_number,
        base=base,
        head=head,
        state=state,
        wait_seconds=wait_seconds,
        poll_interval=poll_interval,
    )

    integration_branch = settings.integration_branch
    if base != integration_branch:
        return _persist(
            AutoMergeResult(
                pr_number=pr_number,
                outcome=OUTCOME_SKIP_BASE,
                notes=f"base={base!r}, refusing (only {integration_branch} is allowed)",
            )
        )

    if state in {"MERGED", "CLOSED"}:
        return _persist(
            AutoMergeResult(
                pr_number=pr_number,
                outcome=OUTCOME_ALREADY_MERGED,
                notes=f"state={state}",
            )
        )
    if pr is not None and pr.state not in WRITABLE_STATES:
        return _persist(
            AutoMergeResult(
                pr_number=pr_number,
                outcome=OUTCOME_SKIP_STATE,
                notes=f"state={state}, refusing to write",
            )
        )

    try:
        check_ledger(db, pr_number)
    except LedgerSkewError as exc:
        return _persist(
            AutoMergeResult(pr_number=pr_number, outcome=OUTCOME_SKIP_LEDGER_SKEW, notes=exc.reason)
        )

    verified_head, stale_reason = resolve_verified_head(
        forge,
        pr_number,
        head,
        fork_context=fork_context,
        repo_root=repo_root or Path.cwd(),
        sleep=sleep,
    )
    if verified_head is None:
        _log.warning(
            "auto_merge.stale_head",
            pr_number=pr_number,
            base=base,
            head=head,
            reason=stale_reason,
        )
        return _persist(
            AutoMergeResult(
                pr_number=pr_number,
                outcome=OUTCOME_SKIP_STALE_HEAD,
                notes=f"stale head: {stale_reason}",
            )
        )
    decided_head = verified_head

    names, producers = resolve_required_checks(forge, required_names, repo_root or Path.cwd())
    ci_gate = evaluate_ci_gate(
        forge,
        pr_number,
        required_names=names,
        wait_seconds=wait_seconds,
        poll_interval=poll_interval,
        monotonic=monotonic,
        sleep=sleep,
        head_sha=verified_head,
        producers=producers,
    )
    pending_checks = list(ci_gate.pending)
    if not ci_gate.green and ci_gate.outcome_tag in _NAMED_CI_SKIPS:
        return _persist(
            AutoMergeResult(pr_number=pr_number, outcome=ci_gate.outcome_tag, notes=ci_gate.reason)
        )
    if not ci_gate.green:
        snapshot = _summarise_rollup(ci_gate.rollup_snapshot)
        return _persist(
            AutoMergeResult(
                pr_number=pr_number,
                outcome=ci_gate.outcome_tag,
                notes=f"{ci_gate.reason} | rollup={snapshot}",
            )
        )

    if pin_tree:
        checkout = repo_root or Path.cwd()
        try:
            with materialise_head(
                forge,
                pr_number,
                require_head_sha(verified_head, pr_number),
                repo_root=checkout,
                state_dir=db.parent,
            ) as tree:
                trusted_base = None
                if fork_context is ForkContext.FORK:
                    trusted_base = _resolve_trusted_fork_base(
                        tree.root,
                        pr.base_ref if pr is not None else None,
                        verified_head,
                        forge=forge,
                    )
                budget = resolve_refuter_budget(checkout)
                _, facts, decision = decide_at_head(
                    pr_number,
                    forge=forge,
                    db=db,
                    ci_green=ci_gate.green,
                    fork_context=fork_context,
                    repo_root=tree.root,
                    head_sha=verified_head,
                    gates_config=load_gates_config(checkout),
                    max_judged=resolve_refuter_max_judged(checkout)[0],
                    judge_factory=judge_factory,
                    head_tree=True,
                    base_ref=base or None,
                    trusted_base=trusted_base,
                    budget=budget,
                )
        except (HeadUnavailableError, HeadUnresolvedError, BaseRefUnresolvableError) as exc:
            _log.warning("auto_merge.head_tree_unavailable", pr_number=pr_number, error=str(exc))
            return _persist(
                AutoMergeResult(
                    pr_number=pr_number,
                    outcome=OUTCOME_SKIP_GATE,
                    notes=f"head tree unavailable: {exc}",
                )
            )
    else:
        trusted_base = (
            _resolve_trusted_fork_base(
                repo_root,
                pr.base_ref if pr is not None else None,
                verified_head,
                forge=forge,
            )
            if fork_context is ForkContext.FORK
            else None
        )
        _, facts, decision = decide_at_head(
            pr_number,
            forge=forge,
            db=db,
            ci_green=ci_gate.green,
            fork_context=fork_context,
            repo_root=repo_root,
            head_sha=verified_head,
            trusted_base=trusted_base,
            judge_factory=judge_factory,
        )
    _log.info(
        "auto_merge.pure_gate",
        pr_number=pr_number,
        merge=decision.merge,
        open_blocking=facts.open_blocking_findings,
        review_complete=facts.review_complete,
        spec_covered=facts.spec_covered,
        reasons=decision.reasons[:5],
    )
    if not decision.merge:
        return _persist(
            AutoMergeResult(
                pr_number=pr_number,
                outcome=OUTCOME_SKIP_GATE,
                notes="pure gate refused: " + "; ".join(decision.reasons),
            )
        )

    if fork_context is ForkContext.UNKNOWN:
        return _persist(
            AutoMergeResult(
                pr_number=pr_number,
                outcome=OUTCOME_SKIP_GATE,
                notes="pure gate refused: fork context unknown",
            )
        )

    if fork_context is ForkContext.FORK:
        _log.info(
            "auto_merge.fork_left_to_manual_merge",
            pr_number=pr_number,
            base=base,
            head=head,
            verified_head=verified_head,
        )
        return _persist(
            AutoMergeResult(
                pr_number=pr_number,
                outcome=OUTCOME_SKIP_FORK_MANUAL_MERGE,
                notes=(
                    f"fork pull request: gate green at {verified_head[:7]}, "
                    "not merged automatically; a maintainer merges it by hand"
                ),
            )
        )

    tip_sha, tip_err = _ls_remote_tip(
        forge, head, pr_number=pr_number, fork_context=ForkContext.SAME_REPO
    )
    if tip_sha is None or tip_sha != verified_head:
        reason = (
            tip_err
            if tip_sha is None
            else f"head moved after gate decision: api={verified_head[:12]}, "
            f"ls_remote={tip_sha[:12]}"
        )
        _log.warning(
            "auto_merge.stale_head",
            pr_number=pr_number,
            base=base,
            head=head,
            reason=reason,
        )
        return _persist(
            AutoMergeResult(
                pr_number=pr_number,
                outcome=OUTCOME_SKIP_STALE_HEAD,
                notes=f"stale head: {reason}",
            )
        )

    decided_at = now()
    upsert_attempt(
        forge,
        _attempt(OUTCOME_MERGED, f"gate green, merging at {verified_head[:7]}", decided_at),
    )
    ok, merge_sha, log, refusal = merge_change(
        forge,
        pr_number,
        method=merge_method,
        delete_branch=delete_branch,
        head_sha=verified_head,
    )
    if not ok and refusal in _REFUSAL_OUTCOMES:
        return _persist(
            AutoMergeResult(
                pr_number=pr_number,
                outcome=_REFUSAL_OUTCOMES[refusal],
                notes=f"merge refused ({refusal}): {log}",
            ),
            recorded_at=decided_at,
        )
    if not ok:
        return _persist(
            AutoMergeResult(
                pr_number=pr_number,
                outcome=OUTCOME_FAILED,
                notes=f"merge failed: {log}",
            ),
            recorded_at=decided_at,
        )

    return _persist(
        AutoMergeResult(
            pr_number=pr_number,
            outcome=OUTCOME_MERGED,
            merged_sha=merge_sha,
            notes=log,
        ),
        recorded_at=decided_at,
        comment=False,
    )
