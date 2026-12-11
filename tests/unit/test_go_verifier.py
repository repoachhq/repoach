"""Tests for the ``go_vet`` verifier (SP-LANG-GO-VERIFIER)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from repoach.cli.main import app
from repoach.gates.config import GatesConfig
from repoach.gates.verifiers import VerifierStatus, run_verifiers


def _config(
    command: str | None = None,
    *,
    advisory: tuple[str, ...] = (),
    disabled: tuple[str, ...] = (),
    timeout_s: int | None = None,
) -> GatesConfig:
    overrides = {"go_vet": command} if command is not None else {}
    mapping: dict[str, object] = {
        "project": {"languages": ["go"]},
        "gates": {
            "verifier_commands": overrides,
            "advisory_verifiers": list(advisory),
            "disabled_verifiers": list(disabled),
        },
    }
    if timeout_s is not None:
        mapping["commands"] = {"timeout_s": timeout_s}
    return GatesConfig.from_mapping(mapping)


def _fake_go(
    root: Path, monkeypatch: pytest.MonkeyPatch, script: str, *, tools: tuple[str, ...] = ()
) -> list[str]:
    """Put a shell ``go`` and the named real tools alone on ``PATH``; write two changed files."""
    fake_go = root / "go"
    fake_go.write_text(f"#!/bin/sh\n{script}\n")
    fake_go.chmod(0o755)
    for tool in tools:
        found = shutil.which(tool)
        assert found is not None
        (root / tool).symlink_to(found)
    monkeypatch.setenv("PATH", str(root))
    files = ["one.go", "two.go"]
    for path in files:
        (root / path).write_text("package fixture\n")
    return files


@pytest.fixture
def go_module(tmp_path: Path) -> Path:
    go = shutil.which("go")
    if go is None or subprocess.run([go, "version"], capture_output=True, check=False).returncode:
        pytest.skip("Go toolchain not installed")
    (tmp_path / "go.mod").write_text("module example.com/fixture\n\ngo 1.21\n")
    (tmp_path / "helper.go").write_text("package fixture\nfunc helper() int { return 2 }\n")
    return tmp_path


def test_go_vet_passes_with_package_siblings(go_module: Path) -> None:
    (go_module / "use.go").write_text("package fixture\nfunc Use() int { return helper() }\n")

    report = run_verifiers(go_module, ["use.go"], _config())

    (outcome,) = report.outcomes
    assert outcome.verifier == "go_vet"
    assert outcome.status is VerifierStatus.PASS
    assert outcome.paths == ("use.go",)


def test_go_vet_reports_diagnostics(go_module: Path) -> None:
    (go_module / "bad.go").write_text('package fixture\nfunc Bad() int { return "bad" }\n')

    default = run_verifiers(go_module, ["bad.go"], _config())
    explicit = run_verifiers(go_module, ["bad.go"], _config("go vet ./..."))

    assert default.passed
    assert default.outcomes[0].status is VerifierStatus.ADVISORY
    assert not explicit.passed
    assert explicit.outcomes[0].status is VerifierStatus.FAIL
    assert "bad.go:" in explicit.outcomes[0].detail
    assert "cannot use" in explicit.outcomes[0].detail


def test_go_vet_runs_a_project_command_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = _fake_go(tmp_path, monkeypatch, 'printf "%s\\n" "$*" >> calls')

    default = run_verifiers(tmp_path, files, _config())
    assert default.outcomes[0].status is VerifierStatus.PASS
    assert default.outcomes[0].paths == ("one.go", "two.go")
    assert run_verifiers(tmp_path, files, _config("go vet ./pkg")).passed
    assert run_verifiers(tmp_path, files, _config("go vet {file}")).passed
    assert (tmp_path / "calls").read_text().splitlines() == [
        "vet ./...",
        "vet ./pkg",
        "vet one.go",
        "vet two.go",
    ]


@pytest.mark.parametrize(
    ("command", "status"),
    [(None, VerifierStatus.ADVISORY), ("go vet ./...", VerifierStatus.FAIL)],
)
def test_go_vet_default_failure_is_advisory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: str | None,
    status: VerifierStatus,
) -> None:
    files = _fake_go(tmp_path, monkeypatch, 'printf "project diagnostic\\n"\nexit 1')

    report = run_verifiers(tmp_path, files, _config(command))

    (outcome,) = report.outcomes
    assert outcome.status is status
    assert "project diagnostic" in outcome.detail
    assert report.passed is (status is VerifierStatus.ADVISORY)


def test_go_vet_timeout_is_reported_as_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = _fake_go(tmp_path, monkeypatch, "exec sleep 5", tools=("sleep",))

    report = run_verifiers(tmp_path, files, _config(timeout_s=1))
    declared = run_verifiers(tmp_path, files, _config("go vet ./...", timeout_s=1))

    (outcome,) = report.outcomes
    assert outcome.status is VerifierStatus.ADVISORY
    assert "timeout after 1s" in outcome.detail
    assert declared.outcomes[0].status is VerifierStatus.FAIL
    assert "timeout after 1s" in declared.outcomes[0].detail


@pytest.mark.parametrize("name", ["-x.go", "+x.go", "@x.go"])
def test_go_vet_file_scoped_option_like_filename_is_not_parsed_as_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    _fake_go(tmp_path, monkeypatch, 'printf "%s\\n" "$@" >> calls')
    (tmp_path / name).write_text("package fixture\n")

    assert run_verifiers(tmp_path, [name], _config("go vet {file}")).passed
    assert (tmp_path / "calls").read_text().splitlines() == ["vet", f"./{name}"]


def test_go_vet_is_not_run_for_an_undeclared_language(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = _fake_go(tmp_path, monkeypatch, "printf ran > calls")
    config = GatesConfig.from_mapping({"project": {"languages": ["python"]}})

    (outcome,) = run_verifiers(tmp_path, files, config).outcomes

    assert outcome.status is VerifierStatus.NOT_APPLICABLE
    assert outcome.detail == "language not declared: go"
    assert not (tmp_path / "calls").exists()


@pytest.mark.parametrize(
    ("advisory", "status"),
    [((), VerifierStatus.FAIL), (("go_vet",), VerifierStatus.ADVISORY)],
)
def test_go_vet_file_scoped_failures_are_all_reported(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    advisory: tuple[str, ...],
    status: VerifierStatus,
) -> None:
    files = _fake_go(tmp_path, monkeypatch, 'printf "diagnostic for %s\\n" "$2"\nexit 1')

    report = run_verifiers(tmp_path, files, _config("go vet {file}", advisory=advisory))

    (outcome,) = report.outcomes
    assert outcome.status is status
    assert "diagnostic for one.go" in outcome.detail
    assert "diagnostic for two.go" in outcome.detail


def test_go_vet_override_marked_advisory_stays_advisory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = _fake_go(tmp_path, monkeypatch, "exit 1")

    report = run_verifiers(tmp_path, files, _config("go vet ./...", advisory=("go_vet",)))

    assert report.passed
    assert report.outcomes[0].status is VerifierStatus.ADVISORY


def test_go_vet_disabled_is_not_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = _fake_go(tmp_path, monkeypatch, "printf ran > calls")

    report = run_verifiers(tmp_path, files, _config(disabled=("go_vet",)))

    assert report.outcomes[0].status is VerifierStatus.NOT_APPLICABLE
    assert report.outcomes[0].detail == "disabled by [gates].disabled_verifiers"
    assert not (tmp_path / "calls").exists()


@pytest.mark.parametrize("command", [None, "go vet {file}"])
def test_go_vet_pins_the_local_toolchain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str | None
) -> None:
    files = _fake_go(tmp_path, monkeypatch, 'printf "%s\\n" "$GOTOOLCHAIN" >> toolchains')
    monkeypatch.setenv("GOTOOLCHAIN", "auto")

    assert run_verifiers(tmp_path, files, _config(command)).passed
    assert set((tmp_path / "toolchains").read_text().splitlines()) == {"local"}


@pytest.mark.parametrize("command", [None, "go vet {file}"])
def test_go_vet_disables_cgo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str | None
) -> None:
    files = _fake_go(tmp_path, monkeypatch, 'printf "%s\\n" "$CGO_ENABLED" >> cgo')
    monkeypatch.setenv("CGO_ENABLED", "1")

    assert run_verifiers(tmp_path, files, _config(command)).passed
    assert set((tmp_path / "cgo").read_text().splitlines()) == {"0"}


def test_go_vet_override_can_opt_out_of_local_toolchain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = _fake_go(
        tmp_path, monkeypatch, 'printf "%s|%s\\n" "$*" "$GOTOOLCHAIN" >> calls', tools=("env",)
    )
    monkeypatch.delenv("GOTOOLCHAIN", raising=False)

    report = run_verifiers(tmp_path, files, _config("env GOTOOLCHAIN=auto go vet ./..."))

    assert report.passed
    assert (tmp_path / "calls").read_text().splitlines() == ["vet ./...|auto"]


def test_go_vet_opt_out_without_go_is_a_blocking_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = _fake_go(tmp_path, monkeypatch, "exit 0", tools=("env",))
    (tmp_path / "go").unlink()

    report = run_verifiers(tmp_path, files, _config("env GOTOOLCHAIN=auto go vet ./..."))

    (outcome,) = report.outcomes
    assert not report.passed
    assert outcome.status is VerifierStatus.FAIL
    assert "exit status 127" in outcome.detail


@pytest.mark.parametrize(("inherited", "seen"), [("-mod=vendor", "-mod=vendor"), (None, "unset")])
def test_go_vet_does_not_force_goflags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inherited: str | None, seen: str
) -> None:
    files = _fake_go(tmp_path, monkeypatch, 'printf "%s\\n" "${GOFLAGS-unset}" >> goflags')
    if inherited is None:
        monkeypatch.delenv("GOFLAGS", raising=False)
    else:
        monkeypatch.setenv("GOFLAGS", inherited)

    assert run_verifiers(tmp_path, files, _config()).passed
    assert (tmp_path / "goflags").read_text().splitlines() == [seen]


def _doctor_go_row(root: Path, monkeypatch: pytest.MonkeyPatch, *, with_go: bool) -> str:
    """Return the ``go`` row of ``doctor --gates`` with ``git`` and an optional shell ``go``."""
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    (root / "repoach.toml").write_text('[project]\nlanguages = ["go"]\n')
    bin_dir = root / "bin"
    bin_dir.mkdir()
    git = shutil.which("git")
    assert git is not None
    (bin_dir / "git").symlink_to(git)
    if with_go:
        (bin_dir / "go").write_text("#!/bin/sh\nexit 0\n")
        (bin_dir / "go").chmod(0o755)
    monkeypatch.chdir(root)
    monkeypatch.setenv("PATH", str(bin_dir))
    result = CliRunner().invoke(app, ["doctor", "--gates"])
    assert result.exit_code == 0, result.output
    return next(line for line in result.output.splitlines() if line.startswith("go "))


def test_doctor_shows_go_vet_availability(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    row = _doctor_go_row(tmp_path, monkeypatch, with_go=False)
    assert " yes " in row
    assert "go_vet=missing: go" in row


def test_doctor_shows_go_vet_found_and_advisory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = _doctor_go_row(tmp_path, monkeypatch, with_go=True)
    found = tmp_path / "bin" / "go"
    assert f"go_vet=found: {found} (advisory until declared in [gates].verifier_commands)" in row
