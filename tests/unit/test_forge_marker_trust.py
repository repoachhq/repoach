"""SP-FORGE-MARKER-TRUST — protocol-level marker trust mapping, injected logins.

The mapping from marker to extra trusted role lives in
:mod:`repoach.forge.protocol` (:data:`~repoach.forge.protocol.MARKER_TRUST_ROLES`);
each forge holds one login per role, injected at construction, and both
adapters answer "may this author carry this marker" through
:func:`~repoach.forge.protocol.marker_author` — the GitHub adapter on raw
payloads, the GitLab one on :class:`~repoach.forge.protocol.Comment`
models (parity pinned in ``test_forge_marked_comments.py``).
"""

from __future__ import annotations

from typing import cast

import pytest

from repoach.forge import ARCHIVE_MARKER, MERGE_ATTEMPTS_MARKER
from repoach.forge.github import GitHubForge
from repoach.forge.protocol import (
    MARKER_TRUST_ROLES,
    MERGE_IDENTITY_ROLE,
    marker_author,
    marker_trust_logins,
)

BOT = "repoach-bot"
MERGE = "repoach-merge[bot]"
STRANGER = "pr-author"
ROLES = {MERGE_IDENTITY_ROLE: MERGE}


def test_only_the_merge_attempts_marker_maps_an_extra_role() -> None:
    """D1: the mapping names the merge-attempts marker and nothing else."""
    assert MARKER_TRUST_ROLES == {MERGE_ATTEMPTS_MARKER: MERGE_IDENTITY_ROLE}
    assert ARCHIVE_MARKER not in MARKER_TRUST_ROLES


def test_marker_trust_roles_is_read_only() -> None:
    """No importer can widen trust by assigning into the mapping."""
    mapping = cast("dict[str, str]", MARKER_TRUST_ROLES)
    with pytest.raises(TypeError):
        mapping[ARCHIVE_MARKER] = MERGE_IDENTITY_ROLE
    assert ARCHIVE_MARKER not in MARKER_TRUST_ROLES


def test_marker_trust_logins_admits_the_bot_for_every_marker() -> None:
    """The bot identity may carry every marker, mapped or not."""
    for marker in (MERGE_ATTEMPTS_MARKER, ARCHIVE_MARKER, "<!-- other -->"):
        assert marker_trust_logins(BOT, marker, ROLES) >= {BOT}


def test_role_login_is_admitted_for_the_mapped_marker_only() -> None:
    """D1: the merge identity is admitted for the merge-attempts marker, never for another."""
    assert marker_trust_logins(BOT, MERGE_ATTEMPTS_MARKER, ROLES) == {BOT, MERGE}
    assert marker_trust_logins(BOT, ARCHIVE_MARKER, ROLES) == {BOT}
    assert marker_trust_logins(BOT, "<!-- other -->", ROLES) == {BOT}


def test_marker_trust_logins_fails_closed_on_empty_logins() -> None:
    """D3: an empty bot login admits nobody; an empty role login adds nobody."""
    assert marker_trust_logins("", MERGE_ATTEMPTS_MARKER, ROLES) == frozenset()
    assert marker_trust_logins(BOT, MERGE_ATTEMPTS_MARKER, {}) == {BOT}
    assert marker_trust_logins(BOT, MERGE_ATTEMPTS_MARKER, {MERGE_IDENTITY_ROLE: ""}) == {BOT}
    assert marker_trust_logins("", MERGE_ATTEMPTS_MARKER, {}) == frozenset()


def test_marker_author_never_matches_an_empty_author() -> None:
    """D3: a missing/empty author and a stranger never match, whatever the mapping."""
    assert not marker_author(BOT, "", MERGE_ATTEMPTS_MARKER, ROLES)
    assert not marker_author("", "", ARCHIVE_MARKER, ROLES)
    assert not marker_author(BOT, STRANGER, MERGE_ATTEMPTS_MARKER, ROLES)
    assert marker_author(BOT, MERGE, MERGE_ATTEMPTS_MARKER, ROLES)
    assert not marker_author(BOT, MERGE, ARCHIVE_MARKER, ROLES)
    assert marker_author(BOT, BOT, ARCHIVE_MARKER, ROLES)


def test_github_forge_answers_marker_trust_from_the_injected_logins() -> None:
    """D2/D3: ``GitHubForge._is_marker_author`` reads only the constructor-injected logins."""
    forge = GitHubForge(gh_path="/nonexistent/gh", bot_login=BOT, merge_login=MERGE)
    merge_comment = {"user": {"login": MERGE}}
    bot_comment = {"user": {"login": BOT}}

    assert forge._is_marker_author(merge_comment, MERGE_ATTEMPTS_MARKER)
    assert not forge._is_marker_author(merge_comment, ARCHIVE_MARKER)
    assert forge._is_marker_author(bot_comment, ARCHIVE_MARKER)
    assert forge._is_marker_author(bot_comment, MERGE_ATTEMPTS_MARKER)
    assert not forge._is_marker_author({"user": None}, MERGE_ATTEMPTS_MARKER)
    assert not forge._is_marker_author({"user": {"login": STRANGER}}, MERGE_ATTEMPTS_MARKER)

    empty_merge = GitHubForge(gh_path="/nonexistent/gh", bot_login=BOT, merge_login="")
    assert not empty_merge._is_marker_author(merge_comment, MERGE_ATTEMPTS_MARKER)
    assert empty_merge._is_marker_author(bot_comment, MERGE_ATTEMPTS_MARKER)
