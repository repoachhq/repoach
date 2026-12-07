"""SP-UNIVERSAL-FORGE G4 / AC7 — ``select_forge`` picks the forge and its bot.

Each test builds a real git repository under ``tmp_path`` with a real
``origin`` URL; only ``shutil.which`` is faked when a binary must look
absent. Resolution order pinned here: ``--forge`` > ``REPOACH_FORGE`` >
``repoach.toml`` > origin host > ``github``.
"""

from __future__ import annotations

import ast
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest
import structlog
from structlog.testing import capture_logs

import repoach
from repoach.core import config
from repoach.forge import (
    ARCHIVE_MARKER,
    MERGE_ATTEMPTS_MARKER,
    MERGE_IDENTITY_ROLE,
    Comment,
    ForgeError,
    ForgeUnavailableError,
    MergeMethod,
    select_forge,
)
from repoach.forge import select as forge_select
from repoach.forge.github import GitHubForge
from repoach.forge.gitlab import GitLabForge
from repoach.forge.select import infer_forge_from_url, merge_preferences


@pytest.fixture(autouse=True)
def _fresh_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Rebuild the settings singleton around each test so env changes apply."""
    monkeypatch.delenv("REPOACH_FORGE", raising=False)
    monkeypatch.delenv("REPOACH_REVIEW_BOT_LOGIN", raising=False)
    monkeypatch.delenv("REVIEW_BOT_LOGIN", raising=False)
    monkeypatch.delenv("REPOACH_MERGE_ACTOR", raising=False)
    config._settings = None
    yield
    config._settings = None


def _repo(tmp_path: Path, origin: str | None, toml: str | None = None) -> Path:
    """A git repository with ``origin`` set (or none) and an optional ``repoach.toml``."""
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    if origin is not None:
        subprocess.run(["git", "-C", str(root), "remote", "add", "origin", origin], check=True)
    if toml is not None:
        (root / "repoach.toml").write_text(toml)
    return root


def _fake_binaries(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *present: str) -> None:
    """Make exactly ``present`` binaries resolvable through ``shutil.which``."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    found: dict[str, str] = {}
    for name in present:
        path = bindir / name
        path.write_text("")
        found[name] = str(path)

    def which(name: str) -> str | None:
        return found.get(name) or found.get(Path(name).name)

    monkeypatch.setattr("repoach.forge.github.shutil.which", which)
    monkeypatch.setattr("repoach.forge.gitlab.shutil.which", which)


