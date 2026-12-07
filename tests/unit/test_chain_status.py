"""Unit tests for chain-status digest (SP-CHAIN-STATUS-DIGEST).

Uses ``httpx.AsyncClient(transport=httpx.MockTransport(...))`` as the
truthful boundary fake for /health and credits — no monkeypatching of repoach code.
"""

from __future__ import annotations

import json
import os
import socket
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from repoach.cli.chain_status import build_chain_status
from repoach.cli.main import app
from repoach.health.model_health import (
    STATUS_EMPTY,
    STATUS_ERROR,
    STATUS_OK,
    STATUS_SKIPPED,
    STATUS_SLOW,
    ModelHealth,
)
from repoach.health.store import record_probes
from repoach.llm_proxy.config.settings import Settings


@contextmanager
def _unreachable_proxy_url() -> Iterator[str]:
    """Yield a loopback URL whose port is bound but never listening.

    Connections are refused, and no other process can take the port while
    the socket stays open.
    """
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        yield f"http://127.0.0.1:{reserved.getsockname()[1]}"


def _make_handler(
    *,
    health_status: int = 200,
    health_body: object = None,
    credits_status: int = 200,
    credits_body: object = None,
    credits_raises: Exception | None = None,
    health_raises: Exception | None = None,
    requested_urls: list[str] | None = None,
):
    """Build an httpx MockTransport handler with configurable responses."""

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if requested_urls is not None:
            requested_urls.append(url)
        if health_raises is not None and "/health" in url and "openrouter" not in url:
            raise health_raises
        if "/health" in url and "openrouter" not in url:
            return httpx.Response(health_status, json=health_body, request=request)
        if credits_raises is not None:
            raise credits_raises
        return httpx.Response(credits_status, json=credits_body, request=request)

    return handler


def _make_client(**kwargs: object) -> httpx.AsyncClient:
    """Build an AsyncClient backed by MockTransport with the given handler."""
    return httpx.AsyncClient(transport=httpx.MockTransport(_make_handler(**kwargs)))


def _settings(monkeypatch: pytest.MonkeyPatch, **overrides: object) -> Settings:
    """Build a Settings instance with explicit overrides for tier chains.

    Sets env vars via *monkeypatch* so ``chains.env`` cannot shadow
    caller-supplied values; ``Settings()`` reads env vars at
    construction time.
    """
    monkeypatch.setenv("MODEL_OPUS", "")
    monkeypatch.setenv("MODEL_SONNET", "")
    monkeypatch.setenv("MODEL_HAIKU", "")
    monkeypatch.setenv("REPOACH_OPENROUTER_API_KEY", "")
    monkeypatch.setenv("REPOACH_CREDITS_FLOOR_USD", "2.0")
    for key, value in overrides.items():
        monkeypatch.setenv(key, str(value) if value is not None else "")
    return Settings()


def _record_sonnet_probes(
    db_path: Path,
    ok: int = 0,
    slow: int = 0,
    error: int = 0,
    empty: int = 0,
    skipped: int = 0,
    *,
    slow_latency_s: float = 10.0,
) -> None:
    """Seed sonnet-tier probe rows into the SQLite DB."""
    probes: list[ModelHealth] = []
    for _ in range(ok):
        probes.append(ModelHealth("sonnet", "nvidia_nim/sonnet-model", STATUS_OK, 1.5, 2, "ok"))
    for i in range(slow):
        lat = slow_latency_s + i
        probes.append(ModelHealth("sonnet", "nvidia_nim/sonnet-model", STATUS_SLOW, lat, 3, "slow"))
    for _ in range(error):
        probes.append(
            ModelHealth(
                "sonnet",
                "nvidia_nim/sonnet-model",
                STATUS_ERROR,
                None,
                0,
                "http=500",
            )
        )
    for _ in range(empty):
        probes.append(
            ModelHealth(
                "sonnet",
                "nvidia_nim/sonnet-model",
                STATUS_EMPTY,
                0.8,
                0,
                "http=200",
            )
        )
    for _ in range(skipped):
        probes.append(
            ModelHealth(
                "sonnet",
                "open_router/some-model",
                STATUS_SKIPPED,
                None,
                0,
                "non-NIM head",
            )
        )
    if probes:
        record_probes(db_path, probes, recorded_at=datetime.now(UTC))


