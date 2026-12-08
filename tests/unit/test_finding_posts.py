"""SP-FINDING-THREAD-IDS: every posted finding records its forge comment and thread.

The posting path writes one ``finding_posts`` row per inline comment it
posts for a recorded finding, from the forge's own answer: GitHub's
review comment id, root comment id and batched review id; GitLab's note
id and discussion id. A dry run posts nothing and writes nothing. The
owner commands and the closure detection read the recorded thread.
"""

from __future__ import annotations

import itertools
import json
import sqlite3
from pathlib import Path

import pytest
from sqlalchemy.exc import OperationalError

from repoach.forge.github import GhResult, GitHubForge
from repoach.forge.gitlab import GitLabForge
from repoach.forge.protocol import Comment, ForgeError, InlineCommentDraft, ReviewThread
from repoach.forge.runner import CommandResult
from repoach.review import orchestrator
from repoach.review.finding_post_record import (
    RepostSplit,
    pair_posted,
    record_posted_comments,
    split_already_threaded,
)
from repoach.review.finding_post_threads import (
    RepostThreadCheck,
    backfill_finding_posts,
    detect_closed_threads,
)
from repoach.review.finding_posts import (
    FindingPost,
    FindingPostIntegrityError,
    fetch_finding_posts,
    forge_kind,
    init_finding_posts_schema,
    record_finding_post,
)
from repoach.review.findings import (
    ClaimType,
    Finding,
    FindingStatus,
    Severity,
    fetch_findings,
    init_findings_schema,
    record_finding,
)
from repoach.review.findings_bridge import record_findings_for_outcomes
from repoach.review.merge_gate import compute_merge_decision, summarise_ledger_facts
from repoach.review.orchestrator import ReviewTeamOrchestrator, TeamOutcome
from repoach.review.report import render_ledger_report
from repoach.review.reviewer import BotRole, ReviewComment, ReviewerOutcome, ReviewVerdict
from tests.fixtures.generated_artefacts.harness import Repo, install, review

MAINTAINER = "maintainer"
PR = 7
HEAD = "c0ffee" + "0" * 34
BOT = "repoach-bot"
DISCUSSION = "5f665901a9c4fedc6f4528231c3e5137e7ffa112"


def _outcome(role: BotRole, comments: list[ReviewComment]) -> ReviewerOutcome:
    return ReviewerOutcome(
        role=role,
        verdict=ReviewVerdict.REQUEST_CHANGES,
        summary="changes",
        comments=comments,
        model_used="fake",
        elapsed_s=0.0,
        tokens_used=0,
        raw_response="{}",
    )


def _team() -> TeamOutcome:
    return TeamOutcome(
        pr_number=PR, final_verdict=ReviewVerdict.REQUEST_CHANGES, n_blockers=0, n_majors=0
    )


def _record(db: Path, outcomes: list[ReviewerOutcome]) -> None:
    record_findings_for_outcomes(
        db, pr_number=PR, head_sha=HEAD, outcomes=outcomes, round_n=1, diff=""
    )


class BatchForge(GitHubForge):
    """GitHub answering one batched review (id 900) and listing its comments by id."""

    def __init__(self, created: list[dict[str, object]]) -> None:
        super().__init__(cwd=Path("/tmp"), gh_path="/nonexistent/gh", bot_login=BOT)
        self._created = created

    def _run(self, args: list[str], *, input_data: str | None = None) -> GhResult:
        if args[:2] == ["pr", "view"] and args[-1] == "state":
            return GhResult(0, json.dumps({"state": "OPEN"}), "", argv=args)
        return super()._run(args, input_data=input_data)

    def _pr_review_submit_batch(self, pr_number: int, **kwargs: object) -> GhResult:
        return GhResult(0, json.dumps({"id": 900}), "", argv=["gh", "api"])

    def _list_review_id_comments(self, pr_number: int, review_id: int) -> list[dict[str, object]]:
        return self._created


class GitLabSpawner:
    """A GitLab MR !7 that opens a diff discussion per positioned note."""

    def __init__(self) -> None:
        self._ids = itertools.count(501)

    def __call__(self, argv: list[str], *, input_data: str | None = None) -> CommandResult:
        args = argv[1:]
        endpoint = next((a for a in args if "/" in a and not a.startswith("-")), "")
        payload = json.loads(input_data) if input_data else {}
        if endpoint.endswith("merge_requests/7"):
            answer: object = {
                "iid": 7,
                "state": "opened",
                "sha": HEAD,
                "diff_refs": {"base_sha": "b", "start_sha": "s", "head_sha": HEAD},
            }
        elif endpoint.endswith("/discussions"):
            note = {
                "id": next(self._ids),
                "type": "DiffNote",
                "body": payload.get("body", ""),
                "author": {"username": BOT},
                "position": payload.get("position", {}),
            }
            answer = {"id": DISCUSSION, "notes": [note]}
        elif endpoint.endswith("/notes"):
            answer = {"id": next(self._ids), "body": payload.get("body", "")}
        else:
            answer = []
        return CommandResult(returncode=0, stdout=json.dumps(answer), stderr="", argv=argv)


