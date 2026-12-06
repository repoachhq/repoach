"""``doctor --gates`` names the install command when ``node_modules`` is absent.

Measured 2026-10-20 on Yoob: with ``frontend/node_modules`` absent,
``doctor --gates`` reported ``tsc`` / ``eslint`` "missing" and said
nothing about installing them. The hint is read from the lockfile.
"""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Collection
from pathlib import Path

import pytest
from typer.testing import CliRunner

from repoach.cli.main import app
from repoach.gates.languages import Language
from repoach.gates.typescript import install_command
from repoach.gates.verifiers import missing_toolchain_install_hints, node_install_hint


@pytest.mark.parametrize(
    ("lockfile", "expected"),
    [
        ("pnpm-lock.yaml", "pnpm install --frozen-lockfile"),
        ("package-lock.json", "npm ci"),
        (None, "npm install"),
    ],
)
def test_install_command_follows_the_lockfile(
    tmp_path: Path, lockfile: str | None, expected: str
) -> None:
    (tmp_path / "package.json").write_text("{}")
    if lockfile is not None:
        (tmp_path / lockfile).write_text("")
    assert install_command(tmp_path) == expected


def test_hint_names_the_subdirectory_and_disappears_once_installed(tmp_path: Path) -> None:
    frontend = tmp_path / "frontend"
    frontend.mkdir()
    (frontend / "package.json").write_text("{}")
    (frontend / "package-lock.json").write_text("{}")
    assert node_install_hint(tmp_path) == "cd frontend && npm ci"
    (frontend / "node_modules").mkdir()
    assert node_install_hint(tmp_path) is None


def test_doctor_gates_prints_one_install_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    (root / "frontend").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "develop"], cwd=root, check=True)
    (root / "repoach.toml").write_text('[project]\nlanguages = ["typescript"]\n')
    (root / "frontend" / "package.json").write_text("{}")
    (root / "frontend" / "pnpm-lock.yaml").write_text("")
    monkeypatch.chdir(root)
    only_git = tmp_path / "only-git"
    only_git.mkdir()
    git = shutil.which("git")
    assert git is not None
    (only_git / "git").symlink_to(git)
    monkeypatch.setenv("PATH", str(only_git))

    result = CliRunner().invoke(app, ["doctor", "--gates"])

    assert result.exit_code == 0, result.output
    hints = [line for line in result.output.splitlines() if line.startswith("node_install=")]
    assert hints == [
        "node_install=node_modules absent -- run: cd frontend && pnpm install --frozen-lockfile"
    ]


def test_missing_toolchain_install_hints_pins_every_language_family(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))
    expected = {
        Language.PYTHON: (
            ("ruff", "python -m pip install ruff"),
            ("pytest", "python -m pip install pytest"),
        ),
        Language.GO: (("go", "https://go.dev/doc/install"),),
        Language.RUST: (("cargo", "https://rustup.rs/"),),
        Language.VERILOG: (("verilator", "https://verilator.org/guide/latest/install.html"),),
        Language.C: (("gcc", "https://gcc.gnu.org/install/"),),
        Language.SHELL: (
            ("bash", "https://www.gnu.org/software/bash/"),
            ("shellcheck", "https://github.com/koalaman/shellcheck#installing"),
        ),
    }
    for language, pairs in expected.items():
        assert missing_toolchain_install_hints(language) == pairs
    for language in (Language.TYPESCRIPT, Language.JAVASCRIPT, Language.YAML, Language.MARKDOWN):
        assert missing_toolchain_install_hints(language) == ()


def _doctor_with_tools(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    languages: str,
    installed: Collection[str] = (),
) -> list[str]:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "repoach.toml").write_text(f"[project]\nlanguages = [{languages}]\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    git = shutil.which("git")
    assert git is not None
    for name in ("git", *installed):
        (bin_dir / name).symlink_to(git)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", str(bin_dir))

    result = CliRunner().invoke(app, ["doctor", "--gates"])
    assert result.exit_code == 0, result.output
    return result.output.splitlines()


@pytest.mark.parametrize("installed", [set(), {"ruff", "cargo"}, {"ruff", "pytest", "go", "cargo"}])
def test_doctor_gates_hints_for_missing_toolchains(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, installed: set[str]
) -> None:
    lines = _doctor_with_tools(tmp_path, monkeypatch, '"python", "go", "rust"', installed)

    for language, hints in (
        (
            "python",
            {"ruff": "python -m pip install ruff", "pytest": "python -m pip install pytest"},
        ),
        ("go", {"go": "https://go.dev/doc/install"}),
        ("rust", {"cargo": "https://rustup.rs/"}),
    ):
        index = next(i for i, line in enumerate(lines) if line.startswith(language + " "))
        expected = [
            f"  {binary}_install=missing: {binary} -- install: {hint}"
            for binary, hint in hints.items()
            if binary not in installed
        ]
        assert lines[index + 1 : index + 1 + len(expected)] == expected
    for binary in installed:
        assert not any(line.startswith(f"  {binary}_install=") for line in lines)


@pytest.mark.parametrize("installed", [set(), {"shellcheck"}, {"bash", "gcc", "verilator"}])
def test_doctor_gates_hints_for_missing_shell_c_verilog_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, installed: set[str]
) -> None:
    lines = _doctor_with_tools(tmp_path, monkeypatch, '"shell", "c", "verilog"', installed)

    for language, hints in (
        (
            "shell",
            {
                "bash": "https://www.gnu.org/software/bash/",
                "shellcheck": "https://github.com/koalaman/shellcheck#installing",
            },
        ),
        ("c", {"gcc": "https://gcc.gnu.org/install/"}),
        ("verilog", {"verilator": "https://verilator.org/guide/latest/install.html"}),
    ):
        index = next(i for i, line in enumerate(lines) if line.startswith(language + " "))
        expected = [
            f"  {binary}_install=missing: {binary} -- install: {hint}"
            for binary, hint in hints.items()
            if binary not in installed
        ]
        assert lines[index + 1 : index + 1 + len(expected)] == expected
    for binary in installed:
        assert not any(line.startswith(f"  {binary}_install=") for line in lines)


def test_doctor_gates_omits_hints_for_undeclared_languages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lines = _doctor_with_tools(tmp_path, monkeypatch, '"typescript"')
    assert not any(
        line.lstrip().startswith(
            (
                "ruff_install=",
                "pytest_install=",
                "go_install=",
                "cargo_install=",
                "bash_install=",
                "shellcheck_install=",
                "gcc_install=",
                "verilator_install=",
            )
        )
        for line in lines
    )


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (
            "# THIS IS AN AUTOGENERATED FILE. DO NOT EDIT THIS FILE DIRECTLY.\n"
            '# yarn lockfile v1\n\n\nleft-pad@^1.3.0:\n  version "1.3.0"\n',
            "yarn install --frozen-lockfile",
        ),
        (
            '# This file is generated by running "yarn install" inside your project.\n'
            "\n__metadata:\n  version: 8\n  cacheKey: 10c0\n",
            "yarn install --immutable",
        ),
    ],
)
def test_yarn_classic_and_berry_get_their_own_flag(
    tmp_path: Path, content: str, expected: str
) -> None:
    (tmp_path / "package.json").write_text("{}")
    (tmp_path / "yarn.lock").write_text(content)
    assert install_command(tmp_path) == expected
