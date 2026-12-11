"""The ``Forge`` protocol: every forge operation repoach performs (SP-UNIVERSAL-FORGE).

A forge is the hosting service a change request lives on — GitHub
pull requests or GitLab merge requests. Review, merge and release
callers never speak ``gh`` or ``glab`` directly: they receive a
:class:`Forge` from :func:`repoach.forge.select.select_forge` and read
and write through the normalised models declared here.

Contract shared by every implementation:

* every method returns a model or raises a :class:`ForgeError`
  subclass — there is no silent non-zero result to forget to check;
* identifiers are the forge's own integers (GitHub PR number / comment
  id, GitLab MR ``iid`` / note id);
* :meth:`Forge.diff` always carries git's ``diff --git a/… b/…``
  headers, whatever the transport, because the diff scoper and the
  findings bridge split on them;
* trust is keyed on :attr:`Forge.bot_username` and fails closed: an
  empty username never matches, a missing author never matches.

The protocol is wider than the minimal interface sketched in the spec:
the extra members (:meth:`Forge.head_sha`, :meth:`Forge.conversation_comments`,
:meth:`Forge.checks`, :meth:`Forge.check_log`, :meth:`Forge.fetch_head`,
:meth:`Forge.git`) are the calls today's callers already make, kept
cheap and explicit instead of being folded into a heavier read.
"""

from __future__ import annotations

import functools
import itertools
import re
import shlex
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Literal, Protocol, TypeVar, cast, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from ..core.logging import get_logger
from .runner import CommandResult

_log = get_logger(__name__)

ARCHIVE_MARKER = "<!-- repoach-review-archive -->"
"""HTML marker identifying the sticky review-archive comment / note."""

MERGE_ATTEMPTS_MARKER = "<!-- repoach-merge-attempts:v1 -->"
"""Marker of the one PR comment holding the recent merge attempts.

Written by the merge lanes with the merge identity's token, so a forge
also trusts that identity for this marker, and for no other
(SP-RELEASE-PR-CI-RUNS-FOR-THE-BOT-ACTOR D9).
"""

MERGE_IDENTITY_ROLE = "merge"
"""The extra trust role the merge lanes write as, beside the review bot."""

MARKER_TRUST_ROLES: Mapping[str, str] = MappingProxyType(
    {MERGE_ATTEMPTS_MARKER: MERGE_IDENTITY_ROLE}
)
"""The protocol-level mapping from marker to the extra trust role it admits.

The bot identity may carry every marker. A marker listed here also admits
the login the forge holds under that role, and no other marker admits it:
today only :data:`MERGE_ATTEMPTS_MARKER` admits the merge identity
(SP-RELEASE-PR-CI-RUNS-FOR-THE-BOT-ACTOR D9). A forge holding no login for
a role trusts nobody extra for the marker, and a forge holding no bot login
trusts nobody for any marker — the mapping fails closed
(SP-FORGE-MARKER-TRUST). Read-only, so no importer can widen trust at runtime.
"""

PullRequestState = Literal["open", "merged", "closed", "locked", "unknown"]
MergeRefusal = Literal[
    "pending",
    "not_approved",
    "discussions_not_resolved",
    "requested_changes",
    "conflict",
    "draft",
    "blocked",
    "behind",
    "head_moved",
    "not_open",
    "unrecognized",
    "refused",
]
WRITABLE_STATES: frozenset[str] = frozenset({"open"})
"""States a write (post, merge) may target; ``locked``/``unknown`` refuse (G7)."""

_WriteMethod = TypeVar("_WriteMethod", bound=Callable[..., Any])
CheckState = Literal["success", "failure", "pending", "missing"]


class MergeMethod(StrEnum):
    """How a change request is merged into its base branch."""

    SQUASH = "squash"
    MERGE = "merge"
    REBASE = "rebase"


class ForgeError(Exception):
    """Base class of every error a :class:`Forge` raises.

    Attributes:
        message: The forge's own diagnostic, verbatim (truncated by
            callers when logged).
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class ForgeUnavailableError(ForgeError):
    """The forge binary or its token is missing.

    Attributes:
        binary: The executable that could not be found (``gh``/``glab``).
    """

    def __init__(self, message: str, *, binary: str) -> None:
        super().__init__(message)
        self.binary = binary


class ForgeNotFoundError(ForgeError):
    """The pull / merge request (or another addressed object) does not exist.

    Attributes:
        number: The PR / MR number that was addressed, when known.
    """

    def __init__(self, message: str, *, number: int | None = None) -> None:
        super().__init__(message)
        self.number = number


class ForgeForbiddenError(ForgeError):
    """The token's scope is insufficient for the call (HTTP 401/403)."""


class ForgeMergeRefusedError(ForgeError):
    """The forge refused the merge (pipeline, conflicts, protection).

    Attributes:
        reason: Why, read from forge facts rather than error text:
            ``pending`` (pipeline not succeeded yet), ``not_approved``,
            ``discussions_not_resolved``, ``conflict``, ``head_moved``
            (the head is not the SHA the gate decided at), ``not_open``
            (merged / closed / locked / unknown state) or ``refused``
            (the forge said no and no fact explains why).
    """

    def __init__(self, message: str, *, reason: MergeRefusal = "refused") -> None:
        super().__init__(message)
        self.reason: MergeRefusal = reason

    @property
    def pending(self) -> bool:
        """True when the refusal is a pipeline that has not succeeded yet."""
        return self.reason == "pending"


