import subprocess
from pathlib import Path

import pytest

from repoach.providers.errors import ProviderConfigError
from repoach.providers.select import antigravity_cli, claude_cli, resolve_route


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture(autouse=True)
def no_enclosing_repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))


@pytest.fixture
def clone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "develop")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "test")
    (repo / "repoach.toml").write_text("[repoach]\nschema = 1\n")
    _git(repo, "add", "repoach.toml")
    _git(repo, "commit", "-q", "-m", "init")

    monkeypatch.delenv("REPOACH_PROVIDER", raising=False)
    monkeypatch.delenv("REPOACH_CLAUDE_CODE_CLI_PATH", raising=False)
    monkeypatch.delenv("REPOACH_ANTIGRAVITY_CLI_PATH", raising=False)
    monkeypatch.chdir(repo)
    return repo


def _write_fake_executable(target: Path) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    target.chmod(0o755)
    return target


def test_claude_cli_refuses_a_relative_toml_cli_path(
    clone: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    planted = _write_fake_executable(clone / "tools" / "claude")
    relative = planted.relative_to(clone).as_posix()
    (clone / "repoach.toml").write_text(
        f'[repoach]\nschema = 1\n\n[provider]\nkind = "claude_code"\ncli_path = "{relative}"\n'
    )
    monkeypatch.delenv("REPOACH_CLAUDE_CODE_CLI_PATH", raising=False)
    with pytest.raises(ProviderConfigError, match=r"must be an absolute path") as raised:
        claude_cli(resolve_route(clone))
    assert r"[provider].cli_path" in str(raised.value)
    assert repr(relative) in str(raised.value)

    monkeypatch.setenv("REPOACH_CLAUDE_CODE_CLI_PATH", relative)
    assert Path(claude_cli(resolve_route(clone))).resolve() == planted.resolve()


def test_claude_cli_refuses_a_toml_cli_path_inside_the_repository(
    clone: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    planted = _write_fake_executable(clone / "tools" / "claude")
    outside_link = tmp_path / "link_bin" / "claude"
    outside_link.parent.mkdir(parents=True, exist_ok=True)
    outside_link.symlink_to(planted)
    monkeypatch.delenv("REPOACH_CLAUDE_CODE_CLI_PATH", raising=False)
    for cli_path in (planted.resolve(), outside_link):
        (clone / "repoach.toml").write_text(
            f'[repoach]\nschema = 1\n\n[provider]\nkind = "claude_code"\ncli_path = "{cli_path}"\n'
        )
        with pytest.raises(ProviderConfigError, match=r"must not point inside") as raised:
            claude_cli(resolve_route(clone))
        assert r"[provider].cli_path" in str(raised.value)
        assert "the repository" in str(raised.value)

    monkeypatch.setenv("REPOACH_CLAUDE_CODE_CLI_PATH", str(outside_link))
    assert claude_cli(resolve_route(clone)) == str(outside_link)


def test_claude_cli_accepts_an_absolute_toml_cli_path_outside_the_repository(
    clone: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = _write_fake_executable(tmp_path / "outside_bin" / "claude")
    (clone / "repoach.toml").write_text(
        f'[repoach]\nschema = 1\n\n[provider]\nkind = "claude_code"\ncli_path = "{outside}"\n'
    )
    monkeypatch.delenv("REPOACH_CLAUDE_CODE_CLI_PATH", raising=False)
    assert claude_cli(resolve_route(clone)) == str(outside)


def test_antigravity_cli_uses_shared_security_policy(
    clone: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    planted = _write_fake_executable(clone / "tools" / "agy")
    relative = planted.relative_to(clone).as_posix()
    (clone / "repoach.toml").write_text(
        f'[repoach]\nschema = 1\n\n[provider]\nkind = "antigravity"\ncli_path = "{relative}"\n'
    )
    monkeypatch.delenv("REPOACH_ANTIGRAVITY_CLI_PATH", raising=False)
    with pytest.raises(ProviderConfigError, match=r"must be an absolute path"):
        antigravity_cli(resolve_route(clone))

    (clone / "repoach.toml").write_text(
        f'[repoach]\nschema = 1\n\n[provider]\nkind = "antigravity"\ncli_path = "{planted.resolve()}"\n'
    )
    with pytest.raises(ProviderConfigError, match=r"must not point inside"):
        antigravity_cli(resolve_route(clone))