def _gitlab(tmp_path: Path) -> GitLabForge:
    binary = tmp_path / "glab"
    binary.write_text("")
    forge = GitLabForge(cwd=tmp_path, glab_path=str(binary), bot_username=BOT)
    forge._spawn = GitLabSpawner()
    return forge


def test_each_posted_comment_records_one_row_with_the_forge_ids(tmp_path: Path) -> None:
    """AC1: one row per posted inline comment, joined to the finding of its reviewer and line."""
    db = tmp_path / "review.db"
    outcome = _outcome(
        BotRole.SENTINEL,
        [
            ReviewComment(file="src/a.py", line=3, severity="blocker", body="a guard is missing"),
            ReviewComment(file="src/b.py", line=9, severity="major", body="the loop never ends"),
        ],
    )
    _record(db, [outcome])
    forge = BatchForge(
        [
            {"id": 11, "path": "src/a.py", "line": 3, "body": "rendered elsewhere"},
            {"id": 12, "path": "src/b.py", "line": 9, "body": "rendered elsewhere"},
        ]
    )
    team = _team()

    ReviewTeamOrchestrator(forge=forge, db_path=db)._publish_outcome(
        pr_number=PR, outcome=outcome, head_sha=HEAD, team=team, posted_ids={}
    )

    findings = {(f.file, f.line_start): f for f in fetch_findings(db, PR)}
    posts = fetch_finding_posts(db, PR)
    assert team.finding_posts == 2
    assert [
        (p.finding_id, p.comment_id, p.thread_id, p.review_id, p.forge, p.provenance) for p in posts
    ] == [
        (findings[("src/a.py", 3)].id, "11", "11", "900", "github", "posted"),
        (findings[("src/b.py", 9)].id, "12", "12", "900", "github", "posted"),
    ]
    assert {findings[("src/a.py", 3)].finder} == {"sentinel"}
    assert all(p.head_sha == HEAD and p.posted_at for p in posts)


def test_two_reviewers_on_one_line_get_two_rows(tmp_path: Path) -> None:
    """Two findings at the same place, posted twice, keep two distinct comment ids."""
    db = tmp_path / "review.db"
    sentinel = _outcome(
        BotRole.SENTINEL,
        [ReviewComment(file="src/a.py", line=3, severity="blocker", body="the token leaks")],
    )
    tester = _outcome(
        BotRole.TESTER,
        [ReviewComment(file="src/a.py", line=3, severity="major", body="no test covers this")],
    )
    _record(db, [sentinel, tester])
    orch = ReviewTeamOrchestrator(forge=BatchForge([]), db_path=db)
    team = _team()
    for outcome, comment_id in ((sentinel, 21), (tester, 22)):
        orch._forge = BatchForge([{"id": comment_id, "path": "src/a.py", "line": 3}])
        orch._publish_outcome(
            pr_number=PR, outcome=outcome, head_sha=HEAD, team=team, posted_ids={}
        )

    by_finder = {f.id: f.finder for f in fetch_findings(db, PR)}
    posts = fetch_finding_posts(db, PR)
    assert [(by_finder[p.finding_id], p.comment_id) for p in posts] == [
        ("sentinel", "21"),
        ("tester", "22"),
    ]


def test_a_forge_answer_without_an_id_writes_no_row(tmp_path: Path) -> None:
    """The per-comment path with an unparseable answer posts, logs and records nothing."""
    db = tmp_path / "review.db"
    outcome = _outcome(
        BotRole.ARCHITECT,
        [ReviewComment(file="src/a.py", line=3, severity="major", body="split this module")],
    )
    _record(db, [outcome])

    class NoIdForge(BatchForge):
        def _pr_review_comment(self, pr_number: int, **kwargs: object) -> GhResult:
            return GhResult(0, "not json", "", argv=["gh", "api"])

        def _pr_review_submit(self, pr_number: int, **kwargs: object) -> GhResult:
            return GhResult(0, "", "", argv=["gh", "pr", "review"])

    team = _team()
    ReviewTeamOrchestrator(forge=NoIdForge([]), db_path=db)._publish_outcome(
        pr_number=PR, outcome=outcome, head_sha=None, team=team, posted_ids={}
    )

    assert team.posted_comments >= 1
    assert team.finding_posts == 0
    assert fetch_finding_posts(db, PR) == []


