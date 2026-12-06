"""Tests for the verifier timeout ceilings (SP-PROJECT-SCOPED-TIMEOUT)."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest
from pydantic import ValidationError

from repoach.gates import verifiers as verifiers_mod
from repoach.gates.commands import CommandResult
from repoach.gates.config import VERIFIER_TIMEOUT_S, GatesConfig
from repoach.gates.verifiers import run_verifiers
from repoach.project.config import ProjectConfig

CARGO_OPT_IN = {"cargo_check": "cargo check --workspace"}


def _config(gates: dict[str, object], *, timeout_s: int = 10_000) -> GatesConfig:
    """Build a config declaring Go, Rust and Shell, with gates under [gates]."""
    return GatesConfig.from_mapping(
        {
            "project": {"languages": ["go", "rust", "shell"]},
            "commands": {"timeout_s": timeout_s},
            "gates": gates,
        }
    )


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """A tree with one file per language and fake go/cargo/shellcheck binaries."""
    for name in ("main.go", "main.rs", "run.sh"):
        (tmp_path / name).write_text("fixture\n", encoding="utf-8")
    for tool in ("go", "cargo", "shellcheck"):
        binary = tmp_path / tool
        binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        binary.chmod(0o755)
    return tmp_path


@pytest.fixture
def runs(monkeypatch: pytest.MonkeyPatch, project: Path) -> dict[str, int]:
    """Capture the timeout_s passed to each verifier invocation, by binary name."""
    monkeypatch.setenv("PATH", str(project))
    captured: dict[str, int] = {}

    def fake_run_argv(
        argv: Sequence[str], *, cwd: Path, timeout_s: int, **kwargs: object
    ) -> CommandResult:
        captured[Path(str(argv[0])).name] = timeout_s
        return CommandResult(True, 0, "$ fake\n", "")

    monkeypatch.setattr(verifiers_mod, "run_argv", fake_run_argv)
    return captured


def test_ac1_without_project_scoped_key_both_ceilings_fall_back(
    project: Path, runs: dict[str, int]
) -> None:
    config = _config({"verifier_timeout_s": 300, "verifier_commands": CARGO_OPT_IN})
    report = run_verifiers(project, ["main.go", "main.rs", "run.sh"], config)
    assert report.passed
    assert runs == {"go": 300, "cargo": 300, "shellcheck": 300}


def test_ac2_distinct_ceilings_when_both_keys_declared(project: Path, runs: dict[str, int]) -> None:
    config = _config(
        {
            "verifier_timeout_s": 300,
            "verifier_timeout_project_scoped_s": 1800,
            "verifier_commands": CARGO_OPT_IN,
        }
    )
    report = run_verifiers(project, ["main.go", "main.rs", "run.sh"], config)
    assert report.passed
    assert runs == {"go": 1800, "cargo": 1800, "shellcheck": 300}


@pytest.mark.parametrize(
    ("verifier_name", "binary", "path"),
    [("go_vet", "go", "main.go"), ("cargo_check", "cargo", "main.rs")],
)
def test_ac3_project_scoped_verifiers_honour_the_project_scoped_ceiling(
    project: Path, runs: dict[str, int], verifier_name: str, binary: str, path: str
) -> None:
    config = _config(
        {
            "verifier_timeout_s": 300,
            "verifier_timeout_project_scoped_s": 1800,
            "verifier_commands": CARGO_OPT_IN,
        }
    )
    report = run_verifiers(project, [path], config)
    assert verifier_name in {o.verifier for o in report.outcomes}
    assert runs == {binary: 1800}


def test_per_file_verifier_keeps_the_per_file_ceiling(project: Path, runs: dict[str, int]) -> None:
    config = _config(
        {
            "verifier_timeout_s": 300,
            "verifier_timeout_project_scoped_s": 1800,
            "verifier_commands": CARGO_OPT_IN,
        }
    )
    run_verifiers(project, ["run.sh"], config)
    assert runs == {"shellcheck": 300}


def test_ceiling_is_capped_by_commands_timeout_s(project: Path, runs: dict[str, int]) -> None:
    config = _config(
        {
            "verifier_timeout_s": 300,
            "verifier_timeout_project_scoped_s": 1800,
            "verifier_commands": CARGO_OPT_IN,
        },
        timeout_s=120,
    )
    run_verifiers(project, ["main.go", "main.rs", "run.sh"], config)
    assert runs == {"go": 120, "cargo": 120, "shellcheck": 120}


def test_defaults_keep_the_historical_600s_ceiling(project: Path, runs: dict[str, int]) -> None:
    config = _config({"verifier_commands": CARGO_OPT_IN})
    assert config.verifier_timeout_s == VERIFIER_TIMEOUT_S == 600
    assert config.verifier_timeout_project_scoped_s is None
    run_verifiers(project, ["main.go", "main.rs", "run.sh"], config)
    assert runs == {"go": 600, "cargo": 600, "shellcheck": 600}


def test_function_verifiers_use_the_per_file_ceiling() -> None:
    distinct = _config({"verifier_timeout_s": 300, "verifier_timeout_project_scoped_s": 1800})
    assert verifiers_mod._function_verifier_timeout(distinct) == 300
    assert verifiers_mod._function_verifier_timeout(_config({})) == 600


def test_from_mapping_defaults() -> None:
    config = GatesConfig.from_mapping({"project": {"languages": ["go"]}})
    assert config.verifier_timeout_s == VERIFIER_TIMEOUT_S
    assert config.verifier_timeout_project_scoped_s is None
    assert GatesConfig.builtin_default().verifier_timeout_s == VERIFIER_TIMEOUT_S


@pytest.mark.parametrize("key", ["verifier_timeout_s", "verifier_timeout_project_scoped_s"])
@pytest.mark.parametrize("bad", [0, -5, True, "300"])
def test_from_mapping_refuses_bad_verifier_timeouts(key: str, bad: object) -> None:
    with pytest.raises(ValueError, match=key):
        GatesConfig.from_mapping({"gates": {key: bad}})


def test_project_config_accepts_and_round_trips_the_new_gates_keys() -> None:
    config = ProjectConfig.model_validate(
        {"gates": {"verifier_timeout_s": 300, "verifier_timeout_project_scoped_s": 1800}}
    )
    gates = config.as_mapping()["gates"]
    assert gates["verifier_timeout_s"] == 300
    assert gates["verifier_timeout_project_scoped_s"] == 1800
    assert GatesConfig.from_mapping(config.as_mapping()).verifier_timeout_project_scoped_s == 1800


@pytest.mark.parametrize("key", ["verifier_timeout_s", "verifier_timeout_project_scoped_s"])
def test_project_config_refuses_bad_verifier_timeouts(key: str) -> None:
    with pytest.raises(ValidationError):
        ProjectConfig.model_validate({"gates": {key: True}})
    with pytest.raises(ValidationError):
        ProjectConfig.model_validate({"gates": {key: 0}})
