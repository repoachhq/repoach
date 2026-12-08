"""SP-REVIEW-NO-REPOST-REFUTED AC1-AC3, AC6-AC9, AC11: no repost across runs at one head.

PR #389's sequence through the real :class:`~repoach.forge.github.GitHubForge`
with a stubbed ``gh`` that plays GitHub in memory: a posting ``review pr 7``
opens the Tester's thread at head H; a maintainer answers it and
resolves it; the next posting ``review pr 7`` at H replays the stored run
and must not open the thread again, so the open-thread count the merge
gate reads stays where the maintainer left it. An unresolved thread is
not duplicated either, a forced fresh run at H holds it back the same
way, and a new head whose code changed posts the finding again, as
before. A thread resolved by someone who is not a maintainer, or by a
login whose permission cannot be read, holds nothing back: the finding
is posted again and named; once the newer thread holds, a third run at
H posts nothing more. An unreadable ledger posts the comment and names
the failure.
"""

from __future__ import annotations

import functools
import itertools
import json
from pathlib import Path

import pytest
import typer
from sqlalchemy.exc import OperationalError

from repoach.cli import review_cmds
from repoach.forge.github import GhResult
from repoach.review import finding_post_record, orchestrator
from repoach.review.finding_posts import fetch_finding_posts
from repoach.review.orchestrator import run_review
from repoach.review.reviewer import BotRole, ReviewComment, ReviewerOutcome, ReviewVerdict
from tests.fixtures.generated_artefacts.harness import Forge, Repo, Review, install
from tests.forge_fakes import threads_page

MAINTAINER = "maintainer"
AUTHOR = "author"
UNREADABLE = "ghost"
PR = 7
CLAIM = "the env file is sourced before the provider is checked"


class GitHub(Forge):
    """The harness forge, playing GitHub's reviews, comments and threads in memory.

    Every root inline comment is one review thread; ``resolved`` maps the
    root ids resolved to who resolved them. Only ``MAINTAINER`` holds the
    ``maintain`` role; the permission of ``UNREADABLE`` cannot be read.
    As on GitHub (measured on PR #408, 2026-12-08), ``GET
    pulls/<N>/reviews/<id>/comments`` omits the ``line`` and
    ``original_line`` keys; only ``GET pulls/<N>/comments`` carries the
    line.
    """

    def __init__(self, repo: Repo, head: str) -> None:
        super().__init__(repo, PR, head)
        self.inline: list[dict[str, object]] = []
        self.resolved: dict[int, str] = {}
        self._ids = itertools.count(4437504238)

    def roots(self) -> list[dict[str, object]]:
        """The root inline comments, one per thread."""
        return [c for c in self.inline if "in_reply_to_id" not in c]

    def answer_and_resolve(self, root: dict[str, object], login: str = MAINTAINER) -> None:
        """``login`` replies in the thread of ``root`` and resolves it."""
        self.inline.append(
            {
                "id": next(self._ids),
                "in_reply_to_id": root["id"],
                "user": {"login": login},
                "path": root["path"],
                "line": root["line"],
                "body": "Sourced on purpose: the provider check reads it.",
                "created_at": "2026-12-07T20:15:00Z",
                "updated_at": "2026-12-07T20:15:00Z",
            }
        )
        self.resolved[int(str(root["id"]))] = login

    def _nodes(self) -> list[dict[str, object]]:
        return [
            {
                "isResolved": int(str(c["id"])) in self.resolved,
                "resolvedBy": (
                    {"login": self.resolved[int(str(c["id"]))]}
                    if int(str(c["id"])) in self.resolved
                    else None
                ),
                "path": c["path"],
                "line": c["line"],
                "originalLine": c["line"],
                "comments": {"nodes": [{"databaseId": c["id"]}]},
            }
            for c in self.roots()
        ]

    def _run(self, args: list[str], *, input_data: str | None = None) -> GhResult:
        endpoint = next((a for a in args[1:] if "/" in a and not a.startswith("-")), "")
        if args[:3] == ["api", "--method", "POST"] and endpoint.endswith(f"/pulls/{PR}/reviews"):
            payload = json.loads(input_data or "{}")
            review_id = next(self._ids)
            for draft in payload.get("comments", []):
                self.inline.append(
                    {
                        "id": next(self._ids),
                        "pull_request_review_id": review_id,
                        "user": {"login": "bot"},
                        "path": draft["path"],
                        "line": draft["line"],
                        "body": draft["body"],
                        "created_at": "2026-12-07T20:12:00Z",
                        "updated_at": "2026-12-07T20:12:00Z",
                    }
                )
            return GhResult(0, json.dumps({"id": review_id}), "", argv=args)
        if "/reviews/" in endpoint and endpoint.endswith("/comments"):
            review_id = int(endpoint.split("/")[-2])
            listed = [
                {key: value for key, value in c.items() if key not in {"line", "original_line"}}
                for c in self.inline
                if c.get("pull_request_review_id") == review_id
            ]
            return GhResult(0, json.dumps(listed), "", argv=args)
        if endpoint.endswith(f"/pulls/{PR}/comments"):
            return GhResult(0, json.dumps([self.inline]), "", argv=args)
        if endpoint.endswith(f"/issues/{PR}/comments"):
            if "POST" in args:
                return GhResult(0, json.dumps({"id": next(self._ids)}), "", argv=args)
            return GhResult(0, json.dumps([[]]), "", argv=args)
        if args[:2] == ["api", "graphql"]:
            return GhResult(0, json.dumps([threads_page(self._nodes())]), "", argv=args)
        if len(args) == 2 and args[0] == "api" and args[1].endswith("/permission"):
            login = args[1].split("/")[-2]
            if login == UNREADABLE:
                return GhResult(1, "", "gh: Something went wrong (HTTP 502)", argv=args)
            role = "maintain" if login == MAINTAINER else "read"
            return GhResult(0, json.dumps({"role_name": role}), "", argv=args)
        return super()._run(args, input_data=input_data)