def test_gitlab_scp_url_selects_gitlab(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_binaries(monkeypatch, tmp_path, "gh", "glab")
    root = _repo(tmp_path, "git@gitlab.com:group/project.git")
    assert isinstance(select_forge(cwd=root), GitLabForge)


def test_github_https_url_selects_github(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_binaries(monkeypatch, tmp_path, "gh", "glab")
    root = _repo(tmp_path, "https://github.com/repoachhq/repoach.git")
    assert isinstance(select_forge(cwd=root), GitHubForge)


def test_missing_binary_raises_naming_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_binaries(monkeypatch, tmp_path, "gh")
    root = _repo(tmp_path, "git@gitlab.com:group/project.git")
    with pytest.raises(ForgeUnavailableError) as info:
        select_forge(cwd=root)
    assert info.value.binary == "glab"
    assert "glab" in str(info.value)


def test_flag_overrides_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_binaries(monkeypatch, tmp_path, "gh", "glab")
    root = _repo(tmp_path, "https://github.com/repoachhq/repoach.git")
    assert isinstance(select_forge(override="gitlab", cwd=root), GitLabForge)


def test_env_overrides_toml_and_toml_overrides_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_binaries(monkeypatch, tmp_path, "gh", "glab")
    root = _repo(tmp_path, "https://github.com/o/r.git", '[repoach]\nforge = "gitlab"\n')
    assert isinstance(select_forge(cwd=root), GitLabForge)
    monkeypatch.setenv("REPOACH_FORGE", "github")
    config._settings = None
    assert isinstance(select_forge(cwd=root), GitHubForge)


def test_unknown_host_and_no_origin_default_to_github(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_binaries(monkeypatch, tmp_path, "gh", "glab")
    assert isinstance(
        select_forge(cwd=_repo(tmp_path, "https://git.example.org/o/r.git")), GitHubForge
    )
    other = tmp_path / "other"
    other.mkdir()
    assert isinstance(select_forge(cwd=_repo(other, None)), GitHubForge)


def test_unknown_forge_name_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_binaries(monkeypatch, tmp_path, "gh", "glab")
    with pytest.raises(ForgeError, match="unknown forge"):
        select_forge(override="gitea", cwd=_repo(tmp_path, None))


def test_bot_username_defaults_per_forge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """GitHub trusts ``github-actions[bot]`` by default; GitLab trusts nobody until configured."""
    _fake_binaries(monkeypatch, tmp_path, "gh", "glab")
    root = _repo(tmp_path, "https://github.com/o/r.git")
    assert select_forge(cwd=root).bot_username == "github-actions[bot]"
    assert select_forge(override="gitlab", cwd=root).bot_username == ""


def test_an_explicit_bot_username_overrides_the_configured_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fixture recorder replays under the recording's class word through the constructor."""
    _fake_binaries(monkeypatch, tmp_path, "gh", "glab")
    root = _repo(tmp_path, "https://github.com/o/r.git")
    assert select_forge(cwd=root, bot_username="bot").bot_username == "bot"
    assert select_forge(override="gitlab", cwd=root, bot_username="bot").bot_username == "bot"
    assert select_forge(cwd=root, bot_username=None).bot_username == "github-actions[bot]"


def test_bot_username_from_toml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_binaries(monkeypatch, tmp_path, "gh", "glab")
    root = _repo(
        tmp_path,
        "git@gitlab.com:o/r.git",
        '[repoach]\nmerge_method = "merge"\nremove_source_branch = false\n\n'
        '[review]\nbot_username = "project_1_bot"\n',
    )
    assert select_forge(cwd=root).bot_username == "project_1_bot"
    method, remove_branch = merge_preferences(root)
    assert method is MergeMethod.MERGE and remove_branch is False


def test_explicit_env_bot_login_applies_to_gitlab(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_binaries(monkeypatch, tmp_path, "gh", "glab")
    monkeypatch.setenv("REPOACH_REVIEW_BOT_LOGIN", "token-user")
    config._settings = None
    root = _repo(tmp_path, "git@gitlab.com:o/r.git")
    assert select_forge(cwd=root).bot_username == "token-user"


def test_factory_injects_the_merge_actor_into_the_github_forge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SP-FORGE-MARKER-TRUST G4: ``REPOACH_MERGE_ACTOR`` is resolved here, injected there."""
    _fake_binaries(monkeypatch, tmp_path, "gh", "glab")
    monkeypatch.setenv("REPOACH_MERGE_ACTOR", "repoach-merge[bot]")
    config._settings = None
    root = _repo(tmp_path, "https://github.com/o/r.git")

    forge = select_forge(cwd=root)

    assert isinstance(forge, GitHubForge)
    assert forge.bot_username == "github-actions[bot]"
    assert forge._is_marker_author({"user": {"login": "repoach-merge[bot]"}}, MERGE_ATTEMPTS_MARKER)
    assert not forge._is_marker_author({"user": {"login": "repoach-merge[bot]"}}, ARCHIVE_MARKER)
    assert not forge._is_marker_author({"user": {"login": "stranger"}}, MERGE_ATTEMPTS_MARKER)


def test_merge_username_override_wins_over_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ``merge_username`` argument outranks ``REPOACH_MERGE_ACTOR``, like ``bot_username``."""
    _fake_binaries(monkeypatch, tmp_path, "gh", "glab")
    monkeypatch.setenv("REPOACH_MERGE_ACTOR", "env-merge[bot]")
    config._settings = None
    root = _repo(tmp_path, "https://github.com/o/r.git")

    forge = select_forge(cwd=root, merge_username="flag-merge[bot]")

    assert forge._is_marker_author({"user": {"login": "flag-merge[bot]"}}, MERGE_ATTEMPTS_MARKER)
    assert not forge._is_marker_author({"user": {"login": "env-merge[bot]"}}, MERGE_ATTEMPTS_MARKER)


def test_an_empty_merge_username_override_disables_the_environment_actor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SP-FORGE-MARKER-TRUST D6: ``merge_username=""`` is an override, the env actor loses."""
    _fake_binaries(monkeypatch, tmp_path, "gh", "glab")
    monkeypatch.setenv("REPOACH_MERGE_ACTOR", "env-merge[bot]")
    config._settings = None
    root = _repo(tmp_path, "https://github.com/o/r.git")

    forge = select_forge(cwd=root, merge_username="")

    assert isinstance(forge, GitHubForge)
    assert forge._role_logins[MERGE_IDENTITY_ROLE] == ""
    assert not forge._is_marker_author({"user": {"login": "env-merge[bot]"}}, MERGE_ATTEMPTS_MARKER)


def test_production_code_builds_forges_only_through_select_forge() -> None:
    """SP-FORGE-MARKER-TRUST D5: constructors default to no login, so only the factory calls them."""
    package = Path(repoach.__file__).parent
    callers: set[str] = set()
    for source in package.rglob("*.py"):
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Name):
                called = func.id
            elif isinstance(func, ast.Attribute):
                called = func.attr
            else:
                continue
            if called in {"GitHubForge", "GitLabForge"}:
                callers.add(source.relative_to(package).as_posix())

    assert callers == {"forge/select.py"}


def test_factory_drops_the_merge_actor_for_the_gitlab_forge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SP-FORGE-MARKER-TRUST G2: ``REPOACH_MERGE_ACTOR`` never reaches GitLab, and says so."""
    _fake_binaries(monkeypatch, tmp_path, "gh", "glab")
    monkeypatch.setenv("REPOACH_MERGE_ACTOR", "repoach-merge")
    monkeypatch.setenv("REPOACH_REVIEW_BOT_LOGIN", "token-user")
    monkeypatch.setattr(forge_select, "_log", structlog.get_logger("forge.select.test"))
    config._settings = None
    root = _repo(tmp_path, "git@gitlab.com:o/r.git")

    with capture_logs() as logs:
        forge = select_forge(cwd=root)

    assert isinstance(forge, GitLabForge)
    assert forge._role_logins[MERGE_IDENTITY_ROLE] == ""
    note = Comment(id=1, author="repoach-merge")
    assert not forge._is_marker_author(note, MERGE_ATTEMPTS_MARKER)
    [dropped] = [entry for entry in logs if entry["event"] == "forge.merge_actor_dropped"]
    assert dropped["log_level"] == "warning"
    assert dropped["setting"] == "REPOACH_MERGE_ACTOR"


def test_gitlab_forge_without_a_merge_actor_logs_no_drop_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SP-FORGE-MARKER-TRUST G2: with no ``REPOACH_MERGE_ACTOR`` there is no drop to report."""
    _fake_binaries(monkeypatch, tmp_path, "gh", "glab")
    monkeypatch.delenv("REPOACH_MERGE_ACTOR", raising=False)
    monkeypatch.setenv("REPOACH_REVIEW_BOT_LOGIN", "token-user")
    monkeypatch.setattr(forge_select, "_log", structlog.get_logger("forge.select.test"))
    config._settings = None
    root = _repo(tmp_path, "git@gitlab.com:o/r.git")

    with capture_logs() as logs:
        forge = select_forge(cwd=root)

    assert isinstance(forge, GitLabForge)
    assert forge._role_logins[MERGE_IDENTITY_ROLE] == ""
    assert not [entry for entry in logs if entry["event"] == "forge.merge_actor_dropped"]


def test_an_explicit_merge_username_override_reaches_the_gitlab_forge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SP-FORGE-MARKER-TRUST G2: the caller's ``merge_username`` gives GitLab its identity."""
    _fake_binaries(monkeypatch, tmp_path, "gh", "glab")
    monkeypatch.setenv("REPOACH_MERGE_ACTOR", "env-merge")
    monkeypatch.setenv("REPOACH_REVIEW_BOT_LOGIN", "token-user")
    monkeypatch.setattr(forge_select, "_log", structlog.get_logger("forge.select.test"))
    config._settings = None
    root = _repo(tmp_path, "git@gitlab.com:o/r.git")

    with capture_logs() as logs:
        forge = select_forge(cwd=root, merge_username="gitlab-merge")

    assert isinstance(forge, GitLabForge)
    note = Comment(id=1, author="gitlab-merge")
    assert forge._is_marker_author(note, MERGE_ATTEMPTS_MARKER)
    assert not forge._is_marker_author(note, ARCHIVE_MARKER)
    assert not forge._is_marker_author(Comment(id=2, author="env-merge"), MERGE_ATTEMPTS_MARKER)
    assert not [entry for entry in logs if entry["event"] == "forge.merge_actor_dropped"]


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("git@gitlab.com:group/project.git", "gitlab"),
        ("https://gitlab.com/group/project.git", "gitlab"),
        ("ssh://git@gitlab.example.com:2222/o/r.git", "gitlab"),
        ("https://github.com/repoachhq/repoach.git", "github"),
        ("git@github.com:repoachhq/repoach.git", "github"),
        ("https://mygitlabmirror.example.com/o/r.git", None),
        ("", None),
    ],
)
def test_infer_forge_from_url(url: str, expected: str | None) -> None:
    assert infer_forge_from_url(url) == expected