class ForgeStateRefusedError(ForgeError):
    """A write targeted a change that is not ``open`` (merged, closed, locked, unknown).

    Attributes:
        number: The PR / MR addressed.
        state: The state the forge reported.
    """

    def __init__(self, message: str, *, number: int, state: str) -> None:
        super().__init__(message)
        self.number = number
        self.state = state


class WriteRefusal(StrEnum):
    """Why a forge handle refuses every write (SP-DRY-RUN-NEVER-POSTS)."""

    DRY_RUN = "dry run"
    POSTING_DISABLED = "posting disabled"
    ADVISORY_POST_OFF = "REPOACH_ADVISORY_POST is not 1"


class ForgeWriteRefusedError(RuntimeError):
    """A write was attempted on a read-only forge handle.

    Attributes:
        head: What was refused: the write method and its target
            (``post_review #7``) or the argv head (``api --method POST
            repos/…``).
        reason: Why the handle is read-only.
    """

    def __init__(self, head: str, reason: WriteRefusal) -> None:
        super().__init__(f"{reason.value} attempted a forge write: {head}")
        self.head = head
        self.reason = reason


class ForgeWriteBypassError(RuntimeError):
    """A mutating argv reached a forge's read path without passing the barrier."""


_API_FIELD_FLAGS = frozenset({"-f", "-F", "--field", "--raw-field", "--input"})
_WRITE_VERBS = frozenset(
    {
        "approve",
        "cancel",
        "close",
        "comment",
        "create",
        "delete",
        "edit",
        "lock",
        "merge",
        "note",
        "ready",
        "rebase",
        "reopen",
        "rerun",
        "review",
        "revoke",
        "run",
        "subscribe",
        "unlock",
        "unsubscribe",
        "update",
        "upload",
    }
)


def _api_method(args: Sequence[str]) -> str | None:
    """The explicit HTTP method of a ``gh api`` / ``glab api`` argv, if any."""
    for i, arg in enumerate(args):
        if arg in {"--method", "-X"} and i + 1 < len(args):
            return args[i + 1].upper()
        if arg.startswith("--method="):
            return arg.split("=", 1)[1].upper()
    return None


def _is_field_flag(arg: str) -> bool:
    """Whether ``arg`` gives ``gh api`` / ``glab api`` a body.

    A field or input flag counts alone (``-f``, ``--input``) or joined to
    its value: ``-fkey=v``, ``-Fkey=v``, ``--field=key=v``,
    ``--raw-field=key=v`` and ``--input=file`` carry a body as surely as
    ``-f key=v`` does.
    """
    if arg in _API_FIELD_FLAGS:
        return True
    if arg.startswith(("--field=", "--raw-field=", "--input=")):
        return True
    return arg[:2] in ("-f", "-F") and len(arg) > 2 and not arg.startswith("--")


_GRAPHQL_OPERATION_RE = re.compile(r"\b(?:mutation|subscription)\b")
"""A GraphQL operation keyword other than ``query``, anywhere in a document."""


def _graphql_document(args: Sequence[str]) -> str | None:
    """The one GraphQL document a ``gh api graphql`` argv sends, when its shape allows a read.

    The argv must be ``api graphql`` sent as ``POST`` (or with no method),
    carry its fields only in the separated ``-f``/``-F`` form (no
    ``--input`` body, no ``-fquery=…`` or ``--raw-field=…`` joined form),
    name no ``operationName`` and hold exactly one ``query=`` field.

    Returns:
        That field's document, or ``None`` when the shape is anything else.
    """
    if (
        len(args) < 2
        or list(args[:2]) != ["api", "graphql"]
        or _api_method(args) not in (None, "POST")
    ):
        return None
    if any(_is_field_flag(arg) and arg not in ("-f", "-F") for arg in args):
        return None
    fields = [value for flag, value in itertools.pairwise(args) if flag in _API_FIELD_FLAGS]
    if any(value.startswith("operationName=") for value in fields):
        return None
    documents = [value.split("=", 1)[1] for value in fields if value.startswith("query=")]
    return documents[0] if len(documents) == 1 else None


def _graphql_document_reads(document: str) -> bool:
    """Whether a GraphQL document only queries.

    It must start with ``query`` or ``{`` and name no ``mutation`` or
    ``subscription`` anywhere; a document read from a file (``@…``) does
    not start so and counts as a write.
    """
    return (
        document.lstrip().startswith(("query", "{"))
        and _GRAPHQL_OPERATION_RE.search(document) is None
    )


def _graphql_read(args: Sequence[str]) -> bool:
    """Whether a ``gh api graphql`` argv is a read: a readable shape and a query-only document.

    GraphQL is always sent as ``POST``; what it does is its document's
    operations, so the argv shape (:func:`_graphql_document`) and the
    document (:func:`_graphql_document_reads`) are checked apart; any
    doubt counts as a write (fail closed).
    """
    document = _graphql_document(args)
    return document is not None and _graphql_document_reads(document)