def test_pair_posted_falls_back_to_a_unique_line_and_skips_an_ambiguous_one() -> None:
    """A rewritten body pairs on a unique path and line; two drafts on one line pair on body only."""
    comments = [
        ReviewComment(file="src/a.py", line=3, severity="minor", body="one"),
        ReviewComment(file="src/b.py", line=5, severity="minor", body="two"),
        ReviewComment(file="src/b.py", line=5, severity="minor", body="three"),
    ]
    drafts = [
        InlineCommentDraft(path=c.file, line=c.line, body=f"rendered {c.body}") for c in comments
    ]
    created = [
        Comment(id=31, path="src/a.py", line=3, body="rewritten by the forge"),
        Comment(id=32, path="src/b.py", line=5, body="rewritten two"),
        Comment(id=33, path="src/b.py", line=5, body="rendered three"),
    ]

    pairs = pair_posted(comments, drafts, created)

    assert [(comment.body, made.id) for comment, made in pairs] == [("one", 31), ("three", 33)]


def test_pair_posted_identical_drafts_claim_distinct_comments() -> None:
    """Two identical drafts on one line each claim their own created comment."""
    comment = ReviewComment(file="src/a.py", line=3, severity="minor", body="same")
    draft = InlineCommentDraft(path="src/a.py", line=3, body="rendered same")
    created = [
        Comment(id=41, path="src/a.py", line=3, body="rendered same"),
        Comment(id=42, path="src/a.py", line=3, body="rendered same"),
    ]

    pairs = pair_posted([comment, comment], [draft, draft], created)

    assert [made.id for _, made in pairs] == [41, 42]


def test_gitlab_post_records_the_discussion_and_note_ids(tmp_path: Path) -> None:
    """AC2: on GitLab the thread is the 40-hex discussion, the comment the note, no review id."""
    db = tmp_path / "review.db"
    outcome = _outcome(
        BotRole.SENTINEL,
        [ReviewComment(file="src/a.py", line=3, severity="blocker", body="a guard is missing")],
    )
    _record(db, [outcome])
    team = _team()

    ReviewTeamOrchestrator(forge=_gitlab(tmp_path), db_path=db)._publish_outcome(
        pr_number=PR, outcome=outcome, head_sha=HEAD, team=team, posted_ids={}
    )

    [post] = fetch_finding_posts(db, PR)
    assert post.forge == "gitlab"
    assert post.thread_id == DISCUSSION
    assert len(post.thread_id) == 40
    assert post.comment_id == "501"
    assert post.review_id is None
    assert post.finding_id == fetch_findings(db, PR)[0].id


def test_a_post_for_an_unknown_finding_is_refused(tmp_path: Path) -> None:
    """A row naming a finding the PR does not have is never inserted."""
    db = tmp_path / "review.db"
    init_findings_schema(db)
    with pytest.raises(FindingPostIntegrityError):
        record_finding_post(
            db,
            FindingPost(finding_id=41, pr_number=PR, forge="github", head_sha=HEAD, comment_id="1"),
        )
    assert fetch_finding_posts(db, PR) == []


def test_an_older_table_gains_the_missing_columns(tmp_path: Path) -> None:
    """An older ``finding_posts`` keeps its rows and gains the columns added since."""
    db = tmp_path / "review.db"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE finding_posts (id INTEGER PRIMARY KEY, finding_id INTEGER NOT NULL, "
            "pr_number INTEGER NOT NULL, forge TEXT NOT NULL, head_sha TEXT NOT NULL, "
            "comment_id TEXT NOT NULL, provenance TEXT NOT NULL, posted_at TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO finding_posts VALUES (1, 5, 7, 'github', 'abc', '77', 'posted', 'now')"
        )

    init_finding_posts_schema(db)

    [post] = fetch_finding_posts(db, PR)
    assert (post.comment_id, post.thread_id, post.thread_closed_at_head) == ("77", None, None)


def test_dry_run_writes_no_post_and_reports_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """AC1 / AC6: a dry run posts nothing, writes no row, and its JSON says ``finding_posts: 0``."""
    bench = install(monkeypatch, tmp_path)

    class Commenting:
        def __init__(self, **_kwargs: object) -> None:
            self.role = BotRole.SENTINEL

        def review_diff(self, diff: str, **_kwargs: object) -> ReviewerOutcome:
            return _outcome(
                BotRole.SENTINEL,
                [ReviewComment(file="src/x.py", line=1, severity="minor", body="rename x")],
            )

    monkeypatch.setattr(orchestrator, "Sentinel", Commenting)
    repo = Repo(tmp_path / "repo", {"README.md": "base\n"})
    head = repo.push_head({"src/x.py": "x = 1\n"})

    result = review(repo, monkeypatch, capsys, head=head)

    assert result.payload["finding_posts"] == 0
    assert result.payload["threads_closed"] == []
    assert any(f.file == "src/x.py" for f in fetch_findings(bench.db_path, PR))
    with sqlite3.connect(bench.db_path) as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
        assert "finding_posts" in tables
        assert conn.execute("SELECT count(*) FROM finding_posts").fetchone() == (0,)


class ThreadForge(BatchForge):
    """Serves review threads and inline comments; ``maintainer`` is the only maintainer."""

    def __init__(self, threads: list[ReviewThread], inline: list[Comment] | None = None) -> None:
        super().__init__([])
        self._threads = threads
        self._inline = inline or []
        self.thread_reads = 0

    def review_threads(self, number: int) -> list[ReviewThread]:
        self.thread_reads += 1
        return self._threads

    def comments(self, number: int) -> list[Comment]:
        return self._inline

    def conversation_comments(self, number: int) -> list[Comment]:
        return []

    def is_maintainer(self, login: str) -> bool:
        return login == MAINTAINER