class OneFindingTester:
    """A Tester raising one thread-opening finding on ``scripts/job.sh`` line 2."""

    def __init__(self, **_kwargs: object) -> None:
        self.role = BotRole.TESTER

    def review_diff(self, diff: str, **_kwargs: object) -> ReviewerOutcome:
        return ReviewerOutcome(
            role=BotRole.TESTER,
            verdict=ReviewVerdict.REQUEST_CHANGES,
            summary="one finding",
            comments=[ReviewComment(file="scripts/job.sh", line=2, severity="major", body=CLAIM)],
            model_used="fake",
            elapsed_s=0.0,
            tokens_used=0,
            raw_response="{}",
        )


def _review(
    repo: Repo,
    forge: GitHub,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    force: bool = False,
    dry_run: bool = False,
) -> Review:
    """Run ``review pr 7`` from the checkout through ``forge``, posting unless ``dry_run``."""
    monkeypatch.chdir(repo.checkout)
    monkeypatch.setattr(review_cmds, "run_review", functools.partial(run_review, forge=forge))
    exit_code = 0
    capsys.readouterr()
    try:
        review_cmds.review_pr(
            PR,
            dry_run=dry_run,
            forge_name=None,
            spec=None,
            provider=None,
            keep_tree=False,
            force=force,
            dry_run_reason="dry run",
            generated_evidence=None,
        )
    except typer.Exit as exited:
        exit_code = exited.exit_code
    out, err = capsys.readouterr()
    if dry_run:
        return Review({}, err.splitlines(), exit_code)
    assert out, err
    return Review(json.loads(out), err.splitlines(), exit_code)


@pytest.fixture
def bench(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Repo, GitHub, str]:
    """A PR whose head carries ``scripts/job.sh``, a forge, and the ledger path."""
    installed = install(monkeypatch, tmp_path)
    monkeypatch.setattr(orchestrator, "Tester", OneFindingTester)
    monkeypatch.setattr(orchestrator, "fire_review_routine", lambda *_a, **_k: None)
    repo = Repo(tmp_path / "repo", {"README.md": "base\n"})
    head = repo.push_head({"scripts/job.sh": "#!/bin/sh\n. ./.env\ncheck_provider\n"})
    return installed.db_path, repo, GitHub(repo, head), head