async def test_nominal_tier_mix_and_avg_slow_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """5 ok / 2 slow / 2 error / 1 empty sonnet rows produce the exact mix and avg slow."""
    db = tmp_path / "test.db"
    _record_sonnet_probes(db, ok=5, slow=2, error=2, empty=1)

    client = _make_client(
        health_body={"status": "healthy", "breaker": []},
        credits_body={"data": {"total_credits": 20.0, "total_usage": 19.5}},
    )
    settings = _settings(
        monkeypatch,
        MODEL_SONNET="nvidia_nim/sonnet-model",
        REPOACH_OPENROUTER_API_KEY="test-key",
    )

    result = await build_chain_status(
        str(db), 24.0, proxy_url="http://127.0.0.1:8082", client=client, settings=settings
    )

    assert "50% ok · 20% slow · 30% err" in result
    assert "n=10" in result
    assert "avg slow 10.5s" in result
    assert "head=nvidia_nim/sonnet-model" in result


async def test_unmonitored_head_warning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A non-NIM sonnet head renders UNMONITORED."""
    db = tmp_path / "test.db"

    client = _make_client(
        health_body={"status": "healthy", "breaker": []},
        credits_body={"data": {"total_credits": 20.0, "total_usage": 0.0}},
    )
    settings = _settings(
        monkeypatch,
        MODEL_SONNET="open_router/anthropic/claude-sonnet-4-20250514",
        REPOACH_OPENROUTER_API_KEY="test-key",
    )

    result = await build_chain_status(
        str(db), 24.0, proxy_url="http://127.0.0.1:8082", client=client, settings=settings
    )

    assert "head=open_router/anthropic/claude-sonnet-4-20250514" in result
    assert "UNMONITORED (probe skips non-NIM heads)" in result


async def test_breaker_mapping_chained_and_unchained(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A /health snapshot with chained and unchained refs renders on their respective lines."""
    db = tmp_path / "test.db"

    breaker_payload = [
        {
            "ref": "nvidia_nim/sonnet-degraded",
            "reason": "provider_400",
            "ttl_remaining_s": 15120.0,
            "consecutive_failures": 7,
        },
        {
            "ref": "nvidia_nim/unchained-model",
            "reason": "timeout",
            "ttl_remaining_s": 90.0,
            "consecutive_failures": 2,
        },
    ]
    client = _make_client(
        health_body={"status": "healthy", "breaker": breaker_payload},
        credits_body={"data": {"total_credits": 20.0, "total_usage": 0.0}},
    )
    settings = _settings(
        monkeypatch,
        model_sonnet="nvidia_nim/sonnet-degraded,claude_code/sonnet",
        REPOACH_OPENROUTER_API_KEY="test-key",
    )

    result = await build_chain_status(
        str(db), 24.0, proxy_url="http://127.0.0.1:8082", client=client, settings=settings
    )

    assert "  breaker: sonnet nvidia_nim/sonnet-degraded" in result
    assert "  breaker (unchained): nvidia_nim/unchained-model" in result


async def test_credits_none_renders_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A credits fetch returning None renders 'credits: unavailable'."""
    db = tmp_path / "test.db"

    client = _make_client(
        health_body={"status": "healthy", "breaker": []},
        credits_status=500,
        credits_body={},
    )
    settings = _settings(
        monkeypatch,
        model_sonnet="nvidia_nim/sonnet-model",
        REPOACH_OPENROUTER_API_KEY="test-key",
    )

    result = await build_chain_status(
        str(db), 24.0, proxy_url="http://127.0.0.1:8082", client=client, settings=settings
    )

    assert "  credits: unavailable" in result


BUDGET_LINE = "spent 0.25 / 1.00 USD, 25 %, since 2026-11-15"
UNCHAINED_TRIP = {
    "ref": "nvidia_nim/unchained-model",
    "reason": "timeout",
    "ttl_remaining_s": 90.0,
    "consecutive_failures": 2,
}


async def test_chain_status_prints_budget_line_when_health_reports_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SP-ANTHROPIC-BUDGET-GUARD D7: the /health budget line follows ``proxy: reachable``."""
    client = _make_client(
        health_body={"status": "healthy", "breaker": [], "budget": {"line": BUDGET_LINE}},
        credits_body={"data": {"total_credits": 20.0, "total_usage": 0.0}},
    )
    settings = _settings(monkeypatch, MODEL_SONNET="nvidia_nim/sonnet-model")

    result = await build_chain_status(
        str(tmp_path / "test.db"),
        24.0,
        proxy_url="http://127.0.0.1:8082",
        client=client,
        settings=settings,
    )

    lines = result.splitlines()
    proxy_at = lines.index("  proxy: reachable")
    assert lines[proxy_at + 1] == f"  budget:  {BUDGET_LINE}"