def _blocking(db: Path, *, line: int = 10) -> int:
    init_findings_schema(db)
    return record_finding(
        db,
        Finding(
            pr_number=PR,
            head_sha=HEAD,
            round=1,
            finder="sentinel",
            claim_type=ClaimType.SPEC_GAP,
            severity=Severity.BLOCKING,
            file="src/x.py",
            line_start=line,
            line_end=line,
            claim="the environment is not protected",
            evidence_pointer=f"src/x.py:{line}",
            status=FindingStatus.VERIFIED,
            verification_method="refuter",
            verification_result="confirmed",
        ),
    )


def _post(db: Path, finding_id: int, comment_id: int) -> None:
    record_finding_post(
        db,
        FindingPost(
            finding_id=finding_id,
            pr_number=PR,
            forge="github",
            head_sha=HEAD,
            comment_id=str(comment_id),
            thread_id=str(comment_id),
        ),
    )


def test_a_thread_resolved_by_a_maintainer_is_recorded_and_settles_nothing(
    tmp_path: Path,
) -> None:
    """The closure is recorded with its head and login; the finding keeps its status."""
    db = tmp_path / "review.db"
    finding_id = _blocking(db)
    _post(db, finding_id, 77)
    forge = ThreadForge([ReviewThread(root_id=77, resolved=True, resolved_by=MAINTAINER)])

    run = detect_closed_threads(forge, db, pr_number=PR, head_sha=HEAD)

    assert run.lines() == [f"thread closed by {MAINTAINER} for #{finding_id}"]
    [post] = fetch_finding_posts(db, PR)
    assert (post.thread_closed_at_head, post.thread_closed_by) == (HEAD, MAINTAINER)
    assert fetch_findings(db, PR)[0].status is FindingStatus.VERIFIED
    again = detect_closed_threads(forge, db, pr_number=PR, head_sha="later")
    assert again.closures == []
    assert forge.thread_reads == 1


def test_a_thread_resolved_by_the_bot_is_recorded(tmp_path: Path) -> None:
    """The role that opened the thread (the bot login) may close it."""
    db = tmp_path / "review.db"
    finding_id = _blocking(db)
    _post(db, finding_id, 77)
    forge = ThreadForge([ReviewThread(root_id=77, resolved=True, resolved_by="Repoach-Bot")])

    run = detect_closed_threads(forge, db, pr_number=PR, head_sha=HEAD)

    assert [c.counted for c in run.closures] == [True]
    assert fetch_finding_posts(db, PR)[0].thread_closed_by == "Repoach-Bot"


def test_a_thread_resolved_by_someone_else_is_reported_not_recorded(tmp_path: Path) -> None:
    """A resolver who is neither the bot nor a maintainer is named and not counted."""
    db = tmp_path / "review.db"
    finding_id = _blocking(db)
    _post(db, finding_id, 77)
    forge = ThreadForge([ReviewThread(root_id=77, resolved=True, resolved_by="author")])

    run = detect_closed_threads(forge, db, pr_number=PR, head_sha=HEAD)

    assert run.lines() == [
        f"thread resolved by author for #{finding_id}: not counted, neither the bot nor a "
        "maintainer"
    ]
    assert fetch_finding_posts(db, PR)[0].thread_closed_at_head is None


def test_thread_resolved_with_unreadable_maintainer_permission_records_nothing(
    tmp_path: Path,
) -> None:
    """A resolver whose permission the forge cannot read is not counted and is asked again next run."""
    db = tmp_path / "review.db"
    _post(db, _blocking(db), 77)

    class Unreadable(ThreadForge):
        def is_maintainer(self, login: str) -> bool:
            self.permission_reads += 1
            raise ForgeError("HTTP 502 reading permission")

    forge = Unreadable([ReviewThread(root_id=77, resolved=True, resolved_by=MAINTAINER)])
    forge.permission_reads = 0

    first = detect_closed_threads(forge, db, pr_number=PR, head_sha=HEAD)
    second = detect_closed_threads(forge, db, pr_number=PR, head_sha=HEAD)

    assert first.closures == [] and second.closures == []
    assert fetch_finding_posts(db, PR)[0].thread_closed_at_head is None
    assert forge.permission_reads == 2


def test_two_posts_of_one_finding_closed_by_one_login_report_once(tmp_path: Path) -> None:
    """Both posts are recorded closed; the report names the finding and login once."""
    db = tmp_path / "review.db"
    finding_id = _blocking(db)
    _post(db, finding_id, 77)
    _post(db, finding_id, 88)
    forge = ThreadForge(
        [
            ReviewThread(root_id=77, resolved=True, resolved_by=MAINTAINER),
            ReviewThread(root_id=88, resolved=True, resolved_by=MAINTAINER),
        ]
    )

    run = detect_closed_threads(forge, db, pr_number=PR, head_sha=HEAD)

    assert run.lines() == [f"thread closed by {MAINTAINER} for #{finding_id}"]
    assert [p.thread_closed_by for p in fetch_finding_posts(db, PR)] == [MAINTAINER, MAINTAINER]