def test_a_replay_at_the_same_head_does_not_repost_a_thread_a_maintainer_resolved(
    bench: tuple[Path, Repo, GitHub, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """AC1: PR #389's sequence: posted, answered and resolved, replayed at H: no new thread."""
    db, repo, forge, head = bench

    first = _review(repo, forge, monkeypatch, capsys)

    [root] = forge.roots()
    assert first.payload["cached"] is False
    assert first.payload["repost_skipped"] == []
    [post] = fetch_finding_posts(db, PR)
    forge.answer_and_resolve(root)

    replay = _review(repo, forge, monkeypatch, capsys)

    assert replay.payload["cached"] is True
    assert forge.roots() == [root]
    assert forge.resolved == {root["id"]: MAINTAINER}
    assert replay.payload["review_threads"]["unresolved"] == 0
    assert replay.payload["repost_skipped"] == [
        {
            "role": "tester",
            "file": "scripts/job.sh",
            "line": 2,
            "finding_id": post.finding_id,
            "comment_id": str(root["id"]),
            "thread_id": str(root["id"]),
            "head_sha": head,
        }
    ]
    assert (
        f"repost skipped: tester scripts/job.sh:2 = #{post.finding_id}, "
        f"thread {root['id']} already at {head[:7]}"
    ) in replay.stderr
    assert "review threads: 0 unresolved" in replay.stderr
    [kept] = fetch_finding_posts(db, PR)
    assert (kept.id, kept.comment_id) == (post.id, post.comment_id)
    assert (kept.thread_closed_at_head, kept.thread_closed_by) == (head, MAINTAINER)


def test_a_replay_at_the_same_head_does_not_duplicate_an_open_thread(
    bench: tuple[Path, Repo, GitHub, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """AC2: an unresolved thread at H is not opened a second time by a replay at H."""
    _db, repo, forge, _head = bench

    _review(repo, forge, monkeypatch, capsys)
    [root] = forge.roots()

    replay = _review(repo, forge, monkeypatch, capsys)

    assert replay.payload["cached"] is True
    assert forge.roots() == [root]
    assert replay.payload["review_threads"]["unresolved"] == 1
    assert [entry["comment_id"] for entry in replay.payload["repost_skipped"]] == [str(root["id"])]


def test_a_replay_that_posted_the_threads_records_them_and_the_next_replay_posts_nothing(
    bench: tuple[Path, Repo, GitHub, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """AC12: the first posting run at H is a replay; its root posts hold the next replay back."""
    db, repo, forge, head = bench

    _review(repo, forge, monkeypatch, capsys, dry_run=True)
    assert forge.roots() == []
    forge = GitHub(repo, head)

    first = _review(repo, forge, monkeypatch, capsys)

    assert first.payload["cached"] is True
    [root] = forge.roots()
    assert first.payload["finding_posts"] == 1
    [post] = fetch_finding_posts(db, PR)
    assert (post.head_sha, post.comment_id) == (head, str(root["id"]))
    forge.answer_and_resolve(root)

    second = _review(repo, forge, monkeypatch, capsys)

    assert second.payload["cached"] is True
    assert forge.roots() == [root]
    assert second.payload["finding_posts"] == 0
    assert [entry["comment_id"] for entry in second.payload["repost_skipped"]] == [str(root["id"])]
    assert second.payload["review_threads"]["unresolved"] == 0


def test_a_forced_fresh_run_at_the_same_head_does_not_repost_a_resolved_thread(
    bench: tuple[Path, Repo, GitHub, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """AC6: ``--force`` calls the reviewers again at H; the resolved thread is not reopened."""
    _db, repo, forge, _head = bench

    _review(repo, forge, monkeypatch, capsys)
    [root] = forge.roots()
    forge.answer_and_resolve(root)

    fresh = _review(repo, forge, monkeypatch, capsys, force=True)

    assert fresh.payload["cached"] is False
    assert forge.roots() == [root]
    assert fresh.payload["review_threads"]["unresolved"] == 0
    assert [entry["comment_id"] for entry in fresh.payload["repost_skipped"]] == [str(root["id"])]


def test_a_new_head_whose_code_changed_posts_the_finding_again(
    bench: tuple[Path, Repo, GitHub, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """AC3: a thread at H holds nothing back at a new head H2: the finding is posted there."""
    db, repo, forge, head = bench

    _review(repo, forge, monkeypatch, capsys)
    [root] = forge.roots()
    forge.answer_and_resolve(root)
    new_head = repo.push_head({"scripts/job.sh": "#!/bin/sh\nset -a; . ./.env\ncheck_provider\n"})
    forge._head = new_head

    later = _review(repo, forge, monkeypatch, capsys)

    assert later.payload["cached"] is False
    assert later.payload["head_sha"] == new_head
    assert later.payload["repost_skipped"] == []
    assert len(forge.roots()) == 2
    assert [p.head_sha for p in fetch_finding_posts(db, PR)] == [head, new_head]


def test_a_thread_resolved_by_a_non_maintainer_does_not_hold_the_finding_back(
    bench: tuple[Path, Repo, GitHub, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """AC7: the PR author resolving the thread does not count; the replay at H posts the finding again."""
    db, repo, forge, head = bench

    _review(repo, forge, monkeypatch, capsys)
    [root] = forge.roots()
    [post] = fetch_finding_posts(db, PR)
    forge.answer_and_resolve(root, login=AUTHOR)

    replay = _review(repo, forge, monkeypatch, capsys)

    assert replay.payload["cached"] is True
    assert replay.payload["repost_skipped"] == []
    assert len(forge.roots()) == 2
    assert replay.payload["review_threads"]["unresolved"] == 1
    assert (
        f"repost released: tester scripts/job.sh:2 = #{post.finding_id}, thread {root['id']}: "
        f"thread resolved by {AUTHOR}, neither the bot nor a maintainer"
    ) in replay.stderr
    assert [p.head_sha for p in fetch_finding_posts(db, PR)] == [head, head]


def test_a_third_run_after_a_release_does_not_repost_while_the_new_thread_holds(
    bench: tuple[Path, Repo, GitHub, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """AC11 (D7): a release leaves two roots at H; the maintainer-resolved newer one holds the third run back."""
    db, repo, forge, head = bench

    _review(repo, forge, monkeypatch, capsys)
    [first] = forge.roots()
    forge.answer_and_resolve(first, login=AUTHOR)
    _review(repo, forge, monkeypatch, capsys)
    [_, second] = forge.roots()
    forge.answer_and_resolve(second)

    third = _review(repo, forge, monkeypatch, capsys)

    assert third.payload["cached"] is True
    assert forge.roots() == [first, second]
    assert [entry["comment_id"] for entry in third.payload["repost_skipped"]] == [str(second["id"])]
    assert third.payload["review_threads"]["unresolved"] == 0
    assert [p.head_sha for p in fetch_finding_posts(db, PR)] == [head, head]


def test_an_unreadable_resolver_permission_posts_the_finding_and_names_it(
    bench: tuple[Path, Repo, GitHub, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """AC8: who resolved the thread cannot be checked; the replay at H posts the finding and names why."""
    db, repo, forge, _head = bench

    _review(repo, forge, monkeypatch, capsys)
    [root] = forge.roots()
    [post] = fetch_finding_posts(db, PR)
    forge.answer_and_resolve(root, login=UNREADABLE)

    replay = _review(repo, forge, monkeypatch, capsys)

    assert replay.payload["repost_skipped"] == []
    assert len(forge.roots()) == 2
    assert (
        f"repost released: tester scripts/job.sh:2 = #{post.finding_id}, thread {root['id']}: "
        f"permission of resolver {UNREADABLE} unreadable"
    ) in replay.stderr


def test_an_unreadable_ledger_posts_the_comment_and_names_the_failure(
    bench: tuple[Path, Repo, GitHub, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """AC9 (D4): the repost check cannot read the posts; the comment is posted and the failure named."""
    _db, repo, forge, _head = bench

    _review(repo, forge, monkeypatch, capsys)
    [root] = forge.roots()

    def _locked(*_args: object, **_kwargs: object) -> list[object]:
        raise OperationalError("SELECT finding_posts", {}, Exception("database is locked"))

    monkeypatch.setattr(finding_post_record, "fetch_finding_posts", _locked)
    replay = _review(repo, forge, monkeypatch, capsys)

    assert replay.payload["cached"] is True
    assert replay.payload["repost_skipped"] == []
    assert forge.roots()[0] == root
    assert len(forge.roots()) == 2
    assert "repost check unreadable for tester: OperationalError" in replay.stderr
