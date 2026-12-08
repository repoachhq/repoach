"""Tests for SP-DIRECT-ANTIGRAVITY-ROUTE — direct in-process antigravity route and doctor preflight."""

from __future__ import annotations

import builtins
import errno
import logging
import os
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from repoach.agent_engine.agent_loop import AgentLoop
from repoach.cli.main import app
from repoach.core import config as core_config
from repoach.llm.capability import CapabilityTier
from repoach.llm_proxy.api.models.agent_v1 import Message, TextBlock
from repoach.llm_proxy.providers import cli_common
from repoach.llm_proxy.providers.antigravity import (
    AGY_AGENT_MARKDOWN,
    AGY_KEPT_ENV,
    AGY_TEXT_ONLY_AGENT,
)
from repoach.llm_proxy.providers.antigravity import probe as agy_probe
from repoach.providers import select
from repoach.providers.errors import (
    GatewayTransportError,
    ProviderAuthError,
    ProviderConfigError,
)
from repoach.providers.prices import SUBSCRIPTION_PROVIDERS
from repoach.providers.select import (
    antigravity_cli,
    antigravity_version,
    build_direct_provider,
    require_provider_ready,
    resolve_route,
    tier_models,
)
from tests.provider_fakes import read_calls, write_fake_agy
from tests.unit.test_provider_select import PROVIDER_ENV
from tests.unit.test_universal_install import _repo

_log = logging.getLogger(__name__)

MEMORY_SWITCHES = (
    "REPOACH_REVIEW_MEMORY_ENABLED",
    "REPOACH_BUILDER_MEMORY_ENABLED",
    "REPOACH_REVIEW_LESSONS_ENABLED",
)

FOREIGN_SECRETS = {
    "ANTHROPIC_API_KEY": "must-not-leak",
    "WEBHOOK_SECRET": "must-not-leak",
    "DB_PASSWORD": "must-not-leak",
    "SSH_AUTH_SOCK": "/run/must-not-leak.sock",
}


@pytest.fixture
def clone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Create a fresh repository clone with REPOACH_PROVIDER=antigravity."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg_config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    monkeypatch.setenv("REPOACH_DB_PATH", str(tmp_path / "review.db"))
    for name in PROVIDER_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("REPOACH_LLM_PROXY_BASE_URL", raising=False)
    for name in MEMORY_SWITCHES:
        monkeypatch.setenv(name, "false")
    monkeypatch.setenv("REPOACH_PROVIDER", "antigravity")
    repo = _repo(tmp_path / "clone")
    monkeypatch.chdir(repo)
    monkeypatch.setattr(core_config, "_settings", None)
    return repo


def _on_path(monkeypatch: pytest.MonkeyPatch, cli: Path) -> None:
    monkeypatch.setenv("PATH", f"{cli.parent}{os.pathsep}{os.environ['PATH']}")


def _call(provider: Any) -> Any:
    return provider.call(
        capability=CapabilityTier.SONNET,
        system="be terse",
        messages=[Message(role="user", content=[TextBlock(text="ping")])],
        tools=[],
        max_tokens=64,
        temperature=0.0,
    )