def is_write_argv(args: Sequence[str]) -> bool:
    """True when a ``gh`` / ``glab`` argv (binary excluded) changes forge state.

    ``api`` writes with any method but ``GET``, and with no method when it
    carries a field or an input (both CLIs then default to ``POST``), a
    GraphQL query excepted (:func:`_graphql_read`); any other command
    writes when its verb (``pr comment``, ``mr merge``…) is a mutating one.
    """
    if not args:
        return False
    if _graphql_read(args):
        return False
    if args[0] == "api":
        method = _api_method(args)
        if method is not None:
            return method != "GET"
        return any(_is_field_flag(arg) for arg in args)
    return len(args) > 1 and args[1] in _WRITE_VERBS


def argv_head(args: Sequence[str]) -> str:
    """The loggable head of a write argv: the command and its endpoint, no body."""
    if args and args[0] == "api":
        method = _api_method(args) or "POST"
        endpoint = next((a for a in args[1:] if "/" in a and not a.startswith("-")), "")
        return f"api --method {method} {endpoint}".rstrip()
    return " ".join(args[:3])


class ForgeWriteBarrier:
    """The one gate every forge write passes through (SP-DRY-RUN-NEVER-POSTS).

    A barrier is open (writes go through) or closed with a
    :class:`WriteRefusal`; closing is one-way. A closed barrier refuses
    each write before anything is spawned, records what it refused and
    logs ``forge.write_refused`` once per refusal. Every forge owns one:
    its write methods call :meth:`refuse_if_closed` first, and its argv
    writes go through :meth:`admit`, the only context in which the
    forge's read path accepts a mutating argv (:meth:`require_admitted`).

    Args:
        refusal: Close the barrier from the start with this reason.
    """

    def __init__(self, refusal: WriteRefusal | None = None) -> None:
        self._refusal = refusal
        self._refused: list[str] = []
        self._lock = threading.Lock()
        self._local = threading.local()

    @property
    def read_only(self) -> bool:
        """True once the barrier is closed."""
        return self._refusal is not None

    @property
    def refusal(self) -> WriteRefusal | None:
        """Why the barrier is closed; ``None`` while writes go through."""
        return self._refusal

    @property
    def refused(self) -> list[str]:
        """Every refused write, in order (a copy)."""
        with self._lock:
            return list(self._refused)

    def close(self, refusal: WriteRefusal) -> None:
        """Refuse every write from now on; an already closed barrier keeps its reason."""
        with self._lock:
            if self._refusal is None:
                self._refusal = refusal

    def refuse_if_closed(self, head: str) -> None:
        """Raise :class:`ForgeWriteRefusedError` for ``head`` when the barrier is closed."""
        refusal = self._refusal
        if refusal is None:
            return
        with self._lock:
            self._refused.append(head)
        _log.warning("forge.write_refused", head=head, reason=refusal.value)
        raise ForgeWriteRefusedError(head, refusal)

    @contextmanager
    def admit(self, args: Sequence[str]) -> Iterator[None]:
        """Let one write argv through, or refuse it when the barrier is closed."""
        self.refuse_if_closed(argv_head(args))
        depth = getattr(self._local, "depth", 0)
        self._local.depth = depth + 1
        try:
            yield
        finally:
            self._local.depth = depth

    def require_admitted(self, args: Sequence[str]) -> None:
        """Refuse a mutating argv that did not come through :meth:`admit`.

        Raises:
            ForgeWriteBypassError: ``args`` writes and no admission is open
                on this thread — a write path that skipped the barrier.
        """
        if getattr(self._local, "depth", 0) == 0 and is_write_argv(args):
            raise ForgeWriteBypassError(
                f"write argv bypassed the forge write barrier: {argv_head(args)}"
            )


def write_barrier(method: _WriteMethod) -> _WriteMethod:
    """Guard a numbered forge write: the read-only barrier, then the state (G7).

    Every numbered write method of both forges (``post_comment``,
    ``post_review``, ``dismiss_review``, ``reply``,
    ``upsert_marked_comment``, ``merge``) is
    decorated with this one barrier. A closed :class:`ForgeWriteBarrier`
    refuses first, before any read; otherwise :meth:`Forge.pr_state` is
    read for the method's first argument (the PR / MR number) right
    before the write and :class:`ForgeStateRefusedError` is raised for
    any state outside :data:`WRITABLE_STATES`. A failed state read
    propagates — no write happens on an unknown state.
    """

    @functools.wraps(method)
    def guarded(self: Any, number: int, *args: Any, **kwargs: Any) -> Any:
        self.barrier.refuse_if_closed(f"{method.__name__} #{number}")
        state = self.pr_state(number)
        if state not in WRITABLE_STATES:
            raise ForgeStateRefusedError(
                f"refusing {method.__name__} on #{number}: state is {state!r}",
                number=number,
                state=state,
            )
        return method(self, number, *args, **kwargs)

    return cast(_WriteMethod, guarded)


def unnumbered_write(method: _WriteMethod) -> _WriteMethod:
    """Guard a forge write that targets no existing change (``create_pull_request``)."""

    @functools.wraps(method)
    def guarded(self: Any, *args: Any, **kwargs: Any) -> Any:
        self.barrier.refuse_if_closed(method.__name__)
        return method(self, *args, **kwargs)

    return cast(_WriteMethod, guarded)


