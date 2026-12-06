"""The gateway skips a metered hop past the budget and names who served instead (SP-ANTHROPIC-BUDGET-GUARD G3).

The real gateway app (``create_app``) walks a two-hop chain,
``anthropic/claude-opus-5-5`` then ``claude_code/opus``, over fake
providers that count their requests; ``/v1/agent`` answers as it does to
a review.  No network, no key, no spend.
"""

from __future__ import annotations

import asyncio
import calendar
import json
import re
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from loguru import logger

from repoach.agent_engine import adapters
from repoach.agent_engine.adapters import ProxyGatewayClient
from repoach.core import config as core_config
from repoach.llm.capability import CapabilityTier
from repoach.llm_proxy.api import dependencies
from repoach.llm_proxy.api.app import create_app
from repoach.llm_proxy.api.model_router import ResolvedModel
from repoach.llm_proxy.api.models.agent_v1 import Message as AgentMessage
from repoach.llm_proxy.api.models.anthropic import Message as AnthropicMessage
from repoach.llm_proxy.api.models.anthropic import MessagesRequest
from repoach.llm_proxy.api.services import ClaudeProxyService
from repoach.llm_proxy.config.settings import Settings as ProxySettings
from repoach.llm_proxy.config.settings import get_settings
from repoach.llm_proxy.providers.anthropic_messages import AnthropicMessagesTransport
from repoach.llm_proxy.providers.base import BaseProvider, ProviderConfig
from repoach.llm_proxy.providers.exceptions import (
    APIError,
    AuthenticationError,
    OutputCapExceededError,
    UpstreamStatusError,
)
from repoach.llm_proxy.providers.rate_limit import GlobalRateLimiter
from repoach.llm_proxy.providers.registry import ProviderRegistry
from repoach.llm_proxy.routing import reset_breaker
from repoach.llm_proxy.routing.budget_gate import DEFAULT_HOST, BudgetDispatchGuard
from repoach.providers import prices as prices_module
from repoach.providers.budget import (
    REFUSAL_BUDGET_EXHAUSTED,
    REFUSAL_ERRORS,
    REFUSAL_LEDGER_UNWRITABLE,
    REFUSAL_UNPRICED_MODEL,
    BudgetRefusedError,
    admit,
    budget_state,
    load_budget_config,
    recent_spend,
    request_prompt_tokens,
    reset_budget_process_state,
)
from repoach.providers.prices import PRICES_READ_ON, price_row
from tests.provider_fakes import FakeAnthropicServer
from tests.unit.test_universal_install import _repo

SINCE = date(2026, 11, 15)
WALK_MODEL = "claude-opus-5-5"
"""The metered model of :func:`_walk`'s one-hop chain."""
FALLBACK_LINE = re.compile(
    r"^budget exhausted: \d+\.\d\d of \d+\.\d\d USD since \d{4}-\d{2}-\d{2}; "
    r"reviewed on the subscription \(claude_code/opus\)$"
)


def _sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


class FakeRegistry:
    """Stands for the gateway's provider registry: a fixed provider per id."""

    def __init__(self, providers: dict[str, BaseProvider]) -> None:
        self._providers = providers

    def is_cached(self, provider_id: str) -> bool:
        return provider_id in self._providers

    def get(self, provider_id: str, _settings: Any) -> BaseProvider:
        return self._providers[provider_id]

    async def cleanup(self) -> None:
        return None


class CountingProvider(BaseProvider):
    """Answers every request with one text block and the given usage; counts the requests.

    ``base_url`` stands for the transport's API root, so a candidate can
    be metered by host under a provider name other than ``anthropic`` (0.14).
    """

    SUPPORTS_NATIVE_TOOLS: bool = True

    def __init__(
        self, text: str, *, input_tokens: int, output_tokens: int, base_url: str = ""
    ) -> None:
        super().__init__(ProviderConfig(api_key="x"))
        self._base_url = base_url
        self.text = text
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.requests = 0

    async def cleanup(self) -> None:
        return None

    async def stream_response(
        self, request: Any, input_tokens: int = 0, *, request_id: str | None = None
    ) -> AsyncIterator[str]:
        self.requests += 1
        yield _sse(
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": "m",
                    "type": "message",
                    "role": "assistant",
                    "content": [],
                    "model": str(request.model),
                    "stop_reason": None,
                    "usage": {"input_tokens": self.input_tokens, "output_tokens": 0},
                },
            },
        )
        yield _sse(
            "content_block_start",
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text"}},
        )
        yield _sse(
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": self.text},
            },
        )
        yield _sse("content_block_stop", {"type": "content_block_stop", "index": 0})
        yield _sse(
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn"},
                "usage": {"output_tokens": self.output_tokens},
            },
        )
        yield _sse("message_stop", {"type": "message_stop"})