@pytest.mark.parametrize(
    "budget", ["spent 0.25 / 1.00 USD", [BUDGET_LINE], {}, {"line": ""}], ids=repr
)
async def test_chain_status_ignores_a_non_dict_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, budget: object
) -> None:
    """A malformed /health ``budget`` prints no budget line and the breaker lines still render."""
    client = _make_client(
        health_body={"status": "healthy", "breaker": [UNCHAINED_TRIP], "budget": budget},
        credits_body={"data": {"total_credits": 20.0, "total_usage": 0.0}},
    )
    settings = _settings(monkeypatch, MODEL_SONNET="nvidia_nim/sonnet-model")

    result = await build_chain_status(
        str(tmp_path / "test.db"),
        24.0,
        proxy_url="http://127.0.0.1:8082",
        client=client,
        settings=settings,
    )

    assert "  proxy: reachable" in result
    assert "budget:" not in result
    assert "  breaker (unchained): nvidia_nim/unchained-model" in result


def test_cli_argv_parsing_and_exit_zero(tmp_path: Path) -> None:
    """--window-hours, --db-path, --proxy-url are accepted; exit 0 always."""
    db = tmp_path / "test.db"
    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "chain-status",
            "--window-hours",
            "6",
            "--db-path",
            str(db),
            "--proxy-url",
            "http://127.0.0.1:9099",
        ],
        env={**os.environ, "REPOACH_OPENROUTER_API_KEY": ""},
    )
    assert result.exit_code == 0, f"expected exit 0, got {result.exit_code}; stderr={result.stderr}"


def test_cli_degradation_matrix_unreachable_proxy_and_empty_db(tmp_path: Path) -> None:
    """Unbound proxy + empty db → exit 0, degradation lines rendered, no traceback.

    The three tier chains are pinned to NIM heads so the degradation
    matrix (unreachable proxy, no probes in window) is exercised
    independently of whatever ``chains.env`` currently heads each tier
    with: a non-NIM head short-circuits to ``UNMONITORED`` before the
    probe lookup. That loss of monitoring for non-NIM heads (the
    ``anthropic`` heads today) is tracked in ``docs/tech_debt.md`` row 111.
    """
    db = tmp_path / "nonexistent"
    runner = CliRunner()
    with _unreachable_proxy_url() as proxy_url:
        result = runner.invoke(
            app,
            [
                "chain-status",
                "--proxy-url",
                proxy_url,
                "--db-path",
                str(db),
            ],
            env={
                **os.environ,
                "REPOACH_OPENROUTER_API_KEY": "",
                "MODEL_OPUS": "nvidia_nim/z-ai/glm-5.2",
                "MODEL_SONNET": "nvidia_nim/deepseek-ai/deepseek-v4-pro",
                "MODEL_HAIKU": "nvidia_nim/z-ai/glm-5.2",
            },
        )
    assert result.exit_code == 0, f"expected exit 0, got {result.exit_code}; stderr={result.stderr}"
    assert "proxy: unreachable" in result.stdout
    assert "no probes in window" in result.stdout
    assert "Traceback" not in result.stderr