class _Model(BaseModel):
    """Shared model config: immutable, unknown fields rejected."""

    model_config = ConfigDict(frozen=True, extra="forbid")


class PullRequest(_Model):
    """A pull request (GitHub) or merge request (GitLab), normalised.

    Attributes:
        number: PR number / MR ``iid``.
        title: Title.
        body: Description markdown (``""`` when absent).
        author: Login / username of the author (``""`` when absent).
        state: ``open``, ``merged``, ``closed``, ``locked`` (GitLab, mid
            merge) or ``unknown`` (a value the forge added); only ``open``
            accepts writes (:data:`WRITABLE_STATES`).
        head_sha: Head commit SHA (``""`` when not reported).
        head_ref: Source branch name (kept even after deletion).
        base_ref: Target branch name.
        url: Web URL.
        draft: True for a draft / work-in-progress change.
        is_cross_repository: True when the head lives in another
            repository (a fork): ``origin`` has no ``refs/heads/<head_ref>``
            for it, only :meth:`Forge.head_ref_spec` (SP-FORK-GATE-HEAD-REF);
            False when the head is positively identified as same-repository
            (or for legacy GitLab payloads without project ids, where
            ``provenance_known`` stays ``False``); ``None`` when omitted or
            when the forge payload omitted or malformed the provenance field
            so security-sensitive callers fail closed.
        provenance_known: Whether provenance was positively established as
            same-repository or cross-repository. Excluded from JSON
            serialisation so recorded GitLab conformance fixtures keep their
            exact shape; defaults to ``False`` when ``is_cross_repository``
            is omitted and is reconciled to ``True`` whenever a strict
            boolean ``is_cross_repository`` is explicitly supplied without
            ``provenance_known=False``.
    """

    number: int
    title: str = ""
    body: str = ""
    author: str = ""
    state: PullRequestState = "open"
    head_sha: str = ""
    head_ref: str = ""
    base_ref: str = ""
    url: str = ""
    draft: bool = False
    is_cross_repository: StrictBool | None = None
    provenance_known: StrictBool = Field(default=False, exclude=True)

    @model_validator(mode="after")
    def _reconcile_provenance(self) -> PullRequest:
        """Keep provenance fail-closed and reject contradictory known states."""
        if self.is_cross_repository is None:
            if "provenance_known" in self.model_fields_set and self.provenance_known:
                raise ValueError("provenance_known cannot be True when is_cross_repository is None")
            object.__setattr__(self, "provenance_known", False)
        elif self.is_cross_repository is True:
            if "provenance_known" in self.model_fields_set and not self.provenance_known:
                raise ValueError(
                    "provenance_known cannot be False when is_cross_repository is True"
                )
            object.__setattr__(self, "provenance_known", True)
        elif (
            "is_cross_repository" in self.model_fields_set
            and "provenance_known" not in self.model_fields_set
        ):
            object.__setattr__(self, "provenance_known", True)
        return self

    @property
    def verified_cross_repository(self) -> bool | None:
        """Strict cross-repository flag when provenance is verified, else ``None``."""
        if not self.provenance_known:
            return None
        return self.is_cross_repository


class Diff(_Model):
    """A change request's unified diff in git's format.

    Attributes:
        text: The full diff, ``diff --git`` headers included.
        files: Post-image paths named by the ``diff --git`` headers, in order.
    """

    text: str
    files: list[str] = Field(default_factory=list)


class Comment(_Model):
    """A comment, review comment or note.

    Attributes:
        id: Forge id of the comment / note.
        author: Login / username (``""`` when the forge reports none).
        body: Markdown body.
        path: File path for an inline comment, else ``None``.
        line: Post-image line for an inline comment, else ``None``.
        created_at: ISO-8601 timestamp as reported (``""`` when absent).
        in_reply_to: Root comment id for a reply, ``None`` for a root.
        thread_id: Forge thread handle (GitLab discussion id), when any.
        edited: True when the forge reports the body changed after it was
            posted (GitHub ``updated_at`` after ``created_at``; GitLab the
            same, a thread's resolution excepted, which also moves it).
            Anyone with write access may edit someone else's comment on
            GitHub, so an edited comment is not the author's word.
    """

    id: int
    author: str = ""
    body: str = ""
    path: str | None = None
    line: int | None = None
    created_at: str = ""
    in_reply_to: int | None = None
    thread_id: str | None = None
    edited: bool = False


class InlineCommentDraft(_Model):
    """One inline comment to post as part of a :class:`ReviewDraft`.

    Attributes:
        path: Repository-relative file path.
        line: 1-based post-image line.
        body: Rendered markdown body.
    """

    path: str
    line: int
    body: str


class ReviewDraft(_Model):
    """A review to post: a verdict, its body and its inline comments.

    Attributes:
        verdict: ``APPROVE``, ``REQUEST_CHANGES`` or ``COMMENT``; an
            unknown value is posted as ``COMMENT``.
        body: Review body markdown.
        comments: Inline comments carried by the review.
        commit_sha: The head the inline comments anchor to. ``None``
            submits a bare verdict (no anchors possible).
    """

    verdict: str
    body: str
    comments: list[InlineCommentDraft] = Field(default_factory=list)
    commit_sha: str | None = None