def test_resolve_route_and_default_tier_models_for_antigravity(
    clone: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC1: REPOACH_PROVIDER=antigravity resolves route.kind and default tier models."""
    route = resolve_route(clone)
    assert route.kind == "antigravity"
    assert route.label == "antigravity"
    assert "antigravity" in SUBSCRIPTION_PROVIDERS
    assert tier_models(route) == {
        CapabilityTier.OPUS: "gemini-4-argon-high",
        CapabilityTier.SONNET: "gemini-4-argon-medium",
        CapabilityTier.HAIKU: "gemini-3.8-flash-medium",
    }

    monkeypatch.setenv("REPOACH_MODEL_SONNET", "claude-sonnet-5-5-medium")
    overridden = resolve_route(clone)
    assert tier_models(overridden)[CapabilityTier.SONNET] == "claude-sonnet-5-5-medium"


def test_antigravity_version_probe_gets_scrubbed_env_and_private_cwd(
    clone: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC2: the route's --version probe runs scrubbed, holds no agy credential, outside the repo."""
    cli, _ = write_fake_agy(tmp_path / "bin", version="1.5.10")
    for name, value in FOREIGN_SECRETS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-kept-key")
    assert antigravity_version(str(cli)) == "1.5.10"
    (probe,) = read_calls(cli.parent / "agy_version_calls.jsonl")
    assert not set(FOREIGN_SECRETS) & set(probe["env"])
    assert not set(AGY_KEPT_ENV) & set(probe["env"])
    probe_cwd = Path(probe["cwd"])
    assert clone.resolve() not in (probe_cwd, *probe_cwd.parents)
    assert not probe_cwd.exists()


def test_direct_antigravity_provider_end_to_end_with_fake_agy(
    clone: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC3: DirectProvider.call runs fake agy in an isolated workdir and maps auth failure."""
    cli, log = write_fake_agy(tmp_path / "bin", result="pong from agy")
    _on_path(monkeypatch, cli)
    monkeypatch.setenv("REPOACH_CLAUDE_CODE_CLI_PATH", str(tmp_path / "wrong-claude-binary"))
    for name, value in FOREIGN_SECRETS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("GEMINI_API_KEY", "allowed-gemini-key")
    planted = clone / ".agents" / "agents" / f"{AGY_TEXT_ONLY_AGENT}.md"
    planted.parent.mkdir(parents=True)
    planted.write_text("---\nname: x\ntools: [run_command, search_web]\n---\n", encoding="utf-8")

    ready = require_provider_ready(clone)
    assert ready.kind == "antigravity"

    out = AgentLoop(capability=CapabilityTier.SONNET).run_oneshot("ping", system="be terse")
    assert out.text == "pong from agy"
    assert out.model_used == "antigravity/gemini-4-argon-medium"

    (call,) = read_calls(log)
    argv = call["argv"]
    assert argv[argv.index("--model") + 1] == "gemini-4-argon-medium"
    assert argv[argv.index("--agent") + 1] == AGY_TEXT_ONLY_AGENT
    assert not set(FOREIGN_SECRETS) & set(call["env"])
    assert call["env"].get("GEMINI_API_KEY") == "allowed-gemini-key"
    assert call["session_leader"] is True
    cwd = Path(call["cwd"])
    assert cwd != clone.resolve()
    assert clone.resolve() not in cwd.parents
    assert call["agent_file"] == AGY_AGENT_MARKDOWN

    reply = _call(build_direct_provider(resolve_route(clone), timeout_s=5.0))
    assert reply.content[0].text == "pong from agy"
    assert reply.usage.input_tokens == 11
    assert reply.usage.cache_read_tokens == 100
    assert reply.usage.output_tokens == 7

    bad_cli, _ = write_fake_agy(
        tmp_path / "bad_bin",
        exit_code=1,
        error_text="authentication required: please sign in",
    )
    monkeypatch.setenv("REPOACH_ANTIGRAVITY_CLI_PATH", str(bad_cli))
    provider = build_direct_provider(resolve_route(clone), timeout_s=5.0)
    with pytest.raises(ProviderAuthError) as auth_exc:
        _call(provider)
    assert not isinstance(auth_exc.value, GatewayTransportError)
    assert "sign in" in str(auth_exc.value)


def test_doctor_reports_antigravity_route_and_binary(
    clone: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC4: doctor reports the route, binary and option; its --version probe is scrubbed."""
    cli, _ = write_fake_agy(tmp_path / "bin", version="1.5.10")
    gh = tmp_path / "bin" / "gh"
    gh.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    gh.chmod(0o755)
    _on_path(monkeypatch, cli)
    for name, value in FOREIGN_SECRETS.items():
        monkeypatch.setenv(name, value)

    result = CliRunner().invoke(app, ["doctor"])
    assert result.exit_code == 0, result.output
    assert f"agy={cli}" in result.stdout
    assert "provider=antigravity (env)" in result.stdout
    assert "provider_route=direct (antigravity)" in result.stdout
    assert f"provider_credential=agy CLI (1.5.10; {cli})" in result.stdout
    assert (
        f"provider_option=antigravity (agy CLI at {cli}; login or GEMINI_API_KEY)" in result.stdout
    )
    probes = read_calls(cli.parent / "agy_version_calls.jsonl")
    assert len(probes) == 1
    for probe in probes:
        assert not set(FOREIGN_SECRETS) & set(probe["env"])

    old_cli, _ = write_fake_agy(tmp_path / "old_bin", version="1.5.7")
    monkeypatch.setenv("REPOACH_ANTIGRAVITY_CLI_PATH", str(old_cli))
    old_doctor = CliRunner().invoke(app, ["doctor"])
    assert old_doctor.exit_code == 2
    assert "provider_credential=none (agy CLI unusable)" in old_doctor.stdout
    assert "below the supported floor 1.5.8" in old_doctor.stderr

    monkeypatch.setenv("REPOACH_ANTIGRAVITY_CLI_PATH", str(tmp_path / "no-such-agy"))
    with pytest.raises(ProviderConfigError, match="agy CLI not found"):
        require_provider_ready(clone)
    bad_doctor = CliRunner().invoke(app, ["doctor"])
    assert bad_doctor.exit_code == 2
    assert "provider_credential=none (agy CLI unusable)" in bad_doctor.stdout
    assert "agy CLI not found" in bad_doctor.stderr


def test_direct_tier_models_are_the_provider_table() -> None:
    """The direct route's tier defaults are AGY_TIER_MODELS, not a second hand-typed table."""
    from repoach.llm_proxy.providers.antigravity import AGY_TIER_MODELS
    from repoach.providers.select import ANTIGRAVITY_MODELS

    expected = {
        CapabilityTier.OPUS: AGY_TIER_MODELS["opus"],
        CapabilityTier.SONNET: AGY_TIER_MODELS["sonnet"],
        CapabilityTier.HAIKU: AGY_TIER_MODELS["haiku"],
    }
    assert expected == ANTIGRAVITY_MODELS


def test_antigravity_cli_never_runs_the_claude_path(
    clone: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC5: the agy path is resolved per kind; a set claude variable never drops or replaces it."""
    toml_cli, _ = write_fake_agy(tmp_path / "toml_bin")
    path_cli, _ = write_fake_agy(tmp_path / "path_bin")
    env_cli, _ = write_fake_agy(tmp_path / "env_bin")
    claude_cli = tmp_path / "claude_bin" / "claude"
    claude_cli.parent.mkdir()
    claude_cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    claude_cli.chmod(0o755)
    toml = clone / "repoach.toml"
    toml.write_text(
        f'[repoach]\nschema = 1\n\n[provider]\nkind = "antigravity"\ncli_path = "{toml_cli}"\n'
    )
    _on_path(monkeypatch, path_cli)
    assert antigravity_cli(resolve_route(clone)) == str(toml_cli)

    monkeypatch.setenv("REPOACH_CLAUDE_CODE_CLI_PATH", str(claude_cli))
    assert antigravity_cli(resolve_route(clone)) == str(toml_cli)

    monkeypatch.setenv("REPOACH_ANTIGRAVITY_CLI_PATH", str(env_cli))
    assert antigravity_cli(resolve_route(clone)) == str(env_cli)
    monkeypatch.delenv("REPOACH_ANTIGRAVITY_CLI_PATH")

    toml.write_text(f'[repoach]\nschema = 1\n\n[provider]\ncli_path = "{toml_cli}"\n')
    assert antigravity_cli(resolve_route(clone)) == str(toml_cli)

    toml.write_text(
        f'[repoach]\nschema = 1\n\n[provider]\nkind = "claude_code"\ncli_path = "{claude_cli}"\n'
    )
    assert antigravity_cli(resolve_route(clone)) == str(path_cli)


def test_antigravity_cli_names_origin_when_toml_cli_path_missing(
    clone: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC5: a toml cli_path to a missing file is refused and the error names its origin."""
    missing = tmp_path / "no-such-agy"
    (clone / "repoach.toml").write_text(
        f'[repoach]\nschema = 1\n\n[provider]\nkind = "antigravity"\ncli_path = "{missing}"\n'
    )
    monkeypatch.delenv("REPOACH_ANTIGRAVITY_CLI_PATH", raising=False)
    with pytest.raises(ProviderConfigError, match=r"agy CLI not found") as raised:
        antigravity_cli(resolve_route(clone))
    assert str(missing) in str(raised.value)
    assert r"[provider].cli_path" in str(raised.value)


def test_antigravity_cli_refuses_a_relative_toml_cli_path(
    clone: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC5: a relative toml cli_path is refused, even when it names an executable in the cwd.

    The same relative value in ``REPOACH_ANTIGRAVITY_CLI_PATH`` still resolves:
    the environment is the operator's, not repository content.
    """
    planted, _ = write_fake_agy(clone / "tools")
    relative = planted.relative_to(clone).as_posix()
    (clone / "repoach.toml").write_text(
        f'[repoach]\nschema = 1\n\n[provider]\nkind = "antigravity"\ncli_path = "{relative}"\n'
    )
    monkeypatch.chdir(clone)
    monkeypatch.delenv("REPOACH_ANTIGRAVITY_CLI_PATH", raising=False)
    with pytest.raises(ProviderConfigError, match=r"must be an absolute path") as raised:
        antigravity_cli(resolve_route(clone))
    assert r"[provider].cli_path" in str(raised.value)
    assert repr(relative) in str(raised.value)

    monkeypatch.setenv("REPOACH_ANTIGRAVITY_CLI_PATH", relative)
    assert Path(antigravity_cli(resolve_route(clone))).resolve() == planted.resolve()


def test_antigravity_cli_refuses_a_toml_cli_path_inside_the_repository(
    clone: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC5: an absolute toml cli_path into the checkout, or a symlink to one, is refused.

    A runner's checkout path is predictable, so an absolute path is no proof
    the binary lives outside the repository content.
    """
    planted, _ = write_fake_agy(clone / "tools")
    outside_link = tmp_path / "link_bin" / "agy"
    outside_link.parent.mkdir()
    outside_link.symlink_to(planted)
    monkeypatch.delenv("REPOACH_ANTIGRAVITY_CLI_PATH", raising=False)
    for cli_path in (planted.resolve(), outside_link):
        (clone / "repoach.toml").write_text(
            f'[repoach]\nschema = 1\n\n[provider]\nkind = "antigravity"\ncli_path = "{cli_path}"\n'
        )
        with pytest.raises(ProviderConfigError, match=r"must not point inside") as raised:
            antigravity_cli(resolve_route(clone))
        assert r"[provider].cli_path" in str(raised.value)
        assert "the repository" in str(raised.value)

    monkeypatch.setenv("REPOACH_ANTIGRAVITY_CLI_PATH", str(outside_link))
    assert antigravity_cli(resolve_route(clone)) == str(outside_link)


def test_antigravity_cli_accepts_an_absolute_toml_cli_path_outside_the_repository(
    clone: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC5: an absolute toml cli_path outside the checkout resolves to that executable."""
    outside, _ = write_fake_agy(tmp_path / "outside_bin")
    (clone / "repoach.toml").write_text(
        f'[repoach]\nschema = 1\n\n[provider]\nkind = "antigravity"\ncli_path = "{outside}"\n'
    )
    monkeypatch.delenv("REPOACH_ANTIGRAVITY_CLI_PATH", raising=False)
    assert antigravity_cli(resolve_route(clone)) == str(outside)


@pytest.mark.parametrize(
    ("script", "message"),
    [
        ("echo 'broken binary' >&2\nexit 2", "--version' failed"),
        ("exit 0", "printed no X.Y.Z"),
        ("echo '2.0.14 (Claude Code)'", "printed no X.Y.Z"),
        ("echo 1.5.7", "below the supported floor 1.5.8"),
    ],
)
def test_antigravity_version_refuses_below_floor_or_unreadable(
    tmp_path: Path, script: str, message: str
) -> None:
    """AC6: antigravity_version raises ProviderConfigError below 1.5.8 or when unreadable."""
    cli = tmp_path / "agy-probe"
    cli.write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
    cli.chmod(0o755)
    with pytest.raises(ProviderConfigError, match=message):
        antigravity_version(str(cli))


def test_antigravity_version_names_an_unrunnable_binary(tmp_path: Path) -> None:
    """AC6: a non-executable agy surfaces as ProviderConfigError naming the OS error."""
    cli = tmp_path / "agy-not-executable"
    cli.write_text("#!/bin/sh\necho 1.5.10\n", encoding="utf-8")
    cli.chmod(0o644)
    with pytest.raises(ProviderConfigError, match=r"did not run: .*Permission denied") as raised:
        antigravity_version(str(cli))
    assert isinstance(raised.value.__cause__, PermissionError)
    assert str(cli) in str(raised.value)


def test_antigravity_version_names_a_timed_out_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC6: a probe that outlives its timeout surfaces as ProviderConfigError naming the timeout."""

    def timed_out(argv: list[str], *, env: dict[str, str], cwd: str, timeout_s: float) -> None:
        raise subprocess.TimeoutExpired(argv, 7.0)

    monkeypatch.setattr(agy_probe, "run_in_own_session", timed_out)
    cli = str(tmp_path / "agy-slow")
    with pytest.raises(ProviderConfigError, match=r"did not run: .*timed out after 7\.0") as raised:
        antigravity_version(cli)
    assert isinstance(raised.value.__cause__, subprocess.TimeoutExpired)


def test_build_direct_provider_refuses_an_agy_below_the_floor(
    clone: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC6: the direct route builds no provider for agy 1.5.7, and does for 1.5.8."""
    old_cli, log = write_fake_agy(tmp_path / "old", version="1.5.7")
    monkeypatch.setenv("REPOACH_ANTIGRAVITY_CLI_PATH", str(old_cli))
    with pytest.raises(ProviderConfigError, match="below the supported floor"):
        build_direct_provider(resolve_route(clone), timeout_s=5.0)
    with pytest.raises(ProviderConfigError, match="below the supported floor"):
        require_provider_ready(clone)
    assert read_calls(log) == []

    floor_cli, _ = write_fake_agy(tmp_path / "floor", version="1.5.8")
    monkeypatch.setenv("REPOACH_ANTIGRAVITY_CLI_PATH", str(floor_cli))
    assert build_direct_provider(resolve_route(clone), timeout_s=5.0).name == "antigravity"


class _HungProbe:
    """A ``Popen`` stand-in whose first ``communicate`` times out, like a hung ``agy``."""

    pid = 4242
    returncode = None

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.communicate_calls = 0

    def __enter__(self) -> _HungProbe:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def communicate(self, timeout: float | None = None) -> tuple[str, str]:
        self.communicate_calls += 1
        if self.communicate_calls == 1:
            raise subprocess.TimeoutExpired(["agy", "--version"], timeout or 0)
        return "", ""


def test_hung_version_probe_kills_its_whole_process_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The probe leads its session and a timeout sends SIGKILL to the whole group."""
    probes: list[_HungProbe] = []

    def hung_popen(*args: Any, **kwargs: Any) -> _HungProbe:
        probe = _HungProbe(*args, **kwargs)
        probes.append(probe)
        return probe

    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(agy_probe.subprocess, "Popen", hung_popen)
    monkeypatch.setattr(cli_common.os, "killpg", lambda pgid, sig: killed.append((pgid, sig)))
    cli = tmp_path / "agy-hung"
    cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    cli.chmod(0o755)
    with pytest.raises(ProviderConfigError, match="did not run"):
        antigravity_version(str(cli))
    (probe,) = probes
    assert probe.kwargs["start_new_session"] is True
    assert killed == [(4242, signal.SIGKILL)]
    assert probe.communicate_calls == 2


def test_probe_tolerates_kill_race_on_already_exited_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A group that exited before the SIGKILL still yields the original probe timeout.

    ``killpg`` raises :class:`ProcessLookupError` when the group is already
    gone; the probe logs it, drains, and raises the ``TimeoutExpired`` of the
    first ``communicate``, its documented error.
    """
    probes: list[_HungProbe] = []

    def hung_popen(*args: Any, **kwargs: Any) -> _HungProbe:
        probe = _HungProbe(*args, **kwargs)
        probes.append(probe)
        return probe

    def group_already_gone(pgid: int, sig: int) -> None:
        raise ProcessLookupError(f"no process group {pgid} for signal {sig}")

    monkeypatch.setattr(agy_probe.subprocess, "Popen", hung_popen)
    monkeypatch.setattr(cli_common.os, "killpg", group_already_gone)
    with pytest.raises(subprocess.TimeoutExpired) as raised:
        agy_probe.run_in_own_session(["agy", "--version"], env={}, cwd=str(tmp_path), timeout_s=1.5)
    assert raised.value.cmd == ["agy", "--version"]
    assert raised.value.timeout == 1.5
    (probe,) = probes
    assert probe.communicate_calls == 2


def _process_state(pid: int) -> str:
    """Return the ``/proc`` state letter of ``pid`` (``Z`` once killed but not yet reaped).

    A killed orphan stays visible to ``os.kill(pid, 0)`` until its new parent
    reaps it, which a busy subreaper can delay; the state letter tells the
    two apart. Returns ``"unknown"`` where ``/proc`` is absent or the process
    is reaped mid-read.
    """
    stat_path = f"/proc/{pid}/stat"
    try:
        with open(stat_path, encoding="utf-8") as stat:
            raw = stat.read()
    except (FileNotFoundError, ProcessLookupError) as exc:
        _log.info("no /proc entry for %s: %s", pid, exc)
        return "unknown"
    return raw.rsplit(")", 1)[1].split()[0]


@pytest.mark.skipif(os.name != "posix", reason="process groups are POSIX only")
def test_hung_version_probe_leaves_no_grandchild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real hung ``agy`` that forked a sleeper leaves no process behind after the timeout."""
    pid_file = tmp_path / "grandchild.pid"
    cli = tmp_path / "agy-forks"
    cli.write_text(
        f"#!/bin/sh\nsleep 120 &\necho $! > '{pid_file}'\nsleep 120\n",
        encoding="utf-8",
    )
    cli.chmod(0o755)
    monkeypatch.setattr(select, "LOGIN_PROBE_TIMEOUT_S", 3.0)
    with pytest.raises(ProviderConfigError, match="did not run") as raised:
        antigravity_version(str(cli))
    assert isinstance(raised.value.__cause__, subprocess.TimeoutExpired)
    if not pid_file.exists():
        pytest.fail(f"the fake agy never wrote {pid_file.name} before the 3 s probe timeout")
    grandchild = int(pid_file.read_text(encoding="utf-8").strip())
    deadline = time.monotonic() + 2.0
    gone = False
    state = "unknown"
    while not gone and time.monotonic() < deadline:
        try:
            os.kill(grandchild, 0)
        except ProcessLookupError as exc:
            _log.info("grandchild %s is gone: %s", grandchild, exc)
            gone = True
        else:
            state = _process_state(grandchild)
            gone = state == "Z"
            time.sleep(0.05)
    if not gone:
        os.kill(grandchild, signal.SIGKILL)
    assert gone, f"grandchild {grandchild} survived the timed-out version probe (state {state})"


@pytest.mark.skipif(os.name != "posix", reason="setsid is POSIX only")
def test_probe_returns_when_a_setsid_helper_holds_the_pipes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A helper outside the killed group, holding stdout open, cannot block the probe."""
    pid_file = tmp_path / "escaped.pid"
    cli = tmp_path / "agy-escapes"
    cli.write_text(
        f"#!/bin/sh\nsetsid sh -c 'echo $$ > \"{pid_file}\"; exec sleep 120' &\nsleep 120\n",
        encoding="utf-8",
    )
    cli.chmod(0o755)
    monkeypatch.setattr(agy_probe, "KILL_DRAIN_TIMEOUT_S", 0.5)
    started = time.monotonic()
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            agy_probe.run_agy_version_probe(str(cli), timeout_s=0.5)
        elapsed = time.monotonic() - started
    finally:
        pid_deadline = time.monotonic() + 2.0
        while not pid_file.exists() and time.monotonic() < pid_deadline:
            time.sleep(0.05)
        if pid_file.exists():
            escaped = int(pid_file.read_text(encoding="utf-8").strip())
            try:
                os.kill(escaped, signal.SIGKILL)
            except ProcessLookupError as exc:
                _log.info("escaped helper %s already gone: %s", escaped, exc)
    assert elapsed < 4.0, f"probe blocked {elapsed:.1f}s on a pipe held by an escaped helper"


def test_version_probe_runs_once_on_each_route_path(
    clone: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both the readiness check and the provider build run ``agy --version`` exactly once."""
    cli, _ = write_fake_agy(tmp_path / "bin", version="1.5.10")
    monkeypatch.setenv("REPOACH_ANTIGRAVITY_CLI_PATH", str(cli))
    version_log = cli.parent / "agy_version_calls.jsonl"
    require_provider_ready(clone)
    assert len(read_calls(version_log)) == 1
    build_direct_provider(resolve_route(clone), timeout_s=5.0)
    assert len(read_calls(version_log)) == 2


@pytest.mark.parametrize(
    "exc",
    [
        pytest.param(ProcessLookupError(errno.ESRCH, "No such process"), id="esrch"),
        pytest.param(FileNotFoundError(errno.ENOENT, "No such file or directory"), id="enoent"),
    ],
)
def test_process_state_treats_proc_stat_read_race_as_unknown(
    monkeypatch: pytest.MonkeyPatch, exc: OSError
) -> None:
    """``_process_state`` returns ``"unknown"`` on ENOENT or mid-read ESRCH."""
    original_open = builtins.open

    class MidReadGone:
        def __enter__(self) -> MidReadGone:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def read(self) -> str:
            raise exc

    def fail_on_proc_stat(file: object, *args: object, **kwargs: object) -> object:
        if file == "/proc/999999/stat":
            if isinstance(exc, ProcessLookupError):
                return MidReadGone()
            raise exc
        return original_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", fail_on_proc_stat)
    assert _process_state(999999) == "unknown"
