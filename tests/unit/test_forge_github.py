"""Unit tests for SP-EVIDENCE-SENTINEL-AUTHOR — archive markers gated by author.

``GitHubForge._find_archive_comment`` / ``fetch_archive_comment_with_status``
used to return the FIRST comment bearing ``ARCHIVE_MARKER`` with no
check on who posted it — so any PR commenter could forge the sticky
review archive downstream surfaces read (audit 2026-07-13 finding M6).

These tests drive the real ``GitHubForge`` methods (INTEGRATION-style: only
the ``gh api`` subprocess call is faked, via a truthful boundary fake
for ``_run``) over a comment list carrying a non-bot-authored comment
bearing the marker FIRST and a bot-authored marker comment SECOND, and
pin that the forged one is ignored while the bot-authored one is
returned.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

import repoach.core.config as config
from repoach.forge import ARCHIVE_MARKER
from repoach.forge.github import ArchiveFetch, GhResult, GitHubForge, flatten_paginated_pages
from repoach.forge.protocol import MERGE_ATTEMPTS_MARKER

_MARKER = ARCHIVE_MARKER
_BOT_LOGIN = "repoach-review-bot"
_FORGER_LOGIN = "pr-author"


class _CannedGitHubForge(GitHubForge):
    """``GitHubForge`` whose ``_run`` returns a single canned :class:`GhResult`."""

    def __init__(
        self, canned: GhResult, *, bot_login: str = _BOT_LOGIN, merge_login: str = ""
    ) -> None:
        super().__init__(bot_login=bot_login, merge_login=merge_login)
        self._canned = canned

    def _run(self, args: list[str]) -> GhResult:
        return self._canned


def _comments_result(comments: list[dict[str, object]]) -> GhResult:
    """Build a canned ``GhResult`` shaped like a ``--paginate --slurp`` reply.

    A single-page response ``--slurp``s to a one-element outer array of
    page arrays, so *comments* is wrapped once here rather than emitted
    as a bare list.
    """
    return GhResult(returncode=0, stdout=json.dumps([comments]), stderr="", argv=["gh"])


def _forged_then_bot_archive_comments() -> list[dict[str, object]]:
    forged_body = f"{_MARKER}\n### forged archive\nfake verdict"
    bot_body = f'{_MARKER}\n### archive\n```json\n{{"final_verdict": "APPROVE"}}\n```'
    return [
        {"id": 1, "body": forged_body, "user": {"login": _FORGER_LOGIN}},
        {"id": 2, "body": bot_body, "user": {"login": _BOT_LOGIN}},
    ]


def test_forged_archive_comment_ignored() -> None:
    """A forged marker comment (posted first) is ignored; the bot-authored one wins.

    Discriminating regression for audit finding M6: pre-fix code
    returned the FIRST marker-bearing comment regardless of author, so
    this test fails on that code (the forged comment id 1 / body would
    be returned instead).
    """
    cli = _CannedGitHubForge(
        _comments_result(_forged_then_bot_archive_comments()),
        bot_login=_BOT_LOGIN,
    )

    assert cli._find_archive_comment(42) == 2

    fetch = cli._fetch_archive_comment_with_status(42)
    assert fetch.api_error is None
    assert fetch.body is not None
    assert "APPROVE" in fetch.body
    assert "forged" not in fetch.body


def test_only_forged_comment_present_yields_no_archive() -> None:
    cli = _CannedGitHubForge(
        _comments_result([{"id": 1, "body": f"{_MARKER}\nfake", "user": {"login": _FORGER_LOGIN}}]),
        bot_login=_BOT_LOGIN,
    )

    assert cli._find_archive_comment(42) is None
    assert cli._fetch_archive_comment_with_status(42) == ArchiveFetch(body=None, api_error=None)


def test_missing_author_on_marker_comment_is_ignored() -> None:
    cli = _CannedGitHubForge(
        _comments_result([{"id": 1, "body": _MARKER}]),
        bot_login=_BOT_LOGIN,
    )

    assert cli._find_archive_comment(42) is None
    assert cli._fetch_archive_comment_with_status(42) == ArchiveFetch(body=None, api_error=None)


def test_missing_bot_identity_fails_closed() -> None:
    """An empty/unresolvable bot identity never widens trust, even for a genuine post."""
    cli = _CannedGitHubForge(
        _comments_result([{"id": 1, "body": _MARKER, "user": {"login": _BOT_LOGIN}}]),
        bot_login="",
    )

    assert cli._find_archive_comment(42) is None
    assert cli._fetch_archive_comment_with_status(42) == ArchiveFetch(body=None, api_error=None)


def test_constructor_reads_no_global_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """SP-FORGE-MARKER-TRUST G3: the adapter takes both logins from the caller only.

    ``REPOACH_REVIEW_BOT_LOGIN`` / ``REPOACH_MERGE_ACTOR`` in the
    environment must not reach a forge built with explicit logins, and
    building the forge must not call ``get_settings`` at all.
    """

    def _boom() -> None:
        raise AssertionError("GitHubForge.__init__ must not read global settings")

    monkeypatch.setenv("REPOACH_REVIEW_BOT_LOGIN", "env-bot")
    monkeypatch.setenv("REPOACH_MERGE_ACTOR", "env-merge[bot]")
    monkeypatch.setattr("repoach.forge.github.get_settings", _boom)
    cli = _CannedGitHubForge(
        _comments_result(
            [
                {"id": 7, "body": _MARKER, "user": {"login": _BOT_LOGIN}},
                {"id": 8, "body": _MARKER, "user": {"login": "env-bot"}},
                {
                    "id": 9,
                    "body": f"{MERGE_ATTEMPTS_MARKER}\nx",
                    "user": {"login": "env-merge[bot]"},
                },
            ]
        )
    )

    assert cli._find_archive_comment(42) == 7
    assert [c["id"] for c in cli._marked_raw(42, _MARKER)[0]] == [7]
    assert cli._marked_raw(42, MERGE_ATTEMPTS_MARKER)[0] == []


class _PagedUpsertGhCli(GitHubForge):
    """``GitHubForge`` returning *get_result* for reads, recording every write argv.

    Lets a test drive :meth:`GitHubForge._upsert_archive_comment` (which reads
    via :meth:`GitHubForge._find_archive_comment` before deciding POST vs
    PATCH) while observing which write verb it picked, without a real
    ``gh`` subprocess.
    """

    def __init__(self, get_result: GhResult, *, bot_login: str) -> None:
        super().__init__(bot_login=bot_login)
        self._get_result = get_result
        self.write_calls: list[list[str]] = []
        self.write_inputs: list[str | None] = []

    def _run(self, args: list[str], *, input_data: str | None = None) -> GhResult:
        if "--method" in args:
            self.write_calls.append(args)
            self.write_inputs.append(input_data)
            return GhResult(returncode=0, stdout=json.dumps({"id": 999}), stderr="", argv=args)
        return self._get_result


def _two_page_archive_payload() -> tuple[list[dict[str, object]], list[dict[str, object]], str]:
    """A realistic two-page ``--paginate --slurp`` archive-comments payload.

    The archive marker sits on page 2 (AC2's discriminating shape) —
    pre-fix code that ``json.loads``\\ s the slurped array-of-arrays
    directly walks a list of *pages*, not comments, so it never sees a
    ``dict`` and never finds the marker.
    """
    marker_body = f'{_MARKER}\n### archive\n```json\n{{"final_verdict": "APPROVE"}}\n```'
    page1 = [{"id": 101, "body": "first page discussion", "user": {"login": "someone"}}]
    page2 = [{"id": 202, "body": marker_body, "user": {"login": _BOT_LOGIN}}]
    return page1, page2, marker_body


def test_paginated_array_endpoints_parse_all_pages() -> None:
    """AC1 + AC2: the flatten helper, and every caller built on it, merge every page.

    Reverting the ``forge/github.py`` (formerly ``gh_client.py``) change (back to a bare
    ``json.loads(res.stdout)`` with no flatten) makes this fail: with a
    genuine two-page ``--slurp`` payload the pre-fix code parses the
    JSON successfully (it is well-formed) but treats each *page* as a
    top-level entry instead of flattening — ``list_review_comments``
    returns the two page-lists unmerged, and
    ``find_archive_comment`` / ``fetch_archive_comment_with_status``
    never see a comment ``dict`` to match the marker against, so the
    page-2 archive is never found.
    """
    page1_root = [{"id": 1, "body": "a"}]
    page2_root = [{"id": 2, "body": "b"}]
    assert flatten_paginated_pages([page1_root, page2_root]) == page1_root + page2_root
    assert flatten_paginated_pages([[], []]) == []
    assert flatten_paginated_pages([]) == []

    page1, page2, marker_body = _two_page_archive_payload()
    slurped_stdout = json.dumps([page1, page2])
    canned = GhResult(returncode=0, stdout=slurped_stdout, stderr="", argv=["gh"])

    cli = _CannedGitHubForge(canned, bot_login=_BOT_LOGIN)
    assert cli._list_review_comments(42) == page1 + page2
    assert cli._find_archive_comment(42) == 202

    fetch = cli._fetch_archive_comment_with_status(42)
    assert fetch.api_error is None
    assert fetch.body == marker_body

    upserter = _PagedUpsertGhCli(canned, bot_login=_BOT_LOGIN)
    upserter._upsert_archive_comment(42, body=marker_body)
    assert len(upserter.write_calls) == 1, "expected exactly one write call, not a duplicate POST"
    method_index = upserter.write_calls[0].index("--method")
    assert upserter.write_calls[0][method_index + 1] == "PATCH", (
        "the existing archive comment (found on page 2) must be PATCHed, "
        "never re-POSTed as a duplicate"
    )


def test_malformed_paginated_output_surfaces_loudly() -> None:
    """AC1 + AC2: a genuine parse failure is loud, not a silent empty/None.

    Covers both the helper directly (non-JSON-array-of-arrays shapes)
    and every caller, asserting each logs its own structured warning
    and fails closed rather than returning as if the PR simply had no
    comments.
    """
    with pytest.raises(ValueError):
        flatten_paginated_pages({"not": "a list of pages"})
    with pytest.raises(ValueError):
        flatten_paginated_pages([{"a": "page must be a list, not a dict"}])

    malformed = GhResult(returncode=0, stdout="[][]", stderr="", argv=["gh"])

    fake_log = MagicMock()
    with patch("repoach.forge.github._log", fake_log):
        cli = _CannedGitHubForge(malformed, bot_login=_BOT_LOGIN)
        assert cli._list_review_comments(42) == []
        assert cli._find_archive_comment(42) is None
        fetch = cli._fetch_archive_comment_with_status(42)
        assert fetch.body is None
        assert fetch.api_error is not None
        assert "decode" in fetch.api_error.lower()

    events = [call.args[0] for call in fake_log.warning.call_args_list]
    assert "gh_client.review_comments_decode_failed" in events
    assert "gh_client.find_archive_decode_failed" in events
    assert "gh_client.archive_body_decode_failed" in events


def test_deprecated_gh_client_path_forwards_to_forge_github() -> None:
    """The one-release shim ``repoach.review.gh_client`` still resolves ``GhCli``."""
    from repoach.forge.github import GitHubForge
    from repoach.review import gh_client

    assert gh_client.GhCli is GitHubForge
    assert gh_client.flatten_paginated_pages is flatten_paginated_pages


def test_find_marked_comment_ignores_forged_and_raises_on_api_failure() -> None:
    """Protocol layer: the forged marker is skipped; an API failure raises, never ``None``."""
    from repoach.forge import ForgeError

    cli = _CannedGitHubForge(
        _comments_result(_forged_then_bot_archive_comments()),
        bot_login=_BOT_LOGIN,
    )
    found = cli.find_marked_comment(42, _MARKER)
    assert found is not None
    assert found.id == 2
    assert found.author == _BOT_LOGIN

    failing = _CannedGitHubForge(
        GhResult(returncode=1, stdout="", stderr="HTTP 502", argv=["gh"]),
        bot_login=_BOT_LOGIN,
    )
    with pytest.raises(ForgeError):
        failing.find_marked_comment(42, _MARKER)


@pytest.mark.parametrize("existing", [False, True])
def test_a_large_archive_body_goes_on_stdin_not_in_argv(existing: bool) -> None:
    """A 200 KB archive is sent as JSON on stdin: no argument nears the 128 KiB kernel limit."""
    body = f"{_MARKER}\n" + "x" * 200_000
    page = [{"id": 202, "body": body, "user": {"login": _BOT_LOGIN}}] if existing else []
    canned = GhResult(returncode=0, stdout=json.dumps([page]), stderr="", argv=["gh"])
    upserter = _PagedUpsertGhCli(canned, bot_login=_BOT_LOGIN)

    upserter._upsert_archive_comment(42, body=body)

    [argv] = upserter.write_calls
    assert max(len(arg) for arg in argv) < 1_000
    assert argv[-2:] == ["--input", "-"]
    assert argv[argv.index("--method") + 1] == ("PATCH" if existing else "POST")
    assert json.loads(upserter.write_inputs[0] or "") == {"body": body}


_MERGE_LOGIN = "repoach-merge[bot]"


class _TwoIdentityGitHubForge(GitHubForge):
    """``GitHubForge`` with a merge identity whose ``_run`` returns one canned page."""

    def __init__(self, canned: GhResult, *, bot_login: str, merge_login: str) -> None:
        super().__init__(bot_login=bot_login, merge_login=merge_login)
        self._canned = canned

    def _run(self, args: list[str], *, input_data: str | None = None) -> GhResult:
        return self._canned


def _two_identity_comments() -> list[dict[str, object]]:
    return [
        {"id": 3, "body": f"{MERGE_ATTEMPTS_MARKER}\nstranger", "user": {"login": _FORGER_LOGIN}},
        {"id": 5, "body": f"{MERGE_ATTEMPTS_MARKER}\nmerge", "user": {"login": _MERGE_LOGIN}},
        {"id": 4, "body": f"{MERGE_ATTEMPTS_MARKER}\nbot", "user": {"login": _BOT_LOGIN}},
        {"id": 6, "body": f"{_MARKER}\nmerge archive", "user": {"login": _MERGE_LOGIN}},
        {"id": 7, "body": f"{_MARKER}\nbot archive", "user": {"login": _BOT_LOGIN}},
    ]


def test_merge_attempts_marker_trusts_the_merge_identity_only() -> None:
    """SP-RELEASE-PR-CI-RUNS-FOR-THE-BOT-ACTOR T6 (a), D9.

    The merge-attempts marker trusts the review bot and the configured
    merge identity, oldest first; the archive marker trusts the review
    bot alone; an empty merge identity trusts nobody new.
    """
    canned = _comments_result(_two_identity_comments())
    forge = _TwoIdentityGitHubForge(canned, bot_login=_BOT_LOGIN, merge_login=_MERGE_LOGIN)

    found, error = forge._marked_raw(42, MERGE_ATTEMPTS_MARKER)
    assert error is None
    assert [c["id"] for c in found] == [4, 5]
    attempts = forge.find_marked_comment(42, MERGE_ATTEMPTS_MARKER)
    assert attempts is not None and attempts.id == 4
    archive, _ = forge._marked_raw(42, _MARKER)
    assert [c["id"] for c in archive] == [7]
    assert forge._find_archive_comment(42) == 7

    unset = _TwoIdentityGitHubForge(canned, bot_login=_BOT_LOGIN, merge_login="")
    assert [c["id"] for c in unset._marked_raw(42, MERGE_ATTEMPTS_MARKER)[0]] == [4]


def test_merge_attempts_marker_ignores_comments_without_author() -> None:
    """SP-RELEASE-PR-CI-RUNS-FOR-THE-BOT-ACTOR D9, fail-closed path.

    A marker comment whose ``user`` is missing, null or has no login is
    never trusted; with an empty review-bot login nobody is trusted for
    any marker, a set merge identity included (SP-FORGE-MARKER-TRUST D1).
    """
    comments: list[dict[str, object]] = [
        {"id": 8, "body": f"{MERGE_ATTEMPTS_MARKER}\nno user"},
        {"id": 9, "body": f"{MERGE_ATTEMPTS_MARKER}\nnull user", "user": None},
        {"id": 10, "body": f"{MERGE_ATTEMPTS_MARKER}\nnull login", "user": {"login": None}},
        {"id": 11, "body": f"{MERGE_ATTEMPTS_MARKER}\nbot", "user": {"login": _BOT_LOGIN}},
        {"id": 12, "body": f"{MERGE_ATTEMPTS_MARKER}\nmerge", "user": {"login": _MERGE_LOGIN}},
        {"id": 13, "body": f"{_MARKER}\nmerge archive", "user": {"login": _MERGE_LOGIN}},
        {"id": 14, "body": f"{_MARKER}\nno user archive", "user": None},
    ]
    canned = _comments_result(comments)

    both = _TwoIdentityGitHubForge(canned, bot_login=_BOT_LOGIN, merge_login=_MERGE_LOGIN)
    assert [c["id"] for c in both._marked_raw(42, MERGE_ATTEMPTS_MARKER)[0]] == [11, 12]
    assert both._marked_raw(42, _MARKER)[0] == []

    no_bot = _TwoIdentityGitHubForge(canned, bot_login="", merge_login=_MERGE_LOGIN)
    found, error = no_bot._marked_raw(42, MERGE_ATTEMPTS_MARKER)
    assert error is None
    assert found == []
    assert no_bot._marked_raw(42, _MARKER)[0] == []
    assert no_bot._find_archive_comment(42) is None


class _RecordingTwoIdentityGitHubForge(_TwoIdentityGitHubForge):
    """Two-identity forge on an open PR that records each write and answers a PATCH with its id."""

    def __init__(self, canned: GhResult, *, bot_login: str, merge_login: str) -> None:
        super().__init__(canned, bot_login=bot_login, merge_login=merge_login)
        self.writes: list[tuple[str, str]] = []

    def _run(self, args: list[str], *, input_data: str | None = None) -> GhResult:
        if args[:2] == ["pr", "view"]:
            return GhResult(returncode=0, stdout='{"state": "OPEN"}', stderr="", argv=args)
        if "--method" not in args:
            return self._canned
        method = args[args.index("--method") + 1]
        endpoint = args[args.index("--method") + 2]
        self.writes.append((method, endpoint))
        written_id = int(endpoint.rsplit("/", 1)[-1]) if method == "PATCH" else 999
        return GhResult(returncode=0, stdout=json.dumps({"id": written_id}), stderr="", argv=args)


@pytest.mark.parametrize(
    ("bot_id", "merge_id"),
    [(4, 5), (5, 4)],
    ids=["bot-oldest", "merge-identity-oldest"],
)
def test_upsert_attempt_keeps_oldest_when_bot_and_merge_identity_both_commented(
    bot_id: int, merge_id: int
) -> None:
    """SP-RELEASE-PR-CI-RUNS-FOR-THE-BOT-ACTOR D9: keep the oldest, delete the rest.

    The review bot and the merge identity each left a merge-attempts
    comment; the upsert PATCHes the oldest whoever wrote it, deletes the
    other, and never touches a stranger's comment bearing the marker.
    """
    comments: list[dict[str, object]] = [
        {"id": 3, "body": f"{MERGE_ATTEMPTS_MARKER}\nstranger", "user": {"login": _FORGER_LOGIN}},
        {"id": merge_id, "body": f"{MERGE_ATTEMPTS_MARKER}\nm", "user": {"login": _MERGE_LOGIN}},
        {"id": bot_id, "body": f"{MERGE_ATTEMPTS_MARKER}\nb", "user": {"login": _BOT_LOGIN}},
    ]
    forge = _RecordingTwoIdentityGitHubForge(
        _comments_result(comments), bot_login=_BOT_LOGIN, merge_login=_MERGE_LOGIN
    )

    kept = forge.upsert_marked_comment(42, MERGE_ATTEMPTS_MARKER, "attempts")

    assert kept.id == 4
    assert forge.writes == [
        ("PATCH", "repos/:owner/:repo/issues/comments/4"),
        ("DELETE", "repos/:owner/:repo/issues/comments/5"),
    ]


def test_merge_login_is_injected_not_read_from_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SP-FORGE-MARKER-TRUST G3: an unset ``merge_login`` trusts nobody new.

    ``REPOACH_MERGE_ACTOR`` in the environment is the factory's business
    (:func:`~repoach.forge.select.select_forge`); the adapter built
    without a merge login ignores it entirely, and the injected one is
    trusted for the merge-attempts marker only.
    """
    monkeypatch.setenv("REPOACH_MERGE_ACTOR", _MERGE_LOGIN)
    monkeypatch.setattr(config, "_settings", config.Settings(_env_file=None))
    canned = _comments_result(_two_identity_comments())

    forge = _CannedGitHubForge(canned, merge_login="")

    assert [c["id"] for c in forge._marked_raw(42, MERGE_ATTEMPTS_MARKER)[0]] == [4]
    assert [c["id"] for c in forge._marked_raw(42, _MARKER)[0]] == [7]

    injected = _CannedGitHubForge(canned, merge_login=_MERGE_LOGIN)
    assert [c["id"] for c in injected._marked_raw(42, MERGE_ATTEMPTS_MARKER)[0]] == [4, 5]
    assert [c["id"] for c in injected._marked_raw(42, _MARKER)[0]] == [7]