class Review(_Model):
    """A posted review / approval.

    Attributes:
        id: Forge id (GitHub review id; GitLab verdict note id, or 0).
        author: Reviewer login / username.
        state: Forge state (``APPROVED``, ``CHANGES_REQUESTED``,
            ``COMMENTED``…).
        body: Review body.
        comments: Inline comments the review created, with their ids.
        commit_sha: The commit the review was posted on (GitHub
            ``commit_id``); ``""`` when the forge reports none
            (SP-REVIEW-DISMISS-STALE-BOT-REVIEWS D6).
    """

    id: int = 0
    author: str = ""
    state: str = ""
    body: str = ""
    comments: list[Comment] = Field(default_factory=list)
    commit_sha: str = ""


CHANGES_REQUESTED = "CHANGES_REQUESTED"
"""The forge state of a review that requests changes (GitHub)."""


def _footer(body: str) -> str:
    """The last non-empty line of ``body``, stripped; ``""`` when there is none."""
    return body.rstrip().rsplit("\n", 1)[-1].strip()


def stale_change_requests(
    reviews: Sequence[Review], *, author: str, head_sha: str, signature: str
) -> list[Review]:
    """Select ``author``'s signed change requests posted on a commit other than ``head_sha``.

    SP-REVIEW-DISMISS-STALE-BOT-REVIEWS D2: a review is selected when its
    author is ``author``, the last non-empty line of its body opens with
    ``signature`` (D12), its state is ``CHANGES_REQUESTED``, its commit
    is known and is not ``head_sha``, and its id is known. A review on
    ``head_sha``, a dismissed one, anyone else's, one the same login
    posted without the signature as its footer (quoting it elsewhere
    does not count) and one whose commit is unreported are kept. An
    empty ``author``, ``head_sha`` or ``signature`` selects nothing.

    Args:
        reviews: The pull request's reviews, every page.
        author: The login the forge reported for the review the bot
            posted in this run (D10), never a configured value.
        head_sha: The head the non-blocking verdict was posted on.
        signature: The footer the bot writes as the last line of every
            review body; every ``GITHUB_TOKEN`` workflow posts under the
            same login, so the author alone does not name the bot's
            reviews.

    Returns:
        The reviews to dismiss, in listing order.
    """
    if not author or not head_sha or not signature:
        return []
    return [
        review
        for review in reviews
        if review.author == author
        and _footer(review.body).startswith(signature)
        and review.state == CHANGES_REQUESTED
        and review.commit_sha
        and review.commit_sha != head_sha
        and review.id
    ]


class ReviewThread(_Model):
    """An inline review thread and whether it is resolved (SP-FINDING-THREAD-IDS).

    Attributes:
        root_id: Forge id of the thread's first comment (GitHub review
            comment id, GitLab note id): the id :meth:`Forge.reply` takes.
        thread_id: GitLab discussion id; ``None`` on GitHub, whose thread
            is named by its root comment.
        resolved: True when the forge reports the thread resolved.
        resolved_by: Login of who resolved it (``""`` when open or unreported).
        path: File the root comment sits on; ``""`` when the forge names
            none (a GitLab discussion outside the diff, or a listing that
            does not read it).
        line: Line of the root comment in that file; ``None`` when unknown.
    """

    root_id: int
    thread_id: str | None = None
    resolved: bool = False
    resolved_by: str = ""
    path: str = ""
    line: int | None = None


class CheckRun(_Model):
    """One CI check (GitHub check run / GitLab pipeline job).

    Attributes:
        name: Check name.
        status: Forge status, upper-cased (``COMPLETED``, ``IN_PROGRESS``…).
        conclusion: Forge conclusion, upper-cased (``SUCCESS``, ``FAILURE``…).
        started_at: ISO-8601 start timestamp (``""`` when absent).
        bucket: Coarse class: ``pass``, ``fail``, ``pending``,
            ``skipping``, ``cancel`` (``""`` when unknown).
        link: Web link to the check's log page.
        workflow: Workflow (GitHub) or stage (GitLab) name.
        completed_at: ISO-8601 completion timestamp (``""`` while running
            or when absent).
        head_sha: The commit the check ran on (``""`` when not reported).
    """

    name: str
    status: str = ""
    conclusion: str = ""
    started_at: str = ""
    bucket: str = ""
    link: str = ""
    workflow: str = ""
    completed_at: str = ""
    head_sha: str = ""


class CheckStatus(_Model):
    """The one CI fact at a head.

    Attributes:
        state: ``success``, ``failure``, ``pending`` or ``missing``.
        checks: Per-check detail the state was derived from.
        failed: Required checks that failed, as ``name=CONCLUSION``.
        pending: Required checks still running.
        missing: Required checks never reported.
        required: The required check names the state was judged against
            (empty on a forge with one pipeline status).
    """

    state: CheckState
    checks: list[CheckRun] = Field(default_factory=list)
    failed: list[str] = Field(default_factory=list)
    pending: list[str] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)
    required: list[str] = Field(default_factory=list)


class MergeResult(_Model):
    """Outcome of a successful merge.

    Attributes:
        merged: True when the forge reports the change merged.
        sha: The resulting commit SHA, when the forge reports it.
        message: Tail of the forge's own output, for the audit trail.
    """

    merged: bool
    sha: str | None = None
    message: str = ""