def test_cli_proxy_url_default_resolves_from_settings_port(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """--proxy-url omitted resolves the breaker-fetch target from
    ``settings.host``/``settings.port`` rather than the stale ``:8082``
    literal default.
    """
    db = tmp_path / "test.db"
    requested_urls: list[str] = []
    real_async_client = httpx.AsyncClient

    def _mock_async_client(*_args: object, **_kwargs: object) -> httpx.AsyncClient:
        return real_async_client(
            transport=httpx.MockTransport(
                _make_handler(
                    health_body={"status": "healthy", "breaker": []},
                    credits_body={"data": {"total_credits": 20.0, "total_usage": 0.0}},
                    requested_urls=requested_urls,
                )
            )
        )

    monkeypatch.setattr("repoach.cli.chain_status.httpx.AsyncClient", _mock_async_client)

    runner = CliRunner()
    result = runner.invoke(
        app,
        ["chain-status", "--db-path", str(db)],
        env={**os.environ, "REPOACH_PROXY_PORT": "9321", "REPOACH_OPENROUTER_API_KEY": ""},
    )

    assert result.exit_code == 0, f"expected exit 0, got {result.exit_code}; stderr={result.stderr}"
    assert requested_urls, "expected the digest to have issued at least one request"
    assert any("http://127.0.0.1:9321" in url for url in requested_urls)
    assert not any(":8082" in url for url in requested_urls)


def test_cli_proxy_url_explicit_wins_over_settings_port(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An explicit ``--proxy-url`` still wins verbatim regardless of
    ``settings.port``.
    """
    db = tmp_path / "test.db"
    requested_urls: list[str] = []
    real_async_client = httpx.AsyncClient

    def _mock_async_client(*_args: object, **_kwargs: object) -> httpx.AsyncClient:
        return real_async_client(
            transport=httpx.MockTransport(
                _make_handler(
                    health_body={"status": "healthy", "breaker": []},
                    credits_body={"data": {"total_credits": 20.0, "total_usage": 0.0}},
                    requested_urls=requested_urls,
                )
            )
        )

    monkeypatch.setattr("repoach.cli.chain_status.httpx.AsyncClient", _mock_async_client)

    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "chain-status",
            "--db-path",
            str(db),
            "--proxy-url",
            "http://explicit-host:7777",
        ],
        env={**os.environ, "REPOACH_PROXY_PORT": "9321", "REPOACH_OPENROUTER_API_KEY": ""},
    )

    assert result.exit_code == 0, f"expected exit 0, got {result.exit_code}; stderr={result.stderr}"
    assert requested_urls, "expected the digest to have issued at least one request"
    assert any("http://explicit-host:7777" in url for url in requested_urls)
    assert not any(":9321" in url for url in requested_urls)


def test_cli_degradation_matrix_anthropic_head_unreachable_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SP-CI-PROVIDER-KEYS-PROXY-ONLY AC7: anthropic heads + blanked
    REPOACH_ANTHROPIC_API_KEY + unreachable proxy → exit 0 with explicit
    degradation lines (no traceback).
    """
    db = tmp_path / "nonexistent"
    runner = CliRunner()
    with _unreachable_proxy_url() as proxy_url:
        result = runner.invoke(
            app,
            [
                "chain-status",
                "--proxy-url",
                proxy_url,
                "--db-path",
                str(db),
            ],
            env={
                **os.environ,
                "REPOACH_OPENROUTER_API_KEY": "",
                "REPOACH_ANTHROPIC_API_KEY": "",
                "MODEL_OPUS": "anthropic/claude-opus-5-5,claude_code/opus",
                "MODEL_SONNET": "anthropic/claude-sonnet-5-5,claude_code/sonnet",
                "MODEL_HAIKU": "anthropic/claude-haiku-5-5,claude_code/haiku",
            },
        )
    assert result.exit_code == 0, f"expected exit 0, got {result.exit_code}; stderr={result.stderr}"
    assert "proxy: unreachable" in result.stdout
    # Each tier shows the anthropic head as UNMONITORED (non-NIM)
    # and the proxy as unreachable, with no traceback
    assert "no probes recorded" in result.stdout
    assert "Traceback" not in result.stderr
    # Check that all three tiers render with explicit UNMONITORED degradation
    tier_lines = {line.split()[0]: line for line in result.stdout.splitlines() if " head=" in line}
    assert sorted(tier_lines) == ["haiku", "opus", "sonnet"]
    for tier, line in tier_lines.items():
        assert f"head=anthropic/claude-{tier}-5-5" in line
        assert "UNMONITORED" in line


_REPO = Path(__file__).resolve().parents[2]
_SETTINGS = _REPO / ".claude" / "settings.json"


def test_session_start_hook_includes_chain_status_command() -> None:
    """The tracked settings.json SessionStart hooks must contain a
    chain-status command guarded by ``|| true`` for fail-open semantics.
    """
    doc = json.loads(_SETTINGS.read_text(encoding="utf-8"))

    session_start = doc["hooks"]["SessionStart"]
    assert isinstance(session_start, list)
    assert len(session_start) > 0

    all_commands = [
        hook.get("command", "") for entry in session_start for hook in entry.get("hooks", [])
    ]
    chain_cmds = [c for c in all_commands if "chain-status" in c]
    assert len(chain_cmds) > 0, "SessionStart hooks must include a chain-status command"
    for cmd in chain_cmds:
        assert "|| true" in cmd, f"chain-status hook must be fail-open with || true, got: {cmd!r}"