def test_unreadable_threads_redact_what_the_forge_echoed(tmp_path: Path) -> None:
    """A token the forge's error echoes never reaches the report line."""
    db = tmp_path / "review.db"
    _post(db, _blocking(db), 77)
    secret = "ghp_" + "a" * 36

    class Echoing(ThreadForge):
        def review_threads(self, number: int) -> list[ReviewThread]:
            raise ForgeError(f"HTTP 401 Authorization: token {secret}")

    [line] = detect_closed_threads(Echoing([]), db, pr_number=PR, head_sha=HEAD).lines()
    assert line.startswith("thread closures unread: ")
    assert secret not in line


def test_forge_kind_names_only_the_forges_that_keep_threads() -> None:
    """GitHub and GitLab map to themselves; any other forge maps to nothing."""
    assert (forge_kind("github"), forge_kind("gitlab"), forge_kind("local")) == (
        "github",
        "gitlab",
        None,
    )


def test_no_recorded_thread_reads_no_forge_thread(tmp_path: Path) -> None:
    """With no post on record the forge is not asked about its threads."""
    db = tmp_path / "review.db"
    _blocking(db)
    forge = ThreadForge([])
    assert detect_closed_threads(forge, db, pr_number=PR, head_sha=HEAD).closures == []
    assert forge.thread_reads == 0


def test_unreadable_threads_record_nothing_and_say_why(tmp_path: Path) -> None:
    """A forge that cannot list its threads records nothing and reports the reason."""
    db = tmp_path / "review.db"
    _post(db, _blocking(db), 77)

    class Broken(ThreadForge):
        def review_threads(self, number: int) -> list[ReviewThread]:
            raise ForgeError("HTTP 502")

    run = detect_closed_threads(Broken([]), db, pr_number=PR, head_sha=HEAD)
    assert run.lines() == ["thread closures unread: HTTP 502"]


def test_render_ledger_report_includes_closed_threads_section_only_when_thread_lines_given(
    tmp_path: Path,
) -> None:
    """The archive report lists the closures under ``## Closed threads``, and only when there are some."""
    db = tmp_path / "review.db"
    finding_id = _blocking(db)
    facts = summarise_ledger_facts(db, pr_number=PR, head_sha=HEAD)
    line = f"thread closed by {MAINTAINER} for #{finding_id}"

    with_closure = render_ledger_report(
        db, pr_number=PR, decision=compute_merge_decision(facts), facts=facts, thread_lines=[line]
    )
    without = render_ledger_report(
        db, pr_number=PR, decision=compute_merge_decision(facts), facts=facts, thread_lines=[]
    )

    assert "## Closed threads" in with_closure
    assert line in with_closure
    assert "## Closed threads" not in without