class BranchProtection(_Model):
    """What the forge enforces on a branch.

    Attributes:
        required_checks: Check names the forge requires before merge
            (GitLab: ``["pipeline"]`` when a passing pipeline is required).
        allow_force_push: Whether force pushes are allowed.
        readable: False when the settings could not be read (no
            protection, insufficient scope); callers then use their
            configured fallback. Never an exception.
        merge_method: The project's merge method, when the forge has one.
    """

    required_checks: list[str] = Field(default_factory=list)
    allow_force_push: bool = False
    readable: bool = True
    merge_method: str | None = None


@runtime_checkable
class Forge(Protocol):
    """Every forge operation repoach performs.

    Implementations: :class:`repoach.forge.github.GitHubForge` and
    :class:`repoach.forge.gitlab.GitLabForge`. Construct through
    :func:`repoach.forge.select.select_forge`.
    """

    name: str

    @property
    def barrier(self) -> ForgeWriteBarrier:
        """The write barrier every write of this forge passes through."""
        ...

    @property
    def read_only(self) -> bool:
        """True when :attr:`barrier` refuses every write."""
        ...

    @property
    def refused_writes(self) -> list[str]:
        """Every write :attr:`barrier` refused, in order."""
        ...

    @property
    def bot_username(self) -> str:
        """The login whose trust-bearing markers are honoured (may be empty)."""
        ...

    def available(self) -> bool:
        """True when the forge binary is reachable."""
        ...

    def pull_request(self, number: int) -> PullRequest:
        """Read one pull / merge request."""
        ...

    def pr_state(self, number: int) -> PullRequestState:
        """Read only the state — cheap, consulted before any write."""
        ...

    def head_sha(self, number: int) -> str:
        """Read only the head SHA — cheap, polled by the fresh-head guards."""
        ...

    def diff(self, number: int) -> Diff:
        """Read the change's diff, ``diff --git`` headers included."""
        ...

    def comments(self, number: int) -> list[Comment]:
        """Read every inline review comment (thread roots and replies)."""
        ...

    def conversation_comments(self, number: int) -> list[Comment]:
        """Read the non-inline, non-system conversation comments / notes."""
        ...

    def reviews(self, number: int) -> list[Review]:
        """Read the reviews / approvals."""
        ...

    def review_threads(self, number: int) -> list[ReviewThread]:
        """Read every inline thread with its resolution and who resolved it.

        GitHub: GraphQL ``reviewThreads`` (``isResolved``, ``resolvedBy``),
        keyed by the first comment's ``databaseId``. GitLab: the
        discussions holding a ``DiffNote``, read on their first note
        (``resolved``, ``resolved_by.username``).

        Raises:
            ForgeError: The threads could not be read.
        """
        ...

    def unresolved_threads(self, number: int) -> list[ReviewThread]:
        """Read every review thread still open, over every page (SP-OPEN-THREADS-BLOCK-THE-MERGE).

        The merge gate counts them: a pull request with one open thread
        does not merge. GitHub: GraphQL ``reviewThreads`` whose
        ``isResolved`` is false, 100 per page until ``hasNextPage`` is
        false. GitLab: the discussions whose first note is ``resolvable``
        and not ``resolved``, 100 per page until an empty page. Each
        thread names its root comment id, its file and its line.

        Raises:
            ForgeError: The threads could not be read, or a page is missing.
        """
        ...

    def post_comment(
        self,
        number: int,
        body: str,
        *,
        path: str | None = None,
        line: int | None = None,
        commit_sha: str | None = None,
    ) -> Comment:
        """Post a conversation comment, or an inline one when anchored."""
        ...

    def post_review(self, number: int, review: ReviewDraft) -> Review:
        """Post a verdict with its inline comments.

        The returned review's ``author`` is the poster the forge reported
        in its answer to this write, or ``""`` when the answer names none;
        it is never a configured login such as :attr:`bot_username`
        (SP-REVIEW-DISMISS-STALE-BOT-REVIEWS D13). GitHub: the
        ``user.login`` of the created review on the batched path, ``""``
        on the bare ``gh pr review`` path. GitLab: the ``author.username``
        of the created verdict note.
        """
        ...

    def dismiss_review(self, number: int, review_id: int, message: str) -> None:
        """Dismiss review ``review_id`` with ``message`` (SP-REVIEW-DISMISS-STALE-BOT-REVIEWS D6).

        GitHub: ``PUT pulls/<N>/reviews/<id>/dismissals``. GitLab posts
        no change request, so it has nothing to dismiss and raises.

        Raises:
            ForgeError: The forge rejected the dismissal or has none.
        """
        ...

    def reply(self, number: int, comment_id: int, body: str) -> Comment:
        """Reply in the thread rooted at ``comment_id``."""
        ...

    def find_marked_comment(self, number: int, marker: str) -> Comment | None:
        """Return the oldest trusted conversation comment that ``marker`` opens (:func:`carries_marker`)."""
        ...

    def upsert_marked_comment(self, number: int, marker: str, body: str) -> Comment:
        """Write the one trusted comment ``marker`` opens, with :func:`marked_body`.

        The oldest such comment is edited in place, or one is posted when
        there is none; every other trusted comment ``marker`` opens is
        deleted, so two runs racing on an empty pull request converge on
        one comment.

        Raises:
            ForgeError: The lookup, the write or a deletion failed.
        """
        ...

    def ci_status(
        self,
        number: int,
        *,
        head_sha: str | None = None,
        required: list[str] | tuple[str, ...] | None = None,
    ) -> CheckStatus:
        """Read the one CI fact at the change's head."""
        ...

    def checks(self, number: int) -> list[CheckRun]:
        """Read every CI check / job on the change's head."""
        ...

    def check_log(self, link: str) -> str | None:
        """Read a failed check's log; ``None`` when ``link`` names no log."""
        ...

    def merge(
        self,
        number: int,
        *,
        method: MergeMethod,
        delete_branch: bool,
        head_sha: str | None = None,
    ) -> MergeResult:
        """Merge the change with ``method``, only at ``head_sha`` when given."""
        ...

    def branch_protection(self, branch: str) -> BranchProtection:
        """Read what the forge enforces on ``branch``; never raises."""
        ...

    def open_pull_requests(self, base: str | None = None) -> list[PullRequest]:
        """List open changes, optionally only those targeting ``base``."""
        ...

    def merged_shas(self, base: str) -> set[str]:
        """Return the commit SHAs merged changes landed on ``base``."""
        ...

    def create_pull_request(
        self, *, head: str, base: str, title: str, body: str, draft: bool = False
    ) -> PullRequest:
        """Open a new change request."""
        ...

    def dispatch_workflow(self, workflow: str, inputs: dict[str, str]) -> None:
        """Start ``workflow`` by hand with ``inputs`` (a write, through the barrier)."""
        ...

    def is_trusted_author(self, comment: Comment) -> bool:
        """True when ``comment`` was authored by :attr:`bot_username`."""
        ...

    def is_maintainer(self, login: str) -> bool:
        """True when the forge grants ``login`` maintainer rights on the repository.

        GitHub: collaborator role ``admin`` or ``maintain``. GitLab:
        project member (inherited included) with ``access_level >= 40``.
        :attr:`bot_username`, an empty login and a login that is not a
        plain forge username are never maintainers
        (SP-OWNER-SETTLES-A-FINDING G2).

        Raises:
            ForgeError: The permission could not be read; the caller
                fails closed.
        """
        ...

    def head_ref_spec(self, number: int) -> str:
        """The ref on ``origin`` holding the change's head, fork or not.

        GitHub ``refs/pull/<N>/head``, GitLab
        ``refs/merge-requests/<iid>/head``: the ref :meth:`fetch_head`
        fetches and the one a fork's tip is read from with ``git
        ls-remote`` (SP-FORK-GATE-HEAD-REF).
        """
        ...

    def fetch_head(self, number: int) -> str:
        """Fetch the change's head into the local clone; return the ref fetched."""
        ...

    def git(self, args: list[str]) -> CommandResult:
        """Run ``git`` in the forge's local clone."""
        ...