@pytest.fixture
def gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> Iterator[dict[str, Any]]:
    reset_breaker()
    reset_budget_process_state()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg_config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    for name in ("REPOACH_BUDGET_DB_PATH", "REPOACH_BUDGET_WARN_RATIO", "REPOACH_BUDGET_USD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("REPOACH_BUDGET_SINCE", SINCE.isoformat())
    monkeypatch.setenv("REPOACH_ANTHROPIC_AUTH_TOKEN", "test-token")
    monkeypatch.setenv("MODEL_OPUS", "anthropic/claude-opus-5-5,claude_code/opus")
    repo = _repo(tmp_path / "clone")
    monkeypatch.chdir(repo)
    monkeypatch.setattr(core_config, "_settings", None)
    get_settings.cache_clear()
    request.addfinalizer(get_settings.cache_clear)
    request.addfinalizer(reset_budget_process_state)
    state_db = tmp_path / "gateway-state.db"
    monkeypatch.setattr(get_settings(), "anthropic_auth_token", "test-token")
    monkeypatch.setattr(get_settings(), "breaker_probe_seed_db", str(state_db))
    monkeypatch.setattr(get_settings(), "breaker_state_persist_enabled", False)
    metered = CountingProvider("metered answer", input_tokens=1000, output_tokens=100)
    tail = CountingProvider("subscription answer", input_tokens=1000, output_tokens=100)
    events: list[dict[str, Any]] = []
    sink = logger.add(
        lambda message: events.append(
            dict(message.record["extra"]) | {"event": message.record["message"]}
        )
    )
    request.addfinalizer(lambda: logger.remove(sink))
    yield {"repo": repo, "state_db": state_db, "metered": metered, "tail": tail, "events": events}


def _ask(context: dict[str, Any]) -> dict[str, Any]:
    app = create_app()
    with TestClient(app) as client:
        app.state.provider_registry = FakeRegistry(
            {"anthropic": context["metered"], "claude_code": context["tail"]}
        )
        response = client.post(
            "/v1/agent",
            json={
                "capability": "opus",
                "messages": [{"role": "user", "content": [{"type": "text", "text": "review"}]}],
                "max_tokens": 1000,
            },
            headers={"x-api-key": "test-token"},
        )
    assert response.status_code == 200, response.text
    return response.json()


def test_gateway_skips_anthropic_candidate_for_budget_exhausted_and_falls_to_the_subscription_named(
    gateway: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REPOACH_BUDGET_USD", "0.001")
    body = _ask(gateway)
    assert gateway["metered"].requests == 0
    assert gateway["tail"].requests == 1
    assert body["stop_reason"] == "end_turn"
    assert body["content"][0]["text"] == "subscription answer"
    metering = body["metering"]
    assert metering["refusal"] == "budget_exhausted"
    assert metering["served_by"] == "claude_code/opus"
    assert FALLBACK_LINE.match(metering["note"]), metering["note"]
    fallbacks = [e for e in gateway["events"] if e["event"] == "budget_exhausted_fallback"]
    assert len(fallbacks) == 1
    assert fallbacks[0]["served_by"] == "claude_code/opus"
    assert fallbacks[0]["note"] == metering["note"]


def test_refuse_setting_exhausts_the_chain_with_the_figures(
    gateway: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REPOACH_BUDGET_USD", "0.001")
    monkeypatch.setenv("REPOACH_BUDGET_ON_EXHAUSTED", "refuse")
    body = _ask(gateway)
    assert gateway["metered"].requests == 0
    assert gateway["tail"].requests == 0
    assert body["stop_reason"] == "error"
    assert body["error"]["code"] == "budget_exhausted"
    assert body["error"]["message"].startswith(
        f"budget exhausted: 0.00 of 0.00 USD since {SINCE.isoformat()}; next hop not taken"
    )


class _ClientShim:
    """Stands for ``httpx.Client(...)`` in the adapter: the open gateway test client."""

    def __init__(self, client: TestClient) -> None:
        self._client = client

    def __enter__(self) -> TestClient:
        return self._client

    def __exit__(self, *_exc: object) -> None:
        return None


@pytest.mark.parametrize("code", sorted(REFUSAL_ERRORS))
def test_each_refusal_under_refuse_reaches_the_client_as_its_named_error(
    gateway: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, code: str
) -> None:
    """Under ``refuse`` every refusal code crosses ``/v1/agent`` and the client raises its own class.

    Parametrised over every key of :data:`REFUSAL_ERRORS`, so a code missing
    from ``BUDGET_ERROR_CODES`` or from the ``AgentError.code`` literal fails
    its case.

    The real gateway app answers the real :class:`ProxyGatewayClient`;
    ``budget_exhausted`` from a budget of 0.001, ``unpriced_model`` from a
    chain led by ``claude-haiku-5-5`` (no price row), and
    ``budget_ledger_unwritable`` from a spend table under a regular file.
    """
    monkeypatch.setenv("REPOACH_BUDGET_ON_EXHAUSTED", "refuse")
    monkeypatch.setenv("REPOACH_BUDGET_USD", "0.001" if code == REFUSAL_BUDGET_EXHAUSTED else "100")
    if code == REFUSAL_UNPRICED_MODEL:
        monkeypatch.setattr(
            get_settings(), "model_opus", "anthropic/claude-haiku-5-5,claude_code/opus"
        )
    if code == REFUSAL_LEDGER_UNWRITABLE:
        blocker = tmp_path / "not-a-directory"
        blocker.write_text("a regular file")
        monkeypatch.setenv("REPOACH_BUDGET_DB_PATH", str(blocker / "spend.db"))
    app = create_app()
    with TestClient(app) as client:
        app.state.provider_registry = FakeRegistry(
            {"anthropic": gateway["metered"], "claude_code": gateway["tail"]}
        )
        monkeypatch.setattr(adapters.httpx, "Client", lambda **_kw: _ClientShim(client))
        gateway_client = ProxyGatewayClient(
            base_url="http://testserver", api_key="test-token", timeout_s=30.0
        )
        with pytest.raises(BudgetRefusedError) as raised:
            gateway_client.call(
                capability=CapabilityTier.OPUS,
                system=None,
                messages=[
                    AgentMessage.model_validate(
                        {"role": "user", "content": [{"type": "text", "text": "review"}]}
                    )
                ],
                tools=[],
                max_tokens=1000,
                temperature=0.0,
            )
    assert type(raised.value) is REFUSAL_ERRORS[code]
    assert (gateway["metered"].requests, gateway["tail"].requests) == (0, 0)


def test_metered_total_keeps_counting_after_the_fallback(
    gateway: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REPOACH_BUDGET_USD", "0.025")
    first = _ask(gateway)
    assert gateway["metered"].requests == 1
    cost = Decimal(1000 * 4 + 100 * 20) / Decimal(1_000_000)
    assert first["metering"]["cost_usd"] == str(cost)
    assert first["metering"]["budget"]["spent_usd"] == "0.01"
    assert "refusal" not in first["metering"] or first["metering"]["refusal"] is None

    second = _ask(gateway)
    assert gateway["metered"].requests == 1
    assert gateway["tail"].requests == 1
    assert second["metering"]["refusal"] == "budget_exhausted"
    assert second["metering"]["note"].startswith("budget exhausted: 0.01 of 0.03 USD since")

    third = _ask(gateway)
    assert gateway["metered"].requests == 1
    assert third["metering"]["refusal"] == "budget_exhausted"
    config = load_budget_config(gateway["repo"], gateway["state_db"])
    assert budget_state(config).spent_usd == cost


def _ask_with_registry(
    gateway: dict[str, Any], providers: dict[str, BaseProvider], monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """POST one ``/v1/agent`` turn over the given provider ids and return the JSON body."""
    app = create_app()
    with TestClient(app) as client:
        app.state.provider_registry = FakeRegistry(providers)
        response = client.post(
            "/v1/agent",
            json={
                "capability": "opus",
                "messages": [{"role": "user", "content": [{"type": "text", "text": "review"}]}],
                "max_tokens": 1000,
            },
            headers={"x-api-key": "test-token"},
        )
    assert response.status_code == 200, response.text
    return response.json()


def test_a_renamed_provider_at_the_anthropic_host_is_refused_when_the_budget_is_exhausted(
    gateway: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """0.14, #340: a generic provider pointed at api.anthropic.com is metered like anthropic/*."""
    monkeypatch.setenv("REPOACH_BUDGET_USD", "0.001")
    monkeypatch.setattr(
        get_settings(), "model_opus", "openai_compatible/claude-opus-5-5,claude_code/opus"
    )
    renamed = CountingProvider(
        "renamed answer",
        input_tokens=1000,
        output_tokens=100,
        base_url="https://api.anthropic.com/v1",
    )
    body = _ask_with_registry(
        gateway, {"openai_compatible": renamed, "claude_code": gateway["tail"]}, monkeypatch
    )
    assert renamed.requests == 0
    assert gateway["tail"].requests == 1
    assert body["content"][0]["text"] == "subscription answer"
    assert body["metering"]["refusal"] == "budget_exhausted"
    assert body["metering"]["served_by"] == "claude_code/opus"
    assert FALLBACK_LINE.match(body["metering"]["note"]), body["metering"]["note"]
    fallbacks = [e for e in gateway["events"] if e["event"] == "budget_exhausted_fallback"]
    assert len(fallbacks) == 1
    assert fallbacks[0]["served_by"] == "claude_code/opus"


def test_a_provider_at_another_host_is_dispatched_without_metering(
    gateway: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """0.14: a provider whose base URL is not a metered host is not metered, whatever its name."""
    monkeypatch.setenv("REPOACH_BUDGET_USD", "0.001")
    monkeypatch.setattr(
        get_settings(), "model_opus", "openai_compatible/claude-opus-5-5,claude_code/opus"
    )
    other = CountingProvider(
        "other answer",
        input_tokens=1000,
        output_tokens=100,
        base_url="https://api.example.com/v1",
    )
    body = _ask_with_registry(
        gateway, {"openai_compatible": other, "claude_code": gateway["tail"]}, monkeypatch
    )
    assert other.requests == 1
    assert gateway["tail"].requests == 0
    assert body["content"][0]["text"] == "other answer"
    metering = body.get("metering") or {}
    assert metering.get("refusal") is None
    config = load_budget_config(gateway["repo"], gateway["state_db"])
    assert recent_spend(config) == []


class StreamingToolProvider(BaseProvider):
    """Starts a tool call (so the peek hands the stream over), then ends as ``mode`` says.

    ``complete`` finishes the stream; ``hang`` waits forever after the tool
    call starts (a client disconnect or a cancel ends it); ``fail`` raises
    mid-stream; ``silent`` never sends a first byte (the peek times out).
    """

    SUPPORTS_NATIVE_TOOLS: bool = True

    def __init__(self, mode: str) -> None:
        super().__init__(ProviderConfig(api_key="x"))
        self.mode = mode
        self.requests = 0
        self.started = asyncio.Event()

    async def cleanup(self) -> None:
        return None

    async def stream_response(
        self, request: Any, input_tokens: int = 0, *, request_id: str | None = None
    ) -> AsyncIterator[str]:
        self.requests += 1
        if self.mode == "silent":
            await asyncio.sleep(3600)
        yield _sse(
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": "m",
                    "type": "message",
                    "role": "assistant",
                    "content": [],
                    "model": str(request.model),
                    "stop_reason": None,
                    "usage": {"input_tokens": 1000, "output_tokens": 1},
                },
            },
        )
        yield _sse(
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "tool_use", "id": "t", "name": "read", "input": {}},
            },
        )
        self.started.set()
        if self.mode == "hang":
            await asyncio.sleep(3600)
        if self.mode == "fail":
            raise RuntimeError("upstream dropped the stream mid-way")
        yield _sse("content_block_stop", {"type": "content_block_stop", "index": 0})
        yield _sse(
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": "tool_use"},
                "usage": {"output_tokens": 50},
            },
        )
        yield _sse("message_stop", {"type": "message_stop"})


def _walk_service(
    gateway: dict[str, Any], monkeypatch: pytest.MonkeyPatch, provider: BaseProvider
) -> ClaudeProxyService:
    monkeypatch.setenv("REPOACH_BUDGET_USD", "100")
    settings = ProxySettings(_env_file=None)
    monkeypatch.setattr(settings, "first_byte_deadline_s", 0.2)
    monkeypatch.setattr(settings, "breaker_state_persist_enabled", False)
    return ClaudeProxyService(
        settings=settings,
        provider_getter=lambda _provider_id: provider,
        token_counter=lambda *_args, **_kwargs: 0,
        dispatch_guard=BudgetDispatchGuard(str(gateway["state_db"])),
    )


def _walk(service: ClaudeProxyService) -> AsyncIterator[str]:
    request = MessagesRequest(
        model="claude-opus-4",
        max_tokens=1000,
        messages=[AnthropicMessage(role="user", content="review")],
    )
    chain = [
        ResolvedModel(
            original_model="claude-opus-4",
            provider_id="anthropic",
            provider_model="claude-opus-5-5",
            provider_model_ref="anthropic/claude-opus-5-5",
        )
    ]
    return service._stream_with_failover(request, chain, input_tokens=5)


def _rows(gateway: dict[str, Any]) -> list[Any]:
    return recent_spend(load_budget_config(gateway["repo"], gateway["state_db"]))


UPPER_BOUND_COST = Decimal(1000 * 4 + 1000 * 20) / Decimal(1_000_000)
"""The real prompt (1000 tokens) and ``max_tokens`` (1000) of output at Opus 5.5 prices."""


def test_a_complete_metered_stream_is_recorded_from_its_usage(
    gateway: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _walk_service(gateway, monkeypatch, StreamingToolProvider("complete"))

    async def drain() -> list[str]:
        return [chunk async for chunk in _walk(service)]

    chunks = asyncio.run(drain())
    assert any("repoach_metering" in chunk for chunk in chunks)
    (row,) = _rows(gateway)
    assert (row.input, row.output) == (1000, 50)
    assert "upper bound" not in row.price_source


def test_a_client_disconnect_mid_stream_still_records_the_spend(
    gateway: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _walk_service(gateway, monkeypatch, StreamingToolProvider("complete"))

    async def disconnect() -> None:
        stream = _walk(service)
        await stream.__anext__()
        await stream.aclose()

    asyncio.run(disconnect())
    (row,) = _rows(gateway)
    assert (row.input, row.output) == (1000, 1000)
    assert row.cost_usd == UPPER_BOUND_COST
    assert row.price_source.endswith("upper bound, call incomplete")


def test_a_cancelled_walk_still_records_the_spend(
    gateway: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = StreamingToolProvider("hang")
    service = _walk_service(gateway, monkeypatch, provider)

    async def cancel() -> None:
        async def consume() -> None:
            async for _chunk in _walk(service):
                pass

        task = asyncio.create_task(consume())
        await provider.started.wait()
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancel())
    (row,) = _rows(gateway)
    assert (row.input, row.output) == (request_prompt_tokens_of_the_walk(), 1000)
    assert row.price_source.endswith("upper bound, call incomplete")


def test_an_upstream_error_mid_stream_still_records_the_spend(
    gateway: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _walk_service(gateway, monkeypatch, StreamingToolProvider("fail"))

    async def drain() -> list[str]:
        return [chunk async for chunk in _walk(service)]

    chunks = asyncio.run(drain())
    assert any("chain_exhausted" in chunk for chunk in chunks)
    (row,) = _rows(gateway)
    assert row.output == 1000
    assert row.price_source.endswith("upper bound, call incomplete")


def test_a_peek_timeout_still_records_the_spend(
    gateway: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _walk_service(gateway, monkeypatch, StreamingToolProvider("silent"))

    async def drain() -> list[str]:
        return [chunk async for chunk in _walk(service)]

    chunks = asyncio.run(drain())
    assert any("chain_exhausted" in chunk for chunk in chunks)
    (row,) = _rows(gateway)
    assert row.input == request_prompt_tokens_of_the_walk()
    assert row.price_source.endswith("upper bound, call incomplete")


def _assert_released(gateway: dict[str, Any], *, max_tokens: int, host: str = DEFAULT_HOST) -> None:
    """Admit one more call into a budget with room for it alone, so any estimate still held refuses it."""
    config = load_budget_config(gateway["repo"], gateway["state_db"])
    on = datetime.now(UTC).date()
    row = price_row(host, WALK_MODEL, on=on)
    assert row is not None
    room = Decimal(max_tokens) * row.output_per_mtok / Decimal(1_000_000)
    tight = config.model_copy(update={"budget_usd": budget_state(config).spent_usd + room})
    admit(tight, host=host, model=WALK_MODEL, prompt_tokens=0, max_tokens=max_tokens, on=on)


def _error_event(status: int) -> str:
    """The in-band error event the Messages transport yields for an upstream status (it never raises)."""
    return _sse(
        "error",
        {
            "type": "error",
            "error": {"type": "api_error", "message": "fake refusal", "status_code": status},
        },
    )


class FailingProvider(StreamingToolProvider):
    """Fails its request the way ``failure`` says: an in-band status, a raised error, or tokens then a status."""

    def __init__(self, failure: int | BaseException | tuple[int, int]) -> None:
        super().__init__("complete")
        self.failure = failure

    async def stream_response(
        self, request: Any, input_tokens: int = 0, *, request_id: str | None = None
    ) -> AsyncIterator[str]:
        self.requests += 1
        failure = self.failure
        if isinstance(failure, BaseException):
            raise failure
        if isinstance(failure, tuple):
            reported, failure = failure
            yield _sse(
                "message_start",
                {
                    "type": "message_start",
                    "message": {
                        "id": "m",
                        "type": "message",
                        "role": "assistant",
                        "content": [],
                        "model": str(request.model),
                        "stop_reason": None,
                        "usage": {"input_tokens": reported, "output_tokens": 0},
                    },
                },
            )
        yield _error_event(failure)


@pytest.mark.parametrize(
    ("failure", "billed_input"),
    [
        (400, None),
        (401, None),
        (404, None),
        (429, None),
        (500, "estimate"),
        (529, "estimate"),
        (UpstreamStatusError(400), None),
        (APIError("x", status_code=503), "estimate"),
        (OutputCapExceededError("reply past its cap"), "estimate"),
        ((1000, 400), 1000),
    ],
    ids=[
        "in-band-400",
        "in-band-401",
        "in-band-404",
        "in-band-429",
        "in-band-500",
        "in-band-529",
        "raised-400",
        "raised-503",
        "output-cap",
        "tokens-then-400",
    ],
)
def test_upstream_4xx_releases_hold_but_5xx_and_output_cap_record_upper_bound(
    gateway: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    failure: int | BaseException | tuple[int, int],
    billed_input: int | str | None,
) -> None:
    """D11 on the walk: a 4xx before any token books nothing, every other failure the upper bound."""
    provider = FailingProvider(failure)
    service = _walk_service(gateway, monkeypatch, provider)

    async def drain() -> list[str]:
        return [chunk async for chunk in _walk(service)]

    chunks = asyncio.run(drain())
    assert provider.requests == 1
    assert any("chain_exhausted" in chunk or "output_cap" in chunk for chunk in chunks)
    rows = _rows(gateway)
    if billed_input is None:
        assert rows == []
    else:
        (row,) = rows
        expected = (
            request_prompt_tokens_of_the_walk() if billed_input == "estimate" else billed_input
        )
        assert (row.input, row.output) == (expected, 1000)
        assert row.price_source.endswith("upper bound, call incomplete")
    _assert_released(gateway, max_tokens=1000)


def test_a_refused_status_from_the_real_transport_books_nothing(
    gateway: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real Messages transport turns a 400 into an in-band event; the walk books nothing for it."""
    row = price_row(DEFAULT_HOST, WALK_MODEL, on=PRICES_READ_ON)
    assert row is not None
    monkeypatch.setitem(
        prices_module._BY_KEY,
        ("127.0.0.1", WALK_MODEL),
        row.model_copy(update={"host": "127.0.0.1"}),
    )
    with FakeAnthropicServer(status=400) as server:
        transport = AnthropicMessagesTransport(
            ProviderConfig(api_key="sk-ant-api03-fixture-key", base_url=server.base_url),
            provider_name="anthropic",
            default_base_url=server.base_url,
            workspace_id="",
        )
        service = _walk_service(gateway, monkeypatch, transport)

        async def drain() -> list[str]:
            try:
                return [chunk async for chunk in _walk(service)]
            finally:
                await transport.cleanup()

        chunks = asyncio.run(drain())
    assert len(server.requests) == 1
    assert any("chain_exhausted" in chunk for chunk in chunks)
    assert _rows(gateway) == []
    _assert_released(gateway, max_tokens=1000, host="127.0.0.1")


@pytest.mark.parametrize("skip", ["rate_limited", "dispatch_deadline"])
def test_a_metered_hop_skipped_before_dispatch_books_no_spend(
    gateway: dict[str, Any], monkeypatch: pytest.MonkeyPatch, skip: str
) -> None:
    """A metered hop the walk skips after the guard admitted it was never sent: no row, the hold released."""
    metered = StreamingToolProvider("complete")
    tail = StreamingToolProvider("complete")
    if skip == "rate_limited":
        metered._global_rate_limiter = GlobalRateLimiter()
        metered._global_rate_limiter.set_blocked(600)
    service = _walk_service(gateway, monkeypatch, metered)
    if skip == "dispatch_deadline":
        monkeypatch.setattr(service._settings, "dispatch_total_budget_s", 0.0)
    service._provider_getter = {"anthropic": metered, "claude_code": tail}.__getitem__
    request = MessagesRequest(
        model="claude-opus-4",
        max_tokens=1000,
        messages=[AnthropicMessage(role="user", content="review")],
    )
    chain = [
        ResolvedModel(
            original_model="claude-opus-4",
            provider_id=provider_id,
            provider_model=model,
            provider_model_ref=f"{provider_id}/{model}",
        )
        for provider_id, model in (("anthropic", "claude-opus-5-5"), ("claude_code", "opus"))
    ]

    async def drain() -> list[str]:
        return [
            chunk async for chunk in service._stream_with_failover(request, chain, input_tokens=5)
        ]

    asyncio.run(drain())
    assert (metered.requests, tail.requests) == (0, 1)
    assert _rows(gateway) == []
    config = load_budget_config(gateway["repo"], gateway["state_db"])
    assert budget_state(config).spent_usd == Decimal(0)


class FailingOnceProvider(CountingProvider):
    """Fails its first request as ``mode`` says, then answers as :class:`CountingProvider`.

    ``raise``: the upstream drops the connection before any byte (billed
    at its upper bound); ``empty``: a complete stream with usage and no
    content (billed from its usage).  Either way the walk fails over.
    """

    def __init__(self, mode: str) -> None:
        super().__init__("metered answer", input_tokens=1000, output_tokens=100)
        self.mode = mode

    async def stream_response(
        self, request: Any, input_tokens: int = 0, *, request_id: str | None = None
    ) -> AsyncIterator[str]:
        if self.requests > 0:
            async for chunk in super().stream_response(
                request, input_tokens, request_id=request_id
            ):
                yield chunk
            return
        self.requests += 1
        if self.mode == "raise":
            raise RuntimeError("upstream reset the connection")
        yield _sse(
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": "m",
                    "type": "message",
                    "role": "assistant",
                    "content": [],
                    "model": str(request.model),
                    "stop_reason": None,
                    "usage": {"input_tokens": 1000, "output_tokens": 0},
                },
            },
        )
        yield _sse(
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn"},
                "usage": {"output_tokens": 7},
            },
        )
        yield _sse("message_stop", {"type": "message_stop"})


@pytest.mark.parametrize(
    ("mode", "answer", "metered_calls"),
    [("raise", "subscription answer", 1), ("empty", "metered answer", 2)],
)
def test_a_billed_failed_hop_reaches_the_turn_cost(
    gateway: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    answer: str,
    metered_calls: int,
) -> None:
    """A metered attempt billed and then given up is in the turn's ``metering.cost_usd``.

    ``raise``: the hop fails over to the subscription tail. ``empty``: the
    empty completion reports output tokens, so the walk retries the same
    hop with a larger ``max_tokens`` (``budget_retry``), which answers:
    two billed calls, two events, whose costs the ``/v1/agent`` turn sums
    while its ``budget`` stays the latest running total.
    """
    monkeypatch.setenv("REPOACH_BUDGET_USD", "100")
    gateway["metered"] = FailingOnceProvider(mode)
    body = _ask(gateway)
    assert body["content"][0]["text"] == answer
    rows = _rows(gateway)
    assert [row.model for row in rows] == ["claude-opus-5-5"] * metered_calls
    total = sum((row.cost_usd for row in rows), Decimal(0))
    assert Decimal(body["metering"]["cost_usd"]) == total
    assert body["metering"]["budget"]["spent_usd"] == str(
        total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    )


class RefusedRetryProvider(FailingOnceProvider):
    """A billed empty first call (the walk retries it with more budget), then an in-band 4xx."""

    def __init__(self) -> None:
        super().__init__("empty")

    async def stream_response(
        self, request: Any, input_tokens: int = 0, *, request_id: str | None = None
    ) -> AsyncIterator[str]:
        if self.requests == 0:
            async for chunk in super().stream_response(
                request, input_tokens, request_id=request_id
            ):
                yield chunk
            return
        self.requests += 1
        yield _error_event(400)


def test_a_refused_budget_retry_books_only_the_first_call(
    gateway: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """D11 on the budget retry: the retry the upstream refused books nothing and holds nothing."""
    provider = RefusedRetryProvider()
    service = _walk_service(gateway, monkeypatch, provider)

    async def drain() -> list[str]:
        return [chunk async for chunk in _walk(service)]

    asyncio.run(drain())
    assert provider.requests == 2
    (row,) = _rows(gateway)
    assert (row.input, row.output) == (1000, 7)
    assert "upper bound" not in row.price_source
    _assert_released(gateway, max_tokens=service._settings.budget_retry_cap)


def test_the_budget_retry_reuses_the_provider_the_walk_resolved(
    gateway: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The budget retry dispatches on the walk's provider: the getter is asked once for the hop."""
    provider = FailingOnceProvider("empty")
    service = _walk_service(gateway, monkeypatch, provider)
    asked: list[str] = []

    def counting_getter(provider_id: str) -> BaseProvider:
        asked.append(provider_id)
        return provider

    service._provider_getter = counting_getter

    async def drain() -> list[str]:
        return [chunk async for chunk in _walk(service)]

    chunks = asyncio.run(drain())
    assert any("metered answer" in chunk for chunk in chunks)
    assert provider.requests == 2
    assert asked == ["anthropic"]


def test_a_turn_with_a_billed_failover_and_a_refused_hop_sums_the_cost_and_keeps_the_latest_budget(
    gateway: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three metering events reach one ``/v1/agent`` turn and merge into one ``metering``.

    The first hop is billed and fails over, the second has no price row
    and is refused (an event with no cost), the third is billed and
    serves: the turn's cost is the sum of both billed calls, the refusal
    stays named and ``budget`` is the total after the last of them.
    """
    monkeypatch.setenv("REPOACH_BUDGET_USD", "100")
    monkeypatch.setattr(
        get_settings(),
        "model_opus",
        "anthropic/claude-opus-5-5,anthropic/claude-haiku-5-5,anthropic/claude-sonnet-5-5",
    )
    gateway["metered"] = FailingOnceProvider("raise")
    gateway["metered"].output_tokens = 1000
    body = _ask(gateway)
    assert body["content"][0]["text"] == "metered answer"
    assert gateway["metered"].requests == 2
    rows = _rows(gateway)
    assert sorted(row.model for row in rows) == ["claude-opus-5-5", "claude-sonnet-5-5"]
    total = sum((row.cost_usd for row in rows), Decimal(0))
    metering = body["metering"]
    assert Decimal(metering["cost_usd"]) == total
    assert metering["refusal"] == "unpriced_model"
    assert metering["served_by"] == "anthropic/claude-sonnet-5-5"
    assert metering["budget"]["spent_usd"] == str(
        total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    )


def request_prompt_tokens_of_the_walk() -> int:
    """The prompt estimate of :func:`_walk`'s request: the peek timed out before any usage."""
    request = MessagesRequest(
        model="claude-opus-4",
        max_tokens=1000,
        messages=[AnthropicMessage(role="user", content="review")],
    )
    return request_prompt_tokens(request)


def _messages(context: dict[str, Any]) -> Any:
    app = create_app()
    with TestClient(app) as client:
        app.state.provider_registry = FakeRegistry(
            {"anthropic": context["metered"], "claude_code": context["tail"]}
        )
        return client.post(
            "/v1/messages",
            json={
                "model": "claude-opus-4-20250514",
                "max_tokens": 1000,
                "messages": [{"role": "user", "content": "review"}],
            },
            headers={"x-api-key": "test-token"},
        )


def test_a_messages_client_reads_the_fallback_in_the_response_headers(
    gateway: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REPOACH_BUDGET_USD", "0.001")
    response = _messages(gateway)
    assert response.status_code == 200, response.text
    assert response.headers["x-repoach-budget-refusal"] == "budget_exhausted"
    assert response.headers["x-repoach-budget-next-hop"] == "claude_code/opus"
    assert response.headers["x-repoach-budget-note"].startswith(
        f"budget exhausted: 0.00 of 0.00 USD since {SINCE.isoformat()}; next hop: claude_code/opus"
    )
    assert "subscription answer" in response.text
    assert gateway["metered"].requests == 0


def test_a_messages_client_reads_the_budget_line_when_the_hop_is_admitted(
    gateway: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REPOACH_BUDGET_USD", "100")
    response = _messages(gateway)
    assert response.headers["x-repoach-budget"].startswith("spent 0.00 / 100.00 USD")
    assert "x-repoach-budget-refusal" not in response.headers
    assert "metered answer" in response.text


def test_a_messages_client_reads_the_monthly_window_in_the_headers(
    gateway: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("REPOACH_BUDGET_SINCE")
    monkeypatch.setenv("REPOACH_BUDGET_USD", "100")
    today = datetime.now(UTC).date()
    last = calendar.monthrange(today.year, today.month)[1]
    window = f"window {today.replace(day=1).isoformat()}..{today.replace(day=last).isoformat()}"
    admitted = _messages(gateway)
    assert (
        admitted.headers["x-repoach-budget"] == f"spent 0.00 / 100.00 USD, 0 %, {window} (monthly)"
    )
    reset_budget_process_state()
    monkeypatch.setenv("REPOACH_BUDGET_USD", "0.001")
    refused = _messages(gateway)
    assert refused.headers["x-repoach-budget-note"].startswith(
        f"budget exhausted: 0.01 of 0.00 USD, {window} (monthly); next hop: claude_code/opus"
    )


def test_refuse_names_the_end_of_the_chain_in_the_headers(
    gateway: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REPOACH_BUDGET_USD", "0.001")
    monkeypatch.setenv("REPOACH_BUDGET_ON_EXHAUSTED", "refuse")
    response = _messages(gateway)
    assert response.headers["x-repoach-budget-note"].endswith("; next hop not taken")
    assert gateway["tail"].requests == 0


def _health() -> dict[str, Any]:
    app = create_app()
    with TestClient(app) as client:
        response = client.get("/health", headers={"x-api-key": "test-token"})
    assert response.status_code == 200, response.text
    return response.json()


def test_health_carries_the_budget_line_and_its_figures(
    gateway: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REPOACH_BUDGET_USD", "100")
    body = _health()
    assert body["status"] == "healthy"
    assert body["budget"] == {
        "line": f"spent 0.00 / 100.00 USD, 0 %, since {SINCE.isoformat()}",
        "on_exhausted": "next_hop",
        "spent_usd": "0.00",
        "budget_usd": "100.00",
        "since": SINCE.isoformat(),
        "ratio": 0.0,
        "period": "since",
        "until": None,
    }


@pytest.mark.parametrize(
    ("unreadable", "error"),
    [("configuration", "ProviderConfigError"), ("ledger", "BudgetLedgerUnwritableError")],
)
def test_health_budget_is_unavailable_when_the_configuration_or_the_ledger_cannot_be_read(
    gateway: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    unreadable: str,
    error: str,
) -> None:
    monkeypatch.setenv("REPOACH_BUDGET_USD", "100")
    if unreadable == "configuration":
        monkeypatch.setenv("REPOACH_BUDGET_PERIOD", "monthly")
    else:
        ledger = tmp_path / "spend.db"
        ledger.write_text("not a database")
        monkeypatch.setenv("REPOACH_BUDGET_DB_PATH", str(ledger))
    body = _health()
    assert body["status"] == "healthy"
    assert isinstance(body["breaker"], list)
    assert body["budget"] == {"line": f"unavailable ({error})"}


@contextmanager
def _unbootable_gateway(
    gateway: dict[str, Any], monkeypatch: pytest.MonkeyPatch, chain: str
) -> Iterator[TestClient]:
    """The real gateway app on the real :class:`ProviderRegistry`, no provider credential set.

    Only ``claude_code`` is pre-built (the fake tail, standing for the CLI
    binary); every other provider of ``chain`` is built by its real factory
    and fails to boot on its missing credential.
    """
    for attr in ("anthropic_api_key", "open_router_api_key"):
        monkeypatch.setattr(get_settings(), attr, "")
    monkeypatch.setattr(get_settings(), "model_opus", chain)
    monkeypatch.setenv("REPOACH_BUDGET_USD", "100")
    app = create_app()
    with TestClient(app) as client:
        app.state.provider_registry = ProviderRegistry({"claude_code": gateway["tail"]})
        yield client


def test_an_unbootable_provider_is_skipped_by_name_and_the_next_hop_serves(
    gateway: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """D12 (0.11): an ``anthropic`` hop whose factory raises never takes the request down."""
    chain = "anthropic/claude-opus-5-5,claude_code/opus"
    with _unbootable_gateway(gateway, monkeypatch, chain) as client:
        response = client.post(
            "/v1/agent",
            json={
                "capability": "opus",
                "messages": [{"role": "user", "content": [{"type": "text", "text": "review"}]}],
                "max_tokens": 1000,
            },
            headers={"x-api-key": "test-token"},
        )
        health = client.get("/health", headers={"x-api-key": "test-token"}).json()
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["stop_reason"] == "end_turn"
    assert body["content"][0]["text"] == "subscription answer"
    assert gateway["tail"].requests == 1
    skips = [e for e in gateway["events"] if e["event"] == "proxy_chain_skip_unbootable"]
    assert len(skips) == 1
    assert skips[0]["candidate"] == "anthropic/claude-opus-5-5"
    assert skips[0]["reason"] == "provider_unbootable"
    assert "ANTHROPIC_API_KEY is not set" in skips[0]["error"]
    tripped = {entry["ref"]: entry["reason"] for entry in health["breaker"]}
    assert tripped == {"anthropic/claude-opus-5-5": "provider_unbootable"}


def test_a_chain_with_no_bootable_provider_fails_naming_every_skipped_cause(
    gateway: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """D12 (0.11): only a chain with no bootable ref fails, and it names each skipped cause."""
    chain = "anthropic/claude-opus-5-5,open_router/qwen/qwen3-coder"
    with _unbootable_gateway(gateway, monkeypatch, chain) as client:
        response = client.post(
            "/v1/messages",
            json={
                "model": "claude-opus-4",
                "max_tokens": 1000,
                "messages": [{"role": "user", "content": "review"}],
            },
            headers={"x-api-key": "test-token"},
        )
    assert response.status_code == 200, response.text
    errors = [
        json.loads(line.removeprefix("data: "))["error"]
        for line in response.text.splitlines()
        if line.startswith("data: ") and "chain_exhausted" in line
    ]
    assert len(errors) == 1
    assert errors[0]["type"] == "chain_exhausted"
    message = errors[0]["message"]
    assert message.startswith(
        "anthropic/claude-opus-5-5 skipped: provider_unbootable; "
        "open_router/qwen/qwen3-coder skipped: provider_unbootable (dispatch_id="
    )
    assert "API_KEY" not in message
    skips = {
        e["candidate"]: e["error"]
        for e in gateway["events"]
        if e["event"] == "proxy_chain_skip_unbootable"
    }
    assert "ANTHROPIC_API_KEY is not set" in skips["anthropic/claude-opus-5-5"]
    assert "OPENROUTER_API_KEY is not set" in skips["open_router/qwen/qwen3-coder"]
    assert gateway["tail"].requests == 0


LEAKY_URL_SECRET = "hunter2-proxy-pass"
LEAKY_TOKEN = "ghp_" + "Z9" * 18


class _LeakyBootRegistry(ProviderRegistry):
    """Stands for a provider factory whose boot error quotes a secret-bearing config value.

    ``anthropic`` raises the :class:`AuthenticationError` such a factory
    would raise; every other id is served from the pre-built providers.
    """

    def get(self, provider_id: str, settings: Any) -> BaseProvider:
        if provider_id == "anthropic":
            raise AuthenticationError(
                f"egress https://svc:{LEAKY_URL_SECRET}@egress.example/v1 refused {LEAKY_TOKEN}"
            )
        return super().get(provider_id, settings)


def test_an_unbootable_provider_message_is_scrubbed_from_the_log_and_kept_out_of_the_body(
    gateway: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """D12 (0.12): the boot error is logged scrubbed; the client body names the ref and the code only."""
    monkeypatch.setattr(get_settings(), "model_opus", "anthropic/claude-opus-5-5")
    monkeypatch.setenv("REPOACH_BUDGET_USD", "100")
    app = create_app()
    with TestClient(app) as client:
        app.state.provider_registry = _LeakyBootRegistry({"claude_code": gateway["tail"]})
        response = client.post(
            "/v1/messages",
            json={
                "model": "claude-opus-4",
                "max_tokens": 1000,
                "messages": [{"role": "user", "content": "review"}],
            },
            headers={"x-api-key": "test-token"},
        )
    assert response.status_code == 200, response.text
    for secret in (LEAKY_URL_SECRET, LEAKY_TOKEN):
        assert secret not in response.text
        assert secret not in json.dumps(gateway["events"], default=str)
    errors = [
        json.loads(line.removeprefix("data: "))["error"]
        for line in response.text.splitlines()
        if line.startswith("data: ") and "chain_exhausted" in line
    ]
    assert errors[0]["message"].startswith(
        "anthropic/claude-opus-5-5 skipped: provider_unbootable (dispatch_id="
    )
    assert "egress" not in errors[0]["message"]
    skips = [e for e in gateway["events"] if e["event"] == "proxy_chain_skip_unbootable"]
    assert skips[0]["error"] == "egress https://***@egress.example/v1 refused ***"


def test_a_direct_resolution_of_an_unbootable_provider_answers_503_without_the_secret(
    gateway: dict[str, Any],
) -> None:
    """D12 (0.12): a route that resolves a provider outside the chain walk gets a named 503.

    The route calls :func:`dependencies.resolve_provider` directly, as any
    non-walk caller would; the boot error quotes a credentialed URL and a
    ``ghp_`` token.  The answer is 503 naming the provider and the reason
    code, and no formatted log line (tracebacks included) holds a secret.
    """
    app = create_app()

    @app.get("/test-direct-resolution")
    def direct_resolution(request: Request) -> dict[str, str]:
        dependencies.resolve_provider("anthropic", app=request.app, settings=get_settings())
        return {"resolved": "anthropic"}

    lines: list[str] = []
    sink = logger.add(lines.append, format="{message} | {extra}", backtrace=True, diagnose=True)
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            app.state.provider_registry = _LeakyBootRegistry({"claude_code": gateway["tail"]})
            response = client.get("/test-direct-resolution")
    finally:
        logger.remove(sink)
    assert response.status_code == 503, response.text
    assert response.json()["error"]["message"] == "provider anthropic: provider_unbootable"
    logged = "\n".join(lines)
    assert "egress https://***@egress.example/v1 refused ***" in logged
    for secret in (LEAKY_URL_SECRET, LEAKY_TOKEN):
        assert secret not in response.text
        assert secret not in logged