def test_thread_closure_write_failure_keeps_review_going(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ledger that refuses the closure write ends the detection with its error; the run goes on."""
    db = tmp_path / "review.db"
    _post(db, _blocking(db), 77)

    def locked(*_args: object, **_kwargs: object) -> None:
        raise OperationalError("UPDATE finding_posts", {}, Exception("database is locked"))

    monkeypatch.setattr("repoach.review.finding_post_threads.mark_thread_closed", locked)
    forge = ThreadForge([ReviewThread(root_id=77, resolved=True, resolved_by=MAINTAINER)])

    run = ReviewTeamOrchestrator(forge=forge, db_path=db)._detect_thread_closures(PR, head_sha=HEAD)

    assert run.closures == []
    assert run.lines() == ["thread closures unread: OperationalError"]
    assert fetch_finding_posts(db, PR)[0].thread_closed_at_head is None


def test_non_numeric_comment_id_is_not_a_thread_root() -> None:
    """A comment id that is not a number names no root a reply could take."""
    post = FindingPost(finding_id=1, pr_number=PR, forge="gitlab", head_sha=HEAD, comment_id="n/a")
    assert post.root_id is None
    assert post.is_root is False
    numeric = post.model_copy(update={"comment_id": "501"})
    assert (numeric.root_id, numeric.is_root) == (501, True)


def test_local_forge_records_no_rows(tmp_path: Path) -> None:
    """A forge that keeps no threads (the bench's ``local``) gets no row, even for a known finding."""
    db = tmp_path / "review.db"
    outcome = _outcome(
        BotRole.SENTINEL,
        [ReviewComment(file="src/a.py", line=3, severity="blocker", body="a guard is missing")],
    )
    _record(db, [outcome])

    written = record_posted_comments(
        db,
        forge_name="local",
        pr_number=PR,
        role=BotRole.SENTINEL,
        head_sha=HEAD,
        posted=[(outcome.comments[0], Comment(id=11, path="src/a.py", line=3))],
        review_id=None,
    )

    assert written == 0
    assert fetch_finding_posts(db, PR) == []


def test_a_root_id_match_wins_over_a_discussion_id_match(tmp_path: Path) -> None:
    """A post is matched to the thread rooted at its comment before any thread sharing its discussion id."""
    db = tmp_path / "review.db"
    finding_id = _blocking(db)
    record_finding_post(
        db,
        FindingPost(
            finding_id=finding_id,
            pr_number=PR,
            forge="gitlab",
            head_sha=HEAD,
            comment_id="501",
            thread_id=DISCUSSION,
        ),
    )
    forge = ThreadForge(
        [
            ReviewThread(root_id=900, thread_id=DISCUSSION, resolved=True, resolved_by="author"),
            ReviewThread(root_id=501, thread_id="b" * 40, resolved=True, resolved_by=MAINTAINER),
        ]
    )

    run = detect_closed_threads(forge, db, pr_number=PR, head_sha=HEAD)

    assert run.lines() == [f"thread closed by {MAINTAINER} for #{finding_id}"]


OPEN_41 = [ReviewThread(root_id=41, resolved=False)]
"""The forge's view of the recorded thread rooted at comment 41: still open."""

GUARD = ReviewComment(file="src/a.py", line=3, severity="blocker", body="a guard is missing")
"""The Sentinel comment whose finding gets the recorded thread 41."""


class UnreadablePermissionForge(ThreadForge):
    """A :class:`ThreadForge` whose collaborator-permission read fails."""

    def is_maintainer(self, login: str) -> bool:
        raise ForgeError("gh: Something went wrong (HTTP 502)")


class UnreadableThreadsForge(ThreadForge):
    """A :class:`ThreadForge` whose review-thread read fails."""

    def review_threads(self, number: int) -> list[ReviewThread]:
        self.thread_reads += 1
        raise ForgeError("gh: Something went wrong (HTTP 502)")


def _split(
    db: Path,
    *,
    head_sha: str = HEAD,
    provenance: str = "posted",
    forge: ThreadForge | None = None,
    comments: list[ReviewComment] | None = None,
    forge_name: str = "github",
) -> RepostSplit:
    """Record one Sentinel finding at HEAD, one post of it at ``head_sha``, and split the comments again."""
    _record(db, [_outcome(BotRole.SENTINEL, [GUARD])])
    [finding] = fetch_findings(db, PR)
    assert finding.id is not None
    record_finding_post(
        db,
        FindingPost(
            finding_id=finding.id,
            pr_number=PR,
            forge="github",
            head_sha=head_sha,
            comment_id="41",
            thread_id=None if provenance == "digest" else "41",
            provenance=provenance,
        ),
    )
    check = RepostThreadCheck(forge or ThreadForge(OPEN_41), pr_number=PR)
    return split_already_threaded(
        db,
        forge_name=forge_name,
        pr_number=PR,
        role=BotRole.SENTINEL,
        head_sha=HEAD,
        comments=comments or [GUARD],
        release_reason=check.release_reason,
    )


def _held_back(db: Path, *, head_sha: str, provenance: str) -> tuple[list[int], list[int]]:
    """The lines posted and the findings held back when the recorded thread is open."""
    split = _split(db, head_sha=head_sha, provenance=provenance)
    return [c.line for c in split.to_post], [s.finding_id for s in split.skipped]


def test_a_thread_at_the_same_head_holds_the_comment_back(tmp_path: Path) -> None:
    """SP-REVIEW-NO-REPOST-REFUTED D1, D6: a root post at the head whose thread is open holds its finding's comment back."""
    db = tmp_path / "review.db"

    assert _held_back(db, head_sha=HEAD, provenance="posted") == ([], [1])


def test_a_thread_at_another_head_holds_nothing_back(tmp_path: Path) -> None:
    """SP-REVIEW-NO-REPOST-REFUTED D2: a post at another head does not stop the post at this one."""
    db = tmp_path / "review.db"

    assert _held_back(db, head_sha="f" * 40, provenance="posted") == ([3], [])


def test_a_thread_on_another_forge_holds_nothing_back(tmp_path: Path) -> None:
    """SP-REVIEW-NO-REPOST-REFUTED 0.4: same PR and sha, a GitHub thread does not stop a GitLab post."""
    split = _split(tmp_path / "review.db", forge_name="gitlab")

    assert (split.to_post, split.skipped, split.released) == ([GUARD], [], [])


def test_without_a_head_sha_nothing_is_held_back(tmp_path: Path) -> None:
    """SP-REVIEW-NO-REPOST-REFUTED: with no head the outcome is kept whole and no thread is read."""
    db = tmp_path / "review.db"
    _split(db)
    forge = ThreadForge(OPEN_41)
    outcome = _outcome(BotRole.SENTINEL, [GUARD])
    team = _team()

    kept = ReviewTeamOrchestrator(forge=forge, db_path=db)._hold_back_reposts(
        pr_number=PR,
        outcome=outcome,
        head_sha=None,
        team=team,
        threads=RepostThreadCheck(forge, pr_number=PR),
    )

    assert kept == outcome
    assert (team.repost_skipped, team.repost_lines, forge.thread_reads) == ([], [], 0)


def test_a_nit_digest_row_holds_nothing_back(tmp_path: Path) -> None:
    """SP-REVIEW-NO-REPOST-REFUTED D1: a digest row is not a thread, the comment is posted."""
    db = tmp_path / "review.db"

    assert _held_back(db, head_sha=HEAD, provenance="digest") == ([3], [])


def test_a_thread_resolved_by_a_maintainer_holds_the_comment_back(tmp_path: Path) -> None:
    """SP-REVIEW-NO-REPOST-REFUTED 0.3 D6: a maintainer's resolution holds the repost back."""
    forge = ThreadForge([ReviewThread(root_id=41, resolved=True, resolved_by=MAINTAINER)])

    split = _split(tmp_path / "review.db", forge=forge)

    assert (split.to_post, [s.finding_id for s in split.skipped], split.released) == ([], [1], [])


def test_a_thread_resolved_by_a_non_maintainer_releases_the_comment(tmp_path: Path) -> None:
    """SP-REVIEW-NO-REPOST-REFUTED 0.3 D6: the PR author's resolution does not count; the comment is posted and named."""
    forge = ThreadForge([ReviewThread(root_id=41, resolved=True, resolved_by="author")])

    split = _split(tmp_path / "review.db", forge=forge)

    assert (split.to_post, split.skipped) == ([GUARD], [])
    assert [r.line_text() for r in split.released] == [
        "repost released: sentinel src/a.py:3 = #1, thread 41: "
        "thread resolved by author, neither the bot nor a maintainer"
    ]


def test_an_unreadable_resolver_permission_releases_the_comment(tmp_path: Path) -> None:
    """SP-REVIEW-NO-REPOST-REFUTED 0.3 D6: a permission that cannot be read holds nothing back; it is named."""
    forge = UnreadablePermissionForge(
        [ReviewThread(root_id=41, resolved=True, resolved_by=MAINTAINER)]
    )

    split = _split(tmp_path / "review.db", forge=forge)

    assert (split.to_post, split.skipped) == ([GUARD], [])
    assert [r.reason for r in split.released] == [f"permission of resolver {MAINTAINER} unreadable"]


def test_unreadable_review_threads_release_the_comment(tmp_path: Path) -> None:
    """SP-REVIEW-NO-REPOST-REFUTED 0.3 D6: when the threads cannot be read, the comment is posted and named."""
    forge = UnreadableThreadsForge([])

    split = _split(tmp_path / "review.db", forge=forge)

    assert (split.to_post, split.skipped) == ([GUARD], [])
    assert [r.reason.split(":")[0] for r in split.released] == ["review threads unreadable"]
    assert forge.thread_reads == 1


def test_only_the_threaded_comment_is_held_back_from_a_mixed_list(tmp_path: Path) -> None:
    """SP-REVIEW-NO-REPOST-REFUTED 0.3: a comment joining no finding is posted, in order, beside a held one."""
    unrecorded = ReviewComment(file="src/b.py", line=8, severity="blocker", body="off the diff")

    split = _split(tmp_path / "review.db", comments=[unrecorded, GUARD, unrecorded])

    assert split.to_post == [unrecorded, unrecorded]
    assert [(s.file, s.line, s.comment_id) for s in split.skipped] == [("src/a.py", 3, "41")]
    assert split.released == []


def test_a_thread_the_forge_no_longer_lists_releases_the_comment(tmp_path: Path) -> None:
    """SP-REVIEW-NO-REPOST-REFUTED D6: a recorded thread missing from the forge's list holds nothing back."""
    split = _split(tmp_path / "review.db", forge=ThreadForge([]))

    assert (split.to_post, split.skipped) == ([GUARD], [])
    assert [r.reason for r in split.released] == ["thread not listed by the forge"]


def test_a_thread_resolved_by_an_unreported_login_releases_the_comment(tmp_path: Path) -> None:
    """SP-REVIEW-NO-REPOST-REFUTED D6: a resolution the forge reports with no login holds nothing back."""
    forge = ThreadForge([ReviewThread(root_id=41, resolved=True, resolved_by="")])

    split = _split(tmp_path / "review.db", forge=forge)

    assert (split.to_post, split.skipped) == ([GUARD], [])
    assert [r.reason for r in split.released] == ["thread resolved by an unreported login"]


def test_a_thread_resolved_by_the_bot_holds_the_comment_back(tmp_path: Path) -> None:
    """SP-REVIEW-NO-REPOST-REFUTED D6: the bot's own resolution holds the repost back like a maintainer's."""
    forge = ThreadForge([ReviewThread(root_id=41, resolved=True, resolved_by=BOT)])

    split = _split(tmp_path / "review.db", forge=forge)

    assert (split.to_post, [s.comment_id for s in split.skipped], split.released) == (
        [],
        ["41"],
        [],
    )


OLD_ROOT_41 = Comment(id=41, author=BOT, body="a guard is missing", path="src/a.py", line=3)
"""A bot root opened on GUARD's line at an older head; the forge says nothing of that head."""


def _backfilled_split(db: Path, *, posted_too: bool) -> tuple[RepostSplit, ThreadForge]:
    """Backfill OLD_ROOT_41 onto the Sentinel finding at HEAD, optionally beside a posted root 42."""
    _record(db, [_outcome(BotRole.SENTINEL, [GUARD])])
    forge = ThreadForge(
        [ReviewThread(root_id=41, resolved=False), ReviewThread(root_id=42, resolved=False)],
        inline=[OLD_ROOT_41],
    )
    report = backfill_finding_posts(db, forge, PR, bot_login=BOT)
    assert report.linked == 1
    [backfilled] = fetch_finding_posts(db, PR)
    assert (backfilled.provenance, backfilled.head_sha) == ("backfill", HEAD)
    if posted_too:
        record_finding_post(
            db,
            FindingPost(
                finding_id=backfilled.finding_id,
                pr_number=PR,
                forge="github",
                head_sha=HEAD,
                comment_id="42",
                thread_id="42",
            ),
        )
    check = RepostThreadCheck(forge, pr_number=PR)
    split = split_already_threaded(
        db,
        forge_name="github",
        pr_number=PR,
        role=BotRole.SENTINEL,
        head_sha=HEAD,
        comments=[GUARD],
        release_reason=check.release_reason,
    )
    return split, forge


def test_a_backfilled_thread_holds_nothing_back(tmp_path: Path) -> None:
    """SP-REVIEW-NO-REPOST-REFUTED 0.7 D9: a backfill row carries the finding's head, not the thread's; it holds nothing back."""
    split, forge = _backfilled_split(tmp_path / "review.db", posted_too=False)

    assert (split.to_post, split.skipped, split.released) == ([GUARD], [], [])
    assert forge.thread_reads == 0


def test_a_posted_root_beside_a_backfilled_thread_still_holds(tmp_path: Path) -> None:
    """SP-REVIEW-NO-REPOST-REFUTED 0.7 D9: only the backfill row is ignored; the posted root at HEAD holds."""
    split, _ = _backfilled_split(tmp_path / "review.db", posted_too=True)

    assert (split.to_post, [s.comment_id for s in split.skipped], split.released) == (
        [],
        ["42"],
        [],
    )


def _split_two_roots(db: Path, threads: list[ReviewThread]) -> RepostSplit:
    """Record one Sentinel finding with two root posts at HEAD (41, then 42) and split GUARD again."""
    _record(db, [_outcome(BotRole.SENTINEL, [GUARD])])
    [finding] = fetch_findings(db, PR)
    assert finding.id is not None
    for comment_id in ("41", "42"):
        record_finding_post(
            db,
            FindingPost(
                finding_id=finding.id,
                pr_number=PR,
                forge="github",
                head_sha=HEAD,
                comment_id=comment_id,
                thread_id=comment_id,
                provenance="posted",
            ),
        )
    check = RepostThreadCheck(ThreadForge(threads), pr_number=PR)
    return split_already_threaded(
        db,
        forge_name="github",
        pr_number=PR,
        role=BotRole.SENTINEL,
        head_sha=HEAD,
        comments=[GUARD],
        release_reason=check.release_reason,
    )


def test_a_newer_holding_thread_holds_the_comment_back_after_a_release(tmp_path: Path) -> None:
    """SP-REVIEW-NO-REPOST-REFUTED 0.5 D7: the first root released, the second resolved by a maintainer: held back."""
    split = _split_two_roots(
        tmp_path / "review.db",
        [
            ReviewThread(root_id=41, resolved=True, resolved_by="author"),
            ReviewThread(root_id=42, resolved=True, resolved_by=MAINTAINER),
        ],
    )

    assert (split.to_post, [s.comment_id for s in split.skipped], split.released) == (
        [],
        ["42"],
        [],
    )


def test_a_comment_is_released_only_when_every_root_releases_it(tmp_path: Path) -> None:
    """SP-REVIEW-NO-REPOST-REFUTED 0.5 D7: both roots release; the comment is posted, one reason per thread."""
    split = _split_two_roots(
        tmp_path / "review.db",
        [
            ReviewThread(root_id=41, resolved=True, resolved_by="author"),
            ReviewThread(root_id=42, resolved=True, resolved_by=""),
        ],
    )

    assert (split.to_post, split.skipped) == ([GUARD], [])
    assert [(r.comment_id, r.reason) for r in split.released] == [
        ("41", "thread resolved by author, neither the bot nor a maintainer"),
        ("42", "thread resolved by an unreported login"),
    ]