def diff_files(text: str) -> list[str]:
    """Return the post-image paths named by a diff's ``diff --git`` headers.

    Args:
        text: A unified diff in git's format.

    Returns:
        One path per ``diff --git a/<old> b/<new>`` header, in order.
    """
    files: list[str] = []
    for line in text.splitlines():
        if not line.startswith("diff --git "):
            continue
        _, _, new = line.partition(" b/")
        if new:
            files.append(new)
    return files


def diff_touched_paths(text: str) -> list[str]:
    """Return both pre-image and post-image paths from diff headers.

    Args:
        text: A unified diff in git's format.

    Returns:
        The old and new repository-relative paths, in header order.

    Raises:
        ValueError: A ``diff --git`` header is not complete or does not carry
            the expected ``a/`` and ``b/`` prefixes, or the text has no
            ``diff --git`` header.
    """
    paths: list[str] = []
    found_header = False
    for line in text.splitlines():
        if not line.startswith("diff --git "):
            continue
        found_header = True
        try:
            fields = shlex.split(line)
        except ValueError as exc:
            raise ValueError("malformed diff header") from exc
        if len(fields) != 4 or fields[:2] != ["diff", "--git"]:
            raise ValueError("malformed diff header")
        old_path, new_path = fields[2:]
        if not old_path.startswith("a/") or not new_path.startswith("b/"):
            raise ValueError("diff header lacks a/ and b/ paths")
        paths.extend((old_path[2:], new_path[2:]))
    if not found_header:
        raise ValueError("diff contains no diff --git headers")
    return paths


def neutralise_html_comments(text: str) -> str:
    """Return ``text`` with every HTML comment opener and closer made inert.

    ``<!--`` becomes ``&lt;!--`` and ``-->`` becomes ``--&gt;``: they still
    read as typed on the rendered page, and no text a lens wrote can
    carry a marker into a bot-marked comment.

    Args:
        text: Any text written into a marked comment.

    Returns:
        The text with no HTML comment opener or closer left.
    """
    return text.replace("<!--", "&lt;!--").replace("-->", "--&gt;")


def marked_body(marker: str, body: str) -> str:
    """Return the body a marked comment is written with: ``marker``, then ``body`` made inert.

    A leading ``marker`` already in ``body`` is taken off first, so a
    body rendered with its own marker is written once with it. Every
    other HTML comment in ``body`` goes through
    :func:`neutralise_html_comments`, so the marker on the first line is
    the only one the comment carries.

    Args:
        marker: The HTML marker naming the comment.
        body: The rendered body, with or without ``marker`` in front.

    Returns:
        ``marker``, a newline, then the inert rest of ``body``.
    """
    rest = body[len(marker) :].removeprefix("\n") if body.startswith(marker) else body
    return f"{marker}\n{neutralise_html_comments(rest)}"


def carries_marker(body: str, marker: str) -> bool:
    """Whether a comment body is the comment ``marker`` names: the marker opens it.

    Matching at the start only means a marker quoted anywhere else in a
    comment never makes it the marked one.

    Args:
        body: The comment body as the forge returns it.
        marker: The HTML marker.

    Returns:
        True when ``body`` starts with ``marker``.
    """
    return bool(marker) and body.startswith(marker)


def trusted(bot_username: str, author: str) -> bool:
    """The fail-closed trust rule shared by every forge.

    Args:
        bot_username: The configured bot identity.
        author: The comment's author.

    Returns:
        True only when both are non-empty and equal.
    """
    return bool(bot_username) and bool(author) and author == bot_username


def marker_trust_logins(
    bot_username: str, marker: str, role_logins: Mapping[str, str]
) -> frozenset[str]:
    """Every login whose comment may carry ``marker`` (fail-closed).

    Args:
        bot_username: The bot identity; it may carry every marker.
        marker: The HTML marker naming the comment.
        role_logins: The logins the forge holds per extra trust role,
            keyed by role name (e.g. :data:`MERGE_IDENTITY_ROLE`).

    Returns:
        The empty set when ``bot_username`` is empty, whatever the marker
        and the role logins. Otherwise ``bot_username``, plus the login
        of the role :data:`MARKER_TRUST_ROLES` maps ``marker`` to, when
        the forge holds a non-empty one (SP-FORGE-MARKER-TRUST).
    """
    if not bot_username:
        return frozenset()
    logins = {bot_username}
    role = MARKER_TRUST_ROLES.get(marker)
    if role is not None:
        extra = role_logins.get(role) or ""
        if extra:
            logins.add(extra)
    return frozenset(logins)


def marker_author(
    bot_username: str, author: str, marker: str, role_logins: Mapping[str, str]
) -> bool:
    """Whether ``author`` may have authored the comment ``marker`` opens.

    Fail-closed twin of :func:`marker_trust_logins`: a missing or empty
    author never matches, an empty bot login admits nobody, and an empty
    role login never widens trust (SP-EVIDENCE-SENTINEL-AUTHOR,
    SP-FORGE-MARKER-TRUST).

    Args:
        bot_username: The bot identity.
        author: The comment's author as the forge reports it.
        marker: The HTML marker naming the comment.
        role_logins: The logins the forge holds per extra trust role.

    Returns:
        True when ``author`` is one of :func:`marker_trust_logins`.
    """
    return bool(author) and author in marker_trust_logins(bot_username, marker, role_logins)


FORGE_LOGIN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,254}$")
"""A plain GitHub login or GitLab username: what may be put in a permission URL."""


def is_bot_login(bot_username: str, login: str) -> bool:
    """Whether ``login`` names the bot, compared case-insensitively as forges compare logins.

    Args:
        bot_username: The configured bot identity (may be empty).
        login: A comment author.

    Returns:
        True when both are non-empty and equal once casefolded.
    """
    return bool(bot_username) and bool(login) and login.casefold() == bot_username.casefold()


def maintainer_candidate(bot_username: str, login: str) -> bool:
    """Whether ``login`` may be asked about at all by :meth:`Forge.is_maintainer`.

    The bot's own login is never an owner, and a login that is empty or
    not a plain forge username (``[bot]`` suffixes, slashes, query
    characters) is refused before any URL is built from it.

    Args:
        bot_username: The configured bot identity.
        login: The comment author to check.

    Returns:
        True when ``login`` is a plain username other than the bot's.
    """
    if not login or is_bot_login(bot_username, login):
        return False
    return FORGE_LOGIN_RE.fullmatch(login) is not None


def edited_since(created_at: object, updated_at: object, *, resolved_at: object = None) -> bool:
    """Whether a comment's timestamps say its body changed after it was posted.

    Both forges move ``updated_at`` on an edit. GitLab also moves it to
    ``resolved_at`` when the note's thread is resolved (measured
    2026-11-01 on Yoob !339 and !322: 138 resolved notes, every one so; 83
    open notes, none edited), which is no edit, so ``updated_at`` equal to
    ``resolved_at`` is read as unedited. GitHub has no ``resolved_at``.
    A payload without ``updated_at`` cannot say it was not edited, so it
    reads as edited (fail closed): both forges
    send both fields on every comment and note.

    Args:
        created_at: The comment's ``created_at`` as the forge reports it.
        updated_at: Its ``updated_at``, absent on some payloads.
        resolved_at: GitLab's ``resolved_at`` of the note, when any.

    Returns:
        True when ``updated_at`` differs from ``created_at`` and from
        ``resolved_at``, or is missing.
    """
    if not updated_at:
        return True
    if updated_at == created_at:
        return False
    return updated_at != resolved_at
