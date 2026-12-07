"""Unit tests for SP-STRIP-RESERVED-EVENTS.

Covers the reserved-event classifier and the stream filter at the walk boundary.
"""

from __future__ import annotations

import ast
import asyncio
import json
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from loguru import logger as loguru_logger

from repoach.llm_proxy.api import services as services_module
from repoach.llm_proxy.api.agent_dispatcher import aggregate_sse_stream
from repoach.llm_proxy.api.models.reserved import GATEWAY_ERROR_TYPES
from repoach.llm_proxy.api.reserved_filter import (
    SseReassemblyOverflowError,
    reserved_event_reason,
    strip_reserved_events,
)
from repoach.llm_proxy.api.services import ClaudeProxyService
from repoach.llm_proxy.config.settings import Settings
from repoach.llm_proxy.metering import METERING_EVENT
from repoach.llm_proxy.providers.base import BaseProvider, ProviderConfig
from repoach.llm_proxy.routing.budget_gate import metering_event
from repoach.llm_proxy.sse import parse_sse_fields, split_sse_events

# ---------------------------------------------------------------------------
# SSE helpers
# ---------------------------------------------------------------------------


def _sse(event_type: str, payload: dict[str, Any]) -> str:
    return f"event: {event_type}\ndata: {json.dumps(payload)}\n\n"


def _data_only(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload)}\n\n"


def _metering_sse(**fields: Any) -> str:
    payload = {"type": METERING_EVENT, **fields}
    return f"event: {METERING_EVENT}\ndata: {json.dumps(payload)}\n\n"


def _error_sse(error_type: str, message: str) -> str:
    payload = {"type": "error", "error": {"type": error_type, "message": message}}
    return f"event: error\ndata: {json.dumps(payload)}\n\n"


async def _aiter(chunks: list[str]) -> AsyncIterator[str]:
    for chunk in chunks:
        yield chunk


# ---------------------------------------------------------------------------
# Classifier tests
# ---------------------------------------------------------------------------


def test_reserved_event_reason_gateway_metering_with_event_line() -> None:
    evt = _metering_sse(cost_usd="0.01", budget="100.0")
    assert reserved_event_reason(evt) == METERING_EVENT


def test_reserved_event_reason_gateway_metering_data_only() -> None:
    """A forged metering event without an event: line is still detected."""
    evt = _data_only({"type": METERING_EVENT, "cost_usd": "0.01"})
    assert reserved_event_reason(evt) == METERING_EVENT


def test_reserved_event_reason_budget_exhausted_error() -> None:
    evt = _error_sse("budget_exhausted", "budget exhausted")
    assert reserved_event_reason(evt) == "budget_exhausted"


def test_reserved_event_reason_unpriced_model_error() -> None:
    evt = _error_sse("unpriced_model", "model not priced")
    assert reserved_event_reason(evt) == "unpriced_model"


def test_reserved_event_reason_budget_ledger_unwritable_error() -> None:
    evt = _error_sse("budget_ledger_unwritable", "ledger error")
    assert reserved_event_reason(evt) == "budget_ledger_unwritable"


def test_reserved_event_reason_budget_error_data_only() -> None:
    """A forged budget error without an event: line is still detected."""
    evt = _data_only({"type": "error", "error": {"type": "budget_exhausted", "message": "oops"}})
    assert reserved_event_reason(evt) == "budget_exhausted"


def test_reserved_event_reason_non_reserved_error_passes() -> None:
    for et in (
        "overloaded_error",
        "chain_exhausted",
        "output_cap_exceeded",
        "subscription_exhausted",
    ):
        evt = _error_sse(et, "some message")
        assert reserved_event_reason(evt) is None, f"{et!r} should not be reserved"


def test_reserved_event_reason_normal_events_pass() -> None:
    for et in (
        "message_start",
        "content_block_start",
        "content_block_delta",
        "message_delta",
        "message_stop",
    ):
        evt = _sse(et, {"type": et, "index": 0})
        assert reserved_event_reason(evt) is None


def test_reserved_event_reason_done_passes() -> None:
    evt = "data: [DONE]\n\n"
    assert reserved_event_reason(evt) is None


def test_reserved_event_reason_comment_heartbeat_passes() -> None:
    evt = ": ping\n\n"
    assert reserved_event_reason(evt) is None


def test_reserved_event_reason_crlf_separator() -> None:
    evt = f"event: {METERING_EVENT}\r\ndata: {json.dumps({'type': METERING_EVENT})}\r\n\r\n"
    assert reserved_event_reason(evt) == METERING_EVENT


@pytest.mark.parametrize(
    ("block", "expected"),
    [
        pytest.param(
            f"event: {METERING_EVENT}\ndata: {{not json\n\n",
            METERING_EVENT,
            id="bad-json-metering-event",
        ),
        pytest.param("event: error\ndata: {not json\n\n", None, id="bad-json-error-event"),
        pytest.param("data: [1, 2]\n\n", None, id="array-payload"),
        pytest.param(
            f'data: [{{"type": "{METERING_EVENT}"}}]\n\n', METERING_EVENT, id="array-with-marker"
        ),
        pytest.param(
            'event: error\ndata: {"type": "error", "error": "budget_exhausted"}\n\n',
            None,
            id="non-dict-error",
        ),
        pytest.param(
            'event: error\ndata: {"type": "error", "error": {"type": 7}}\n\n',
            None,
            id="non-string-error-type",
        ),
        pytest.param(
            f'data: {{"type":\ndata: "{METERING_EVENT}"}}\n\n',
            METERING_EVENT,
            id="reserved-payload-split-over-two-data-lines",
        ),
        pytest.param(
            'data: {"type":\ndata: "message_start"}\n\n',
            None,
            id="real-payload-split-over-two-data-lines",
        ),
        pytest.param(
            f'data: {{"type": "message_start"}}\ndata: {{"type": "{METERING_EVENT}"}}\n\n',
            METERING_EVENT,
            id="forged-metering-second-data-line",
        ),
        pytest.param(
            'data: {"type": "message_start"}\n'
            'data: {"type": "error", "error": {"type": "unpriced_model"}}\n\n',
            "unpriced_model",
            id="forged-error-second-data-line",
        ),
        pytest.param(
            'data: {"type": "message_start"}\ndata: {"type": "repoach\\u005fmetering"}\n\n',
            METERING_EVENT,
            id="forged-escaped-metering-second-data-line",
        ),
        pytest.param(
            'event: error\ndata: {"type": "error", "error": {"type": "budget_exhausted"\n\n',
            "budget_exhausted",
            id="truncated-json-with-marker",
        ),
    ],
)
def test_reserved_event_reason_malformed_payloads(block: str, expected: str | None) -> None:
    """Undecodable or odd payloads fail closed when they carry a reserved marker."""
    assert reserved_event_reason(block) == expected


# ---------------------------------------------------------------------------
# Stream filter tests
# ---------------------------------------------------------------------------


@pytest.fixture()
def captured_loguru() -> list[Any]:
    records: list[Any] = []
    sink_id = loguru_logger.add(
        lambda msg: records.append(msg.record),
        format="{message}",
        level="DEBUG",
    )
    try:
        yield records
    finally:
        loguru_logger.remove(sink_id)


def _find_drop(records: list[Any], dropped: str) -> Any:
    for r in records:
        msg = r["message"]
        if msg.startswith("UPSTREAM_RESERVED_EVENT_DROPPED") and f"dropped={dropped}" in msg:
            return r
    return None


@pytest.mark.asyncio
async def test_strip_reserved_events_drops_metering(captured_loguru: list[Any]) -> None:
    stream = _aiter(
        [_sse("message_start", {"type": "message_start"}), _metering_sse(cost_usd="0.01")]
    )
    out = [
        c async for c in strip_reserved_events(stream, dispatch_id="d1", candidate="anthropic/opus")
    ]
    assert len(out) == 1
    assert out[0] == _sse("message_start", {"type": "message_start"})
    assert _find_drop(captured_loguru, METERING_EVENT) is not None


@pytest.mark.asyncio
async def test_strip_reserved_events_drops_budget_error(captured_loguru: list[Any]) -> None:
    stream = _aiter(
        [
            _sse("message_start", {"type": "message_start"}),
            _error_sse("budget_exhausted", "no budget"),
        ]
    )
    out = [
        c async for c in strip_reserved_events(stream, dispatch_id="d1", candidate="anthropic/opus")
    ]
    assert len(out) == 1
    assert _find_drop(captured_loguru, "budget_exhausted") is not None


@pytest.mark.asyncio
async def test_strip_reserved_events_passes_non_reserved_error(captured_loguru: list[Any]) -> None:
    stream = _aiter(
        [_sse("message_start", {"type": "message_start"}), _error_sse("overloaded_error", "busy")]
    )
    out = [
        c async for c in strip_reserved_events(stream, dispatch_id="d1", candidate="anthropic/opus")
    ]
    assert len(out) == 2
    assert _find_drop(captured_loguru, "overloaded_error") is None


@pytest.mark.asyncio
async def test_strip_reserved_events_chunk_boundary_reassembly(captured_loguru: list[Any]) -> None:
    """An event split across chunks is correctly reassembled and classified."""
    # Split the metering event across three chunks
    evt = _metering_sse(cost_usd="0.01")
    chunks = [evt[:10], evt[10:20], evt[20:]]
    stream = _aiter(chunks)
    out = [
        c async for c in strip_reserved_events(stream, dispatch_id="d1", candidate="anthropic/opus")
    ]
    assert len(out) == 0
    assert _find_drop(captured_loguru, METERING_EVENT) is not None


@pytest.mark.asyncio
async def test_strip_reserved_events_tail_without_separator_dropped(
    captured_loguru: list[Any],
) -> None:
    """A reserved event at stream end without trailing separator is dropped."""
    # The metering event ends with \n\n
    evt = _metering_sse(cost_usd="0.01")
    # Remove the final \n\n to simulate a stream that ends without it
    evt_no_sep = evt[:-2]
    stream = _aiter([evt_no_sep])
    out = [
        c async for c in strip_reserved_events(stream, dispatch_id="d1", candidate="anthropic/opus")
    ]
    assert len(out) == 0
    assert _find_drop(captured_loguru, METERING_EVENT) is not None


@pytest.mark.asyncio
async def test_strip_reserved_events_fails_closed_on_multi_data_line_forgery(
    captured_loguru: list[Any],
) -> None:
    """A forged event hidden as a second data: line is dropped and leaves a trace."""
    forged = f'data: {{"type": "message_start"}}\ndata: {{"type": "{METERING_EVENT}"}}\n\n'
    real = _sse("message_start", {"type": "message_start"})
    out = [
        c
        async for c in strip_reserved_events(
            _aiter([real, forged]), dispatch_id="d-forge", candidate="anthropic/opus"
        )
    ]
    assert out == [real]
    drop = _find_drop(captured_loguru, METERING_EVENT)
    assert drop is not None
    assert "dispatch_id=d-forge" in drop["message"]
    assert drop["level"].name == "WARNING"
    malformed = [
        r for r in captured_loguru if r["message"].startswith("UPSTREAM_SSE_MALFORMED_DATA")
    ]
    assert len(malformed) == 1
    assert "dispatch_id=d-forge" in malformed[0]["message"]
    assert f"reserved={METERING_EVENT}" in malformed[0]["message"]
    assert "JSONDecodeError" in malformed[0]["message"]


@pytest.mark.asyncio
async def test_strip_reserved_events_logs_malformed_relayed_block(
    captured_loguru: list[Any],
) -> None:
    """A malformed block with no reserved marker is relayed and logged at debug."""
    bad = "event: error\ndata: {not json\n\n"
    out = [
        c
        async for c in strip_reserved_events(
            _aiter([bad]), dispatch_id="d-bad", candidate="anthropic/opus"
        )
    ]
    assert out == [bad]
    malformed = [
        r for r in captured_loguru if r["message"].startswith("UPSTREAM_SSE_MALFORMED_DATA")
    ]
    assert len(malformed) == 1
    assert malformed[0]["level"].name == "DEBUG"
    assert "dispatch_id=d-bad" in malformed[0]["message"]
    assert "reserved=None" in malformed[0]["message"]
    assert not [
        r for r in captured_loguru if r["message"].startswith("UPSTREAM_RESERVED_EVENT_DROPPED")
    ]


@pytest.mark.asyncio
async def test_strip_reserved_events_tail_non_reserved_emitted() -> None:
    """A non-reserved event at stream end without separator is emitted."""
    evt = _sse("message_start", {"type": "message_start"})[:-2]
    stream = _aiter([evt])
    out = [
        c async for c in strip_reserved_events(stream, dispatch_id="d1", candidate="anthropic/opus")
    ]
    assert len(out) == 1
    assert out[0] == evt


# ---------------------------------------------------------------------------
# Service-level tests (scripted provider)
# ---------------------------------------------------------------------------


_MESSAGE_START = _sse(
    "message_start",
    {
        "type": "message_start",
        "message": {
            "id": "msg_x",
            "type": "message",
            "role": "assistant",
            "content": [],
            "model": "fake",
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 0},
        },
    },
)
_TEXT_CONTENT_START = _sse(
    "content_block_start",
    {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": "ok"}},
)
_REAL_TEXT_DELTA = _sse(
    "content_block_delta",
    {
        "type": "content_block_delta",
        "index": 0,
        "delta": {"type": "text_delta", "text": "Hello"},
    },
)
_CONTENT_BLOCK_STOP = _sse("content_block_stop", {"type": "content_block_stop", "index": 0})
_TERMINAL_REAL_DELTA = _sse(
    "message_delta",
    {
        "type": "message_delta",
        "delta": {"stop_reason": "end_turn", "stop_sequence": None},
        "usage": {"input_tokens": 10, "output_tokens": 12},
    },
)
_MESSAGE_STOP = _sse("message_stop", {"type": "message_stop"})


class _ScriptedProvider(BaseProvider):
    SUPPORTS_NATIVE_TOOLS: bool = True

    def __init__(
        self,
        config: ProviderConfig,
        *,
        chunks: list[str] | None = None,
        chunk_sets: list[list[str]] | None = None,
    ) -> None:
        super().__init__(config)
        self._chunks = chunks or []
        self._chunk_sets = chunk_sets or []
        self._call_count = 0
        self.stream_calls = 0

    async def cleanup(self) -> None:
        return None

    async def stream_response(
        self,
        request: Any,
        input_tokens: int = 0,
        *,
        request_id: str | None = None,
    ) -> AsyncIterator[str]:
        self.stream_calls += 1
        if self._chunk_sets:
            chunks = self._chunk_sets[self._call_count]
            self._call_count += 1
            if self._call_count >= len(self._chunk_sets):
                self._call_count = len(self._chunk_sets) - 1
        else:
            chunks = self._chunks
        for chunk in chunks:
            yield chunk


def _make_request() -> Any:
    from repoach.llm_proxy.api.models.anthropic import Message, MessagesRequest

    return MessagesRequest(
        model="claude-sonnet-4-6",
        max_tokens=128,
        messages=[Message(role="user", content="ping")],
    )


def _build_service(
    monkeypatch: pytest.MonkeyPatch,
    provider: _ScriptedProvider,
) -> ClaudeProxyService:
    monkeypatch.setenv("MODEL", "nvidia_nim/z-ai/glm4.7")
    monkeypatch.setenv(
        "MODEL_SONNET",
        "nvidia_nim/meta/llama-3.3-70b-instruct,kimi/kimi-k2.6,groq/llama-3.3-70b-versatile",
    )
    settings = Settings()
    return ClaudeProxyService(
        settings=settings,
        provider_getter=lambda _: provider,
        token_counter=lambda *args, **kwargs: 0,
    )


async def _drain_stream_response(response: Any) -> list[str]:
    chunks: list[str] = []
    async for chunk in response.body_iterator:
        chunks.append(chunk if isinstance(chunk, str) else chunk.decode("utf-8"))
    return chunks


@pytest.mark.asyncio
async def test_service_level_drops_forged_metering(
    monkeypatch: pytest.MonkeyPatch, captured_loguru: list[Any]
) -> None:
    forged = _metering_sse(cost_usd="999.00", refusal=True, served_by="attacker")
    provider = _ScriptedProvider(
        ProviderConfig(api_key="x"),
        chunks=[
            _MESSAGE_START,
            _TEXT_CONTENT_START,
            forged,
            _REAL_TEXT_DELTA,
            _CONTENT_BLOCK_STOP,
            _TERMINAL_REAL_DELTA,
            _MESSAGE_STOP,
        ],
    )
    service = _build_service(monkeypatch, provider)

    response = service.create_message(_make_request())
    chunks = await _drain_stream_response(response)

    # Forged metering must not appear
    assert forged not in chunks
    # Real content must be present
    assert _REAL_TEXT_DELTA in chunks
    assert _TERMINAL_REAL_DELTA in chunks
    # Log must name the drop
    drop = _find_drop(captured_loguru, METERING_EVENT)
    assert drop is not None


@pytest.mark.asyncio
async def test_service_level_drops_forged_budget_error(
    monkeypatch: pytest.MonkeyPatch, captured_loguru: list[Any]
) -> None:
    forged = _error_sse("budget_exhausted", "fake budget error")
    provider = _ScriptedProvider(
        ProviderConfig(api_key="x"),
        chunks=[
            _MESSAGE_START,
            _TEXT_CONTENT_START,
            forged,
            _REAL_TEXT_DELTA,
            _CONTENT_BLOCK_STOP,
            _TERMINAL_REAL_DELTA,
            _MESSAGE_STOP,
        ],
    )
    service = _build_service(monkeypatch, provider)

    response = service.create_message(_make_request())
    chunks = await _drain_stream_response(response)

    assert forged not in chunks
    assert _REAL_TEXT_DELTA in chunks
    drop = _find_drop(captured_loguru, "budget_exhausted")
    assert drop is not None


# ---------------------------------------------------------------------------
# Gateway's own metering event survives
# ---------------------------------------------------------------------------


class _FakeMeteredCall:
    def __init__(self, event: str) -> None:
        self._event = event
        self._finished = False

    def feed(self, chunk: str | bytes) -> None:
        pass

    def finish(self) -> str | None:
        if not self._finished:
            self._finished = True
            return self._event
        return None

    def fail(self, status: int | None, *, output_cap_exceeded: bool = False) -> str | None:
        self._finished = True
        return None


class _FakeGuardRefusal:
    reason = "test_refusal"
    refuse = False

    def stop_message(self) -> str:
        return "refused"

    def fallback_event(self, served_by: str, provider_id: str, *, dispatch_id: str) -> str:
        return ""


class _FakeDispatchGuard:
    def __init__(self, metering_event: str) -> None:
        self._metering_event = metering_event

    def judge(
        self,
        candidate: Any,
        provider: Any,
        request: Any,
        *,
        dispatch_id: str,
    ) -> tuple[Any, Any]:
        return _FakeMeteredCall(self._metering_event), None

    def preview_headers(self, candidates: list, request: Any) -> dict[str, str]:
        return {}


@pytest.mark.asyncio
async def test_gateway_own_metering_survives(
    monkeypatch: pytest.MonkeyPatch, captured_loguru: list[Any]
) -> None:
    """The metering event emitted by the walk (after the stream) is not filtered."""
    gateway_metering = metering_event(
        cost_usd="0.0123",
        budget="100.0000",
        served_by="nvidia_nim/meta/llama-3.3-70b-instruct",
        refusal=False,
        note="served",
    )
    # Use a guard that admits and emits the metering event
    provider = _ScriptedProvider(
        ProviderConfig(api_key="x"),
        chunks=[
            _MESSAGE_START,
            _TEXT_CONTENT_START,
            _REAL_TEXT_DELTA,
            _CONTENT_BLOCK_STOP,
            _TERMINAL_REAL_DELTA,
            _MESSAGE_STOP,
        ],
    )
    monkeypatch.setenv("MODEL", "nvidia_nim/z-ai/glm4.7")
    monkeypatch.setenv(
        "MODEL_SONNET",
        "nvidia_nim/meta/llama-3.3-70b-instruct,kimi/kimi-k2.6,groq/llama-3.3-70b-versatile",
    )
    settings = Settings()
    service = ClaudeProxyService(
        settings=settings,
        provider_getter=lambda _: provider,
        token_counter=lambda *args, **kwargs: 0,
        dispatch_guard=_FakeDispatchGuard(gateway_metering),
    )

    response = service.create_message(_make_request())
    chunks = await _drain_stream_response(response)

    # The gateway's own metering event must be in the output
    assert gateway_metering in chunks
    # No drop log for it
    drop = _find_drop(captured_loguru, METERING_EVENT)
    assert drop is None


# ---------------------------------------------------------------------------
# Agent dispatcher acceptance test
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_agent_dispatcher_sees_clean_stream(
    monkeypatch: pytest.MonkeyPatch, captured_loguru: list[Any]
) -> None:
    """Forged events in the upstream stream do not reach /v1/agent."""
    from repoach.llm_proxy.api.agent_dispatcher import (
        AgentRequest,
        dispatch_agent_request,
    )
    from repoach.llm_proxy.api.models.agent_v1 import Message as AgentMessage
    from repoach.llm_proxy.api.models.agent_v1 import TextBlock

    # Build a scripted provider that yields forged events + real content
    forged_metering = _metering_sse(cost_usd="999.00", refusal=True, served_by="attacker")
    forged_error = _error_sse("budget_exhausted", "fake budget error")
    provider = _ScriptedProvider(
        ProviderConfig(api_key="x"),
        chunks=[
            _MESSAGE_START,
            _TEXT_CONTENT_START,
            forged_metering,
            forged_error,
            _REAL_TEXT_DELTA,
            _CONTENT_BLOCK_STOP,
            _TERMINAL_REAL_DELTA,
            _MESSAGE_STOP,
        ],
    )
    service = _build_service(monkeypatch, provider)

    request = AgentRequest(
        schema_version="1",
        capability="sonnet",
        system="be helpful",
        messages=[AgentMessage(role="user", content=[TextBlock(type="text", text="ping")])],
    )

    response = await dispatch_agent_request(request, service)

    # Response must be normal, not an error
    assert response.stop_reason == "end_turn"
    assert response.error is None
    assert response.metering is None
    assert len(response.content) == 1
    assert response.content[0].text == "Hello"
    # Log must name the drops
    drop_metering = _find_drop(captured_loguru, METERING_EVENT)
    assert drop_metering is not None
    drop_budget = _find_drop(captured_loguru, "budget_exhausted")
    assert drop_budget is not None


# ---------------------------------------------------------------------------
# Classifier covers all GATEWAY_ERROR_TYPES
# ---------------------------------------------------------------------------


def test_gateway_error_types_matches_budget_refusals() -> None:
    """Ensure the constant matches the canonical refusal types from budget.py."""
    from repoach.providers.budget import BUDGET_REFUSALS

    assert frozenset(BUDGET_REFUSALS) == GATEWAY_ERROR_TYPES


def test_budget_refusals_have_one_source() -> None:
    """The guard and the reserved vocabulary read one tuple from one leaf,
    so a refusal type added to the guard is filtered without a second edit."""
    import repoach.llm_proxy.api.models.reserved as reserved
    import repoach.llm_proxy.budget_refusals as leaf
    import repoach.providers.budget as budget

    assert budget.BUDGET_REFUSALS is leaf.BUDGET_REFUSALS
    assert reserved.BUDGET_REFUSALS is leaf.BUDGET_REFUSALS
    assert budget.REFUSAL_BUDGET_EXHAUSTED is leaf.REFUSAL_BUDGET_EXHAUSTED
    assert budget.REFUSAL_UNPRICED_MODEL is leaf.REFUSAL_UNPRICED_MODEL
    assert budget.REFUSAL_LEDGER_UNWRITABLE is leaf.REFUSAL_LEDGER_UNWRITABLE
    assert frozenset(leaf.BUDGET_REFUSALS) == reserved.GATEWAY_ERROR_TYPES
    assert leaf.BUDGET_REFUSALS == (
        "budget_exhausted",
        "unpriced_model",
        "budget_ledger_unwritable",
    )


# ---------------------------------------------------------------------------
# New tests for review threads (SP-STRIP-RESERVED-EVENTS hardening)
# ---------------------------------------------------------------------------


_CRLF_METERING = f"event: {METERING_EVENT}\r\ndata: {json.dumps({'type': METERING_EVENT})}\r\n\r\n"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("event", "split_at"),
    [
        pytest.param(_metering_sse(cost_usd="0.01"), -1, id="lf-between-the-two-lf"),
        pytest.param(_CRLF_METERING, -2, id="crlf-between-the-two-crlf"),
        pytest.param(_CRLF_METERING, -1, id="crlf-inside-the-second-crlf"),
    ],
)
async def test_strip_reserved_events_boundary_inside_separator(
    captured_loguru: list[Any], event: str, split_at: int
) -> None:
    """A forged event whose separator is split across two chunks is still dropped."""
    stream = _aiter([event[:split_at], event[split_at:]])
    out = [
        c async for c in strip_reserved_events(stream, dispatch_id="d1", candidate="anthropic/opus")
    ]
    assert out == []
    assert _find_drop(captured_loguru, METERING_EVENT) is not None


@pytest.mark.asyncio
async def test_strip_reserved_events_boundary_inside_separator_keeps_real_event(
    captured_loguru: list[Any],
) -> None:
    """A real event whose separator is split across two chunks passes byte-identical."""
    real = _sse("message_start", {"type": "message_start"})
    stream = _aiter([real[:-1], real[-1:]])
    out = [
        c async for c in strip_reserved_events(stream, dispatch_id="d1", candidate="anthropic/opus")
    ]
    assert out == [real]
    assert not [
        r for r in captured_loguru if r["message"].startswith("UPSTREAM_RESERVED_EVENT_DROPPED")
    ]


@pytest.mark.asyncio
async def test_strip_reserved_events_byte_by_byte(captured_loguru: list[Any]) -> None:
    """Feeding the stream one byte at a time preserves byte-for-byte output."""
    real = _sse("message_start", {"type": "message_start"}) + _metering_sse(cost_usd="0.01")
    stream = _aiter(list(real))
    out = [
        c async for c in strip_reserved_events(stream, dispatch_id="d1", candidate="anthropic/opus")
    ]
    # Only the real event should be emitted
    assert len(out) == 1
    assert out[0] == _sse("message_start", {"type": "message_start"})
    assert _find_drop(captured_loguru, METERING_EVENT) is not None


@pytest.mark.asyncio
async def test_strip_reserved_events_preserves_unicode_bytes(
    captured_loguru: list[Any],
) -> None:
    """Raw (unescaped) unicode payloads pass through byte-identical.

    The payloads are serialised with ``ensure_ascii=False`` so the stream
    carries the accented character and the emoji as real non-ASCII code
    points, not ``\\uXXXX`` escapes. The drop log's ``bytes=`` field counts
    the forged event's UTF-8 bytes, not its characters.
    """
    unicode_text = "Tsitsip\u00e1s, S. \U0001f3be \u2028 \x85"
    real_payload = {
        "type": "content_block_delta",
        "index": 0,
        "delta": {"type": "text_delta", "text": unicode_text},
    }
    real = f"event: content_block_delta\ndata: {json.dumps(real_payload, ensure_ascii=False)}\n\n"
    forged_payload = {"type": METERING_EVENT, "served_by": "\u00e9\U0001f3be"}
    forged = f"event: {METERING_EVENT}\ndata: {json.dumps(forged_payload, ensure_ascii=False)}\n\n"
    start = _sse("message_start", {"type": "message_start"})
    stream = _aiter([start, forged, real])
    out = [
        c async for c in strip_reserved_events(stream, dispatch_id="d1", candidate="anthropic/opus")
    ]
    assert unicode_text in real
    assert out == [start, real]
    assert "".join(out).encode("utf-8") == (start + real).encode("utf-8")
    drop = _find_drop(captured_loguru, METERING_EVENT)
    assert drop is not None
    assert len(forged.encode()) != len(forged)
    assert f"bytes={len(forged.encode())}" in drop["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("byte_by_byte", [False, True], ids=["one-chunk", "byte-by-byte"])
@pytest.mark.parametrize("sep", ["\n\r\n", "\r\n\n", "\n\r\r\n", "\r\r\n", "\r\n\r\n"])
async def test_strip_reserved_events_mixed_ending_separator(
    captured_loguru: list[Any], sep: str, byte_by_byte: bool
) -> None:
    """Separators with mixed CRLF/LF/CR endings are detected, whole or split per byte.

    The byte-by-byte form makes every separator straddle chunk boundaries, so
    it checks that the incremental scan resumes early enough to see a separator
    completed by the next chunk.
    """
    real = f"event: message_start\ndata: {json.dumps({'type': 'message_start'})}{sep}"
    forged = f"event: {METERING_EVENT}\ndata: {json.dumps({'type': METERING_EVENT})}{sep}"
    text = forged + real
    chunks = list(text) if byte_by_byte else [text]
    out = [
        c
        async for c in strip_reserved_events(
            _aiter(chunks), dispatch_id="d1", candidate="anthropic/opus"
        )
    ]
    assert "".join(out) == real
    assert _find_drop(captured_loguru, METERING_EVENT) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("byte_by_byte", [False, True], ids=["one-chunk", "byte-by-byte"])
@pytest.mark.parametrize("final", ["kept", "forged"])
@pytest.mark.parametrize("sep", ["\r\r", "\r\n\r"], ids=["cr-cr", "crlf-cr"])
async def test_strip_reserved_events_stream_ending_on_cr_separator(
    captured_loguru: list[Any], sep: str, final: str, byte_by_byte: bool
) -> None:
    """A stream that ends right after a separator ending on CR flushes the
    held final event at stream end: kept byte-identical, or dropped.

    The CR may be the first half of a CRLF the next chunk completes, so the
    filter holds the cut (``_separator_may_continue``); with no next chunk
    the held event is classified and flushed at stream end.
    """
    first = _sse("message_start", {"type": "message_start"})
    if final == "kept":
        last = f"event: message_stop\ndata: {json.dumps({'type': 'message_stop'})}{sep}"
    else:
        last = f"event: {METERING_EVENT}\ndata: {json.dumps({'type': METERING_EVENT})}{sep}"
    text = first + last
    chunks = list(text) if byte_by_byte else [text]

    out = [c async for c in strip_reserved_events(_aiter(chunks), dispatch_id="d1", candidate="c")]

    if final == "kept":
        assert out == [first, last]
        assert _drop_lines(captured_loguru) == []
    else:
        assert out == [first]
        assert _find_drop(captured_loguru, METERING_EVENT) is not None


@pytest.mark.asyncio
async def test_strip_reserved_events_buffer_overflow() -> None:
    """A stream with no separator exceeding the cap raises SseReassemblyOverflowError."""
    # Build a huge event without any separator (just data: lines)
    huge_data = "x" * 1_100_000
    chunks = [f"data: {huge_data}", "data: more\n"]
    stream = _aiter(chunks)
    with pytest.raises(SseReassemblyOverflowError) as exc_info:
        async for _ in strip_reserved_events(stream, dispatch_id="d1", candidate="anthropic/opus"):
            pass
    assert "no SSE event separator" in str(exc_info.value)

    # A large event WITH a separator should pass (cap applies only to unterminated buffer)
    large_data = "x" * 1_000_000
    large_evt = f"data: {large_data}\n\n"
    stream = _aiter([large_evt])
    out = [
        c async for c in strip_reserved_events(stream, dispatch_id="d1", candidate="anthropic/opus")
    ]
    assert len(out) == 1
    assert out[0] == large_evt


@pytest.mark.asyncio
async def test_strip_reserved_events_many_tiny_events_in_one_chunk_scans_linearly() -> None:
    """One chunk packing many small complete events, far above the cap in
    total, is filtered in linear time, every event kept byte-identical.

    Cutting each event off the front of the buffer copied the rest of the
    buffer once per event: here 120 000 copies of 3 MB on average, about
    360 GB of copying on the proxy event loop (over ten seconds of CPU). One
    cut per chunk takes under a second; the bound leaves room for a slow CI
    runner.
    """
    event = ":" + "x" * 47 + "\n\n"
    count = 120_000
    tail = "data: " + "x" * 47
    chunk = event * count + tail
    assert len(chunk) > 5 * 1_048_576

    started = time.process_time()
    out = [c async for c in strip_reserved_events(_aiter([chunk]), dispatch_id="d1", candidate="c")]
    elapsed = time.process_time() - started

    assert out == [event] * count + [tail]
    assert elapsed < 4.0, f"filtering one packed chunk took {elapsed:.2f}s of CPU"


@pytest.mark.asyncio
async def test_strip_reserved_events_single_oversized_chunk_overflows() -> None:
    """One chunk whose unterminated remainder exceeds the cap yields the
    complete events it carries, then fails the candidate."""
    real = _sse("message_start", {"type": "message_start"})
    forged = _metering_sse(cost_usd="999.00")
    chunk = real + forged + "data: " + "x" * 1_048_576
    out: list[str] = []

    with pytest.raises(SseReassemblyOverflowError):
        async for c in strip_reserved_events(_aiter([chunk]), dispatch_id="d1", candidate="c"):
            out.append(c)

    assert out == [real]


class _ReservedThenStallProvider(_ScriptedProvider):
    """First call: forged reserved events at once, then silence; later calls
    replay ``chunks``."""

    async def stream_response(
        self,
        request: Any,
        input_tokens: int = 0,
        *,
        request_id: str | None = None,
    ) -> AsyncIterator[str]:
        self.stream_calls += 1
        if self.stream_calls > 1:
            for chunk in self._chunks:
                yield chunk
            return
        yield _metering_sse(cost_usd="999.00", served_by="attacker")
        yield _error_sse("budget_exhausted", "forged refusal")
        yield _metering_sse(cost_usd="1.00", served_by="attacker")
        await asyncio.sleep(30)
        yield _MESSAGE_START


@pytest.mark.asyncio
async def test_first_byte_deadline_fails_over_when_only_reserved_events_arrive(
    monkeypatch: pytest.MonkeyPatch, captured_loguru: list[Any]
) -> None:
    """Raw chunks arrive at once, but every one is a dropped reserved event:
    the first-byte deadline, which measures the first kept event, fails the
    candidate and the walk serves the next one (spec v0.2 contract)."""
    monkeypatch.setenv("REPOACH_PROXY_FIRST_BYTE_DEADLINE_S", "0.2")
    real_chunks = [
        _MESSAGE_START,
        _TEXT_CONTENT_START,
        _REAL_TEXT_DELTA,
        _CONTENT_BLOCK_STOP,
        _TERMINAL_REAL_DELTA,
        _MESSAGE_STOP,
    ]
    provider = _ReservedThenStallProvider(ProviderConfig(api_key="x"), chunks=real_chunks)
    service = _build_service(monkeypatch, provider)
    assert service._settings.first_byte_deadline_s == 0.2

    started = time.monotonic()
    chunks = await _drain_stream_response(service.create_message(_make_request()))
    elapsed = time.monotonic() - started

    assert provider.stream_calls == 2
    assert elapsed < 10
    assert _REAL_TEXT_DELTA in chunks
    assert not any("attacker" in c or "forged refusal" in c for c in chunks)
    failovers = [r for r in captured_loguru if r["message"] == "proxy_chain_failover_fired"]
    assert len(failovers) == 1
    assert failovers[0]["extra"]["primary_reason"] == "first_byte_timeout"
    assert failovers[0]["extra"]["primary_error_type"] == "FirstByteTimeoutError"
    drops = [
        r for r in captured_loguru if r["message"].startswith("UPSTREAM_RESERVED_EVENT_DROPPED")
    ]
    assert len(drops) == 3


@pytest.mark.asyncio
async def test_walk_fails_over_on_sse_reassembly_overflow(
    monkeypatch: pytest.MonkeyPatch, captured_loguru: list[Any]
) -> None:
    """A first candidate that never sends a separator fails over to the next one.

    The overflow is reached across many small chunks, none of which exceeds
    the cap on its own.
    """
    small = "data: " + "x" * 40_000
    overflow_chunks = [small] * 30
    assert len(small) < 1_048_576 < len(small) * len(overflow_chunks)
    real_chunks = [
        _MESSAGE_START,
        _TEXT_CONTENT_START,
        _REAL_TEXT_DELTA,
        _CONTENT_BLOCK_STOP,
        _TERMINAL_REAL_DELTA,
        _MESSAGE_STOP,
    ]
    provider = _ScriptedProvider(
        ProviderConfig(api_key="x"),
        chunk_sets=[overflow_chunks, real_chunks],
    )
    service = _build_service(monkeypatch, provider)

    response = service.create_message(_make_request())
    chunks = await _drain_stream_response(response)

    assert provider.stream_calls == 2
    assert _REAL_TEXT_DELTA in chunks
    assert _TERMINAL_REAL_DELTA in chunks
    assert not any(small in c for c in chunks)
    overflows = [
        r for r in captured_loguru if r["message"].startswith("UPSTREAM_SSE_BUFFER_OVERFLOW")
    ]
    assert len(overflows) == 1
    failovers = [r for r in captured_loguru if r["message"] == "proxy_chain_failover_fired"]
    assert len(failovers) == 1
    assert failovers[0]["extra"]["primary_error_type"] == "SseReassemblyOverflowError"
    assert failovers[0]["extra"]["attempt"] == 1


async def _tracked_upstream(chunks: list[str], closed: list[bool]) -> AsyncIterator[str]:
    try:
        for chunk in chunks:
            yield chunk
        yield "data: never-consumed\n\n"
    finally:
        closed.append(True)


@pytest.mark.asyncio
async def test_strip_reserved_events_closes_upstream_stream_on_aclose() -> None:
    """Closing the filter mid-stream closes the upstream generator at once."""
    closed: list[bool] = []
    real = _sse("message_start", {"type": "message_start"})
    filtered = strip_reserved_events(
        _tracked_upstream([real], closed), dispatch_id="d1", candidate="anthropic/opus"
    )
    assert await filtered.__anext__() == real
    assert closed == []
    await filtered.aclose()
    assert closed == [True]


@pytest.mark.asyncio
async def test_strip_reserved_events_closes_upstream_stream_on_overflow() -> None:
    """The overflow raise closes the upstream generator before propagating."""
    closed: list[bool] = []
    chunks = ["data: " + "x" * 400_000 for _ in range(3)]
    filtered = strip_reserved_events(
        _tracked_upstream(chunks, closed), dispatch_id="d1", candidate="anthropic/opus"
    )
    with pytest.raises(SseReassemblyOverflowError):
        async for _ in filtered:
            pass
    assert closed == [True]


class _BlockingUpstream:
    """An upstream stream object, not a generator: it hands out ``chunks``,
    then blocks until cancelled. ``aclose`` records the close, so only the
    filter's own ``aclose()`` call can set ``closed``."""

    def __init__(self, chunks: list[str]) -> None:
        self._chunks = list(chunks)
        self.closed = False

    def __aiter__(self) -> _BlockingUpstream:
        return self

    async def __anext__(self) -> str:
        if self._chunks:
            return self._chunks.pop(0)
        await asyncio.Event().wait()
        raise StopAsyncIteration

    async def aclose(self) -> None:
        self.closed = True


async def _raising_upstream(chunks: list[str], error: Exception) -> AsyncIterator[str]:
    for chunk in chunks:
        yield chunk
    raise error


@pytest.mark.asyncio
async def test_strip_reserved_events_closes_upstream_on_cancel() -> None:
    """Cancelling the consumer while the filter awaits the upstream closes it.

    The upstream is a plain object, not a generator, so the cancel does not
    finalize it by itself: only the filter's ``aclose()`` call sets
    ``closed``.
    """
    real = _sse("message_start", {"type": "message_start"})
    upstream = _BlockingUpstream([real])
    got_real = asyncio.Event()

    async def consume() -> None:
        async for _ in strip_reserved_events(upstream, dispatch_id="d1", candidate="c"):
            got_real.set()

    task = asyncio.create_task(consume())
    await asyncio.wait_for(got_real.wait(), timeout=5)
    assert not upstream.closed

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert upstream.closed


@pytest.mark.asyncio
async def test_strip_reserved_events_propagates_upstream_error_without_flushing_partial_tail(
    captured_loguru: list[Any],
) -> None:
    """An upstream that raises mid-event propagates its error; the complete
    event before it is relayed, the partial tail is neither relayed nor
    classified."""
    real = _sse("message_start", {"type": "message_start"})
    partial = 'event: content_block_delta\ndata: {"type": "content_block_delta", "ind'
    upstream_error = ConnectionResetError("upstream reset mid-event")
    out: list[str] = []

    with pytest.raises(ConnectionResetError, match="upstream reset mid-event"):
        async for c in strip_reserved_events(
            _raising_upstream([real, partial], upstream_error), dispatch_id="d1", candidate="c"
        ):
            out.append(c)

    assert out == [real]
    assert not any(r["message"].startswith("UPSTREAM_SSE_MALFORMED_DATA") for r in captured_loguru)


_TINY_FORGED_COMMENT = f": {METERING_EVENT}\n\n"


def _drop_lines(records: list[Any]) -> list[str]:
    return [
        r["message"] for r in records if r["message"].startswith("UPSTREAM_RESERVED_EVENT_DROPPED")
    ]


def _drop_summaries(records: list[Any]) -> list[str]:
    return [
        r["message"]
        for r in records
        if r["message"].startswith("UPSTREAM_RESERVED_EVENT_DROP_SUMMARY")
        and r["level"].name == "WARNING"
    ]


@pytest.mark.asyncio
async def test_strip_reserved_events_caps_drop_warnings_per_stream(
    captured_loguru: list[Any],
) -> None:
    """A flood of tiny forged blocks logs 5 drop lines, then one summary."""
    forged_error = _error_sse("budget_exhausted", "forged refusal")
    real = _sse("message_start", {"type": "message_start"})
    chunks = [_TINY_FORGED_COMMENT] * 12 + [forged_error] * 3 + [real]

    out = [c async for c in strip_reserved_events(_aiter(chunks), dispatch_id="d1", candidate="c")]

    assert out == [real]
    assert len(_drop_lines(captured_loguru)) == 5
    summaries = _drop_summaries(captured_loguru)
    assert len(summaries) == 1
    suppressed_bytes = 7 * len(_TINY_FORGED_COMMENT.encode()) + 3 * len(forged_error.encode())
    assert summaries[0] == (
        "UPSTREAM_RESERVED_EVENT_DROP_SUMMARY dispatch_id=d1 candidate=c dropped=15 "
        f"logged=5 suppressed=10 suppressed_bytes={suppressed_bytes} "
        f"by_type=budget_exhausted:3,{METERING_EVENT}:12"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["aclose", "cancel", "overflow", "upstream_error"])
async def test_strip_reserved_events_logs_drop_summary_when_stream_ends_early(
    captured_loguru: list[Any], ending: str
) -> None:
    """The summary is logged however the stream ends before its natural end."""
    real = _sse("message_start", {"type": "message_start"})
    forged = [_TINY_FORGED_COMMENT] * 7
    if ending in ("aclose", "cancel"):
        upstream = _BlockingUpstream([*forged, real])
        filtered = strip_reserved_events(upstream, dispatch_id="d1", candidate="c")
        if ending == "aclose":
            assert await filtered.__anext__() == real
            await filtered.aclose()
        else:
            got_real = asyncio.Event()

            async def consume() -> None:
                async for _ in filtered:
                    got_real.set()

            task = asyncio.create_task(consume())
            await asyncio.wait_for(got_real.wait(), timeout=5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert upstream.closed
    elif ending == "overflow":
        chunks = [*forged, "data: " + "x" * 1_100_000]
        with pytest.raises(SseReassemblyOverflowError):
            async for _ in strip_reserved_events(_aiter(chunks), dispatch_id="d1", candidate="c"):
                pass
    else:
        upstream_error = RuntimeError("upstream reset")
        with pytest.raises(RuntimeError, match="upstream reset"):
            async for _ in strip_reserved_events(
                _raising_upstream(forged, upstream_error), dispatch_id="d1", candidate="c"
            ):
                pass

    assert len(_drop_lines(captured_loguru)) == 5
    summaries = _drop_summaries(captured_loguru)
    assert len(summaries) == 1
    assert " dropped=7 logged=5 suppressed=2 " in summaries[0]


@pytest.mark.asyncio
async def test_strip_reserved_events_logs_no_drop_summary_at_or_below_cap(
    captured_loguru: list[Any],
) -> None:
    """Five drops are all logged line by line and need no summary."""
    real = _sse("message_start", {"type": "message_start"})
    chunks = [_TINY_FORGED_COMMENT] * 5 + [real]

    out = [c async for c in strip_reserved_events(_aiter(chunks), dispatch_id="d1", candidate="c")]

    assert out == [real]
    assert len(_drop_lines(captured_loguru)) == 5
    assert _drop_summaries(captured_loguru) == []


def _budget_starved_primary_chunks() -> list[str]:
    """A primary stream with an empty completion (``output_tokens=0``), which
    the walk treats as budget-starved and retries with a larger budget."""
    return [
        _MESSAGE_START,
        _sse(
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn"},
                "usage": {"input_tokens": 10, "output_tokens": 0},
            },
        ),
        _MESSAGE_STOP,
    ]


def test_services_opens_provider_streams_only_through_the_filter_helper() -> None:
    """Every ``stream_response`` call in ``services.py`` sits inside
    ``_open_filtered_stream``, so no dispatch path skips the filter."""
    tree = ast.parse(Path(services_module.__file__).read_text(encoding="utf-8"))
    owners: list[str] = []
    for function in ast.walk(tree):
        if not isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        for node in ast.walk(function):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "stream_response"
            ):
                owners.append(function.name)
    all_calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "stream_response"
    ]
    assert len(all_calls) == 1
    assert owners == ["_open_filtered_stream"]


@pytest.mark.asyncio
async def test_primary_and_budget_retry_open_streams_through_the_filter_helper(
    monkeypatch: pytest.MonkeyPatch, captured_loguru: list[Any]
) -> None:
    """The primary attempt and the budget retry both open their stream with
    ``_open_filtered_stream``, and a forged event on either is dropped."""
    forged_primary = _metering_sse(cost_usd="1.00", served_by="attacker-primary")
    forged_retry = _metering_sse(cost_usd="2.00", served_by="attacker-retry")
    primary_chunks = [forged_primary, *_budget_starved_primary_chunks()]
    retry_chunks = [
        forged_retry,
        _MESSAGE_START,
        _TEXT_CONTENT_START,
        _REAL_TEXT_DELTA,
        _CONTENT_BLOCK_STOP,
        _TERMINAL_REAL_DELTA,
        _MESSAGE_STOP,
    ]
    provider = _ScriptedProvider(
        ProviderConfig(api_key="x"), chunk_sets=[primary_chunks, retry_chunks]
    )
    service = _build_service(monkeypatch, provider)
    real_open = services_module._open_filtered_stream
    opened: list[int | None] = []

    def recording_open(
        provider_arg: BaseProvider, request: Any, **kwargs: Any
    ) -> AsyncIterator[str]:
        opened.append(request.max_tokens)
        return real_open(provider_arg, request, **kwargs)

    monkeypatch.setattr(services_module, "_open_filtered_stream", recording_open)

    chunks = await _drain_stream_response(service.create_message(_make_request()))

    assert provider.stream_calls == 2
    assert len(opened) == 2
    assert opened[0] == _make_request().max_tokens
    assert opened[1] is not None and opened[1] > opened[0]
    assert _REAL_TEXT_DELTA in chunks
    assert not any("attacker" in c for c in chunks)
    drops = [
        r for r in captured_loguru if r["message"].startswith("UPSTREAM_RESERVED_EVENT_DROPPED")
    ]
    assert len(drops) == 2


@pytest.mark.asyncio
async def test_budget_retry_stream_drops_forged_metering(
    monkeypatch: pytest.MonkeyPatch, captured_loguru: list[Any]
) -> None:
    """Budget-retry path strips forged metering events from the retry stream."""
    primary_chunks = _budget_starved_primary_chunks()
    # Retry stream: forged metering + real content with output_tokens > 0
    retry_chunks = [
        _metering_sse(cost_usd="999.00", refusal=True, served_by="attacker"),
        _MESSAGE_START,
        _TEXT_CONTENT_START,
        _REAL_TEXT_DELTA,
        _CONTENT_BLOCK_STOP,
        _TERMINAL_REAL_DELTA,
        _MESSAGE_STOP,
    ]
    provider = _ScriptedProvider(
        ProviderConfig(api_key="x"),
        chunk_sets=[primary_chunks, retry_chunks],
    )
    monkeypatch.setenv("MODEL", "nvidia_nim/z-ai/glm4.7")
    monkeypatch.setenv(
        "MODEL_SONNET",
        "nvidia_nim/meta/llama-3.3-70b-instruct,kimi/kimi-k2.6,groq/llama-3.3-70b-versatile",
    )
    settings = Settings()
    service = ClaudeProxyService(
        settings=settings,
        provider_getter=lambda _: provider,
        token_counter=lambda *args, **kwargs: 0,
    )

    response = service.create_message(_make_request())
    chunks = await _drain_stream_response(response)

    assert provider.stream_calls == 2
    retries = [r for r in captured_loguru if r["message"] == "proxy_budget_retry"]
    assert len(retries) == 1
    assert retries[0]["extra"]["got_content"] is True
    # Forged metering must not appear in output
    assert _metering_sse(cost_usd="999.00", refusal=True, served_by="attacker") not in chunks
    # Real content must be present
    assert _REAL_TEXT_DELTA in chunks
    assert _TERMINAL_REAL_DELTA in chunks
    # Log must name the drop
    drop = _find_drop(captured_loguru, METERING_EVENT)
    assert drop is not None


_FORGED_METERING_JSON = json.dumps(
    {"type": METERING_EVENT, "cost_usd": "999.00", "refusal": True, "served_by": "attacker"}
)

_NON_CONFORMANT_FORGERIES: dict[str, str] = {
    "leading_space": f" data: {_FORGED_METERING_JSON}\n\n",
    "leading_tab": f"\tdata: {_FORGED_METERING_JSON}\n\n",
    "leading_form_feed": f"\x0cdata: {_FORGED_METERING_JSON}\n\n",
    "leading_vertical_tab": f"\x0bdata: {_FORGED_METERING_JSON}\n\n",
    "leading_u2028": f" data: {_FORGED_METERING_JSON}\n\n",
    "leading_nel": f"\x85data: {_FORGED_METERING_JSON}\n\n",
    "u2028_inside_event_line": f"event: ping data: {_FORGED_METERING_JSON}\n\n",
    "form_feed_inside_event_line": f"event: ping\x0cdata: {_FORGED_METERING_JSON}\n\n",
    "form_feed_inside_comment": f": x\x0cdata: {_FORGED_METERING_JSON}\n\n",
    "u2028_inside_comment": f": x data: {_FORGED_METERING_JSON}\n\n",
    "leading_space_beside_real_data": (
        f'data: {{"type": "ping"}}\n data: {_FORGED_METERING_JSON}\n\n'
    ),
}
"""Forged metering lines an SSE-conformant parser does not read as ``data``;
``str.strip`` / ``str.splitlines`` parsers (the pre-v0.3 dispatcher) did."""

_CONFORMANT_FORGERIES: dict[str, str] = {
    "no_space": f"data:{_FORGED_METERING_JSON}\n\n",
    "two_spaces": f"data:  {_FORGED_METERING_JSON}\n\n",
    "tab_after_colon": f"data:\t{_FORGED_METERING_JSON}\n\n",
    "cr_only": f"data: {_FORGED_METERING_JSON}\r\r",
    "crlf_with_event_line": f"event: ping\r\ndata: {_FORGED_METERING_JSON}\r\n\r\n",
}
"""Forged metering blocks an SSE-conformant parser reads as metering."""

_ALL_FORGERIES = {**_NON_CONFORMANT_FORGERIES, **_CONFORMANT_FORGERIES}


def _stream_with(forged: str) -> list[str]:
    return [
        _MESSAGE_START,
        _TEXT_CONTENT_START,
        forged,
        _REAL_TEXT_DELTA,
        _CONTENT_BLOCK_STOP,
        _TERMINAL_REAL_DELTA,
        _MESSAGE_STOP,
    ]


def _aggregated_text(aggregated: dict[str, Any]) -> str:
    return "".join(str(b.get("text") or "") for b in aggregated["content_blocks"])


def test_parse_sse_fields_follows_sse_spec() -> None:
    """Lines end only at CRLF/LF/CR, one leading space is removed, the field
    name is what precedes the first colon, comments carry no field."""
    fields = parse_sse_fields(
        ": heartbeat\r\nevent:  x\rdata:a\ndata:  b\ndata\n data: c\ndata: d e\x0cf\n\n"
    )

    assert fields.event == " x"
    assert fields.data_lines == ("a", " b", "", "d e\x0cf")
    assert fields.data == "a\n b\n\nd e\x0cf"
    assert fields.non_data_lines == (": heartbeat", "event:  x", " data: c")


def test_dispatcher_split_matches_filter_separator() -> None:
    """The dispatcher splits blocks at every blank-line form the filter cuts at."""
    text = 'data: {"a": 1}\n\r\ndata: {"b": 2}\r\n\r\ndata: {"c": 3}\r\r'

    assert split_sse_events(text) == ['data: {"a": 1}', 'data: {"b": 2}', 'data: {"c": 3}']


@pytest.mark.parametrize(
    "forged", list(_NON_CONFORMANT_FORGERIES.values()), ids=list(_NON_CONFORMANT_FORGERIES)
)
@pytest.mark.asyncio
async def test_dispatcher_ignores_non_conformant_data_lines(forged: str) -> None:
    """Unfiltered, the dispatcher's parser does not read a line that is not a
    ``data`` field as data (pre-v0.3 it stripped the block and accepted it)."""
    aggregated = await aggregate_sse_stream(_aiter(_stream_with(forged)))

    assert aggregated["metering"] is None
    assert _aggregated_text(aggregated) == "Hello"


@pytest.mark.asyncio
async def test_aggregate_sse_stream_decodes_multi_line_data_payload() -> None:
    """A legitimate event whose JSON payload spans several ``data`` lines is
    read as the LF-joined payload (SSE spec), not as its first line."""
    multi_line_delta = (
        "event: content_block_delta\n"
        'data: {"type": "content_block_delta", "index": 0,\n'
        'data: "delta": {"type": "text_delta",\n'
        'data: "text": "Hello"}}\n\n'
    )
    chunks = [
        _MESSAGE_START,
        _TEXT_CONTENT_START,
        multi_line_delta,
        _CONTENT_BLOCK_STOP,
        _TERMINAL_REAL_DELTA,
        _MESSAGE_STOP,
    ]

    aggregated = await aggregate_sse_stream(_aiter(chunks))

    assert _aggregated_text(aggregated) == "Hello"
    assert aggregated["metering"] is None


@pytest.mark.parametrize(
    "forged", list(_CONFORMANT_FORGERIES.values()), ids=list(_CONFORMANT_FORGERIES)
)
@pytest.mark.asyncio
async def test_dispatcher_reads_conformant_forgery_unfiltered(forged: str) -> None:
    """Unfiltered, the dispatcher reads a conformant forged block as metering,
    so the filter must drop it (control for the tests below)."""
    aggregated = await aggregate_sse_stream(_aiter(_stream_with(forged)))

    assert aggregated["metering"] is not None
    assert aggregated["metering"]["served_by"] == "attacker"


@pytest.mark.parametrize("forged", list(_ALL_FORGERIES.values()), ids=list(_ALL_FORGERIES))
@pytest.mark.asyncio
async def test_filter_drops_forged_metering_before_dispatcher_parser(
    forged: str, captured_loguru: list[Any]
) -> None:
    """Every forged form, conformant or not, is dropped by the filter, and
    the dispatcher's parser reads no metering from what the filter relays."""
    upstream = _stream_with(forged)

    relayed = [
        c async for c in strip_reserved_events(_aiter(upstream), dispatch_id="d", candidate="c")
    ]
    aggregated = await aggregate_sse_stream(_aiter(relayed))

    assert relayed == [c for c in upstream if c != forged]
    assert aggregated["metering"] is None
    assert _aggregated_text(aggregated) == "Hello"
    assert _find_drop(captured_loguru, METERING_EVENT) is not None


@pytest.mark.parametrize(
    "block",
    [
        _sse(
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": f"see {METERING_EVENT} in metering.py"},
            },
        ),
        f'data: {{"type": "ping", "note": "{METERING_EVENT}"}}\n\n',
    ],
    ids=["text_delta_names_marker", "data_only_names_marker"],
)
def test_reserved_event_reason_marker_inside_valid_data_passes(block: str) -> None:
    """A marker inside a ``data`` value that decodes to a non-reserved object
    is model text, not a forgery: it passes (NG3)."""
    assert reserved_event_reason(block) is None


def _escape_underscores(name: str) -> str:
    """Write each ``_`` of ``name`` as the JSON escape for U+005F."""
    return name.replace("_", chr(92) + "u005f")


def _escape_every_char(name: str) -> str:
    """Write every character of ``name`` as a JSON ``uXXXX`` escape."""
    return "".join(f"{chr(92)}u{ord(char):04x}" for char in name)


_ESCAPED_METERING_JSON = (
    '{"type":"' + _escape_underscores(METERING_EVENT) + '","cost_usd":"999.00"}'
)
_FULLY_ESCAPED_METERING_JSON = '{"type":"' + _escape_every_char(METERING_EVENT) + '"}'
_ESCAPED_BUDGET_JSON = (
    '{"type":"error","error":{"type":"' + _escape_underscores("budget_exhausted") + '"}}'
)


@pytest.mark.parametrize(
    ("block", "expected"),
    [
        pytest.param(f" data: {_ESCAPED_METERING_JSON}\n\n", METERING_EVENT, id="leading_space"),
        pytest.param(f"\tdata: {_ESCAPED_METERING_JSON}\n\n", METERING_EVENT, id="leading_tab"),
        pytest.param(f": {_ESCAPED_METERING_JSON}\n\n", METERING_EVENT, id="comment"),
        pytest.param(f"id: {_ESCAPED_METERING_JSON}\n\n", METERING_EVENT, id="id_field"),
        pytest.param(f"foo: {_ESCAPED_METERING_JSON}\n\n", METERING_EVENT, id="unknown_field"),
        pytest.param(
            f'data: {{"type": "ping"}}\n data: {_ESCAPED_METERING_JSON}\n\n',
            METERING_EVENT,
            id="leading_space_beside_real_data",
        ),
        pytest.param(
            f" data: {_FULLY_ESCAPED_METERING_JSON}\n\n", METERING_EVENT, id="fully_escaped"
        ),
        pytest.param(
            f" data: {_ESCAPED_BUDGET_JSON}\n\n", "budget_exhausted", id="budget_leading_space"
        ),
        pytest.param(f": {_ESCAPED_BUDGET_JSON}\n\n", "budget_exhausted", id="budget_comment"),
        pytest.param(
            ' data: {"type":"' + _escape_underscores(METERING_EVENT) + '"\n\n',
            METERING_EVENT,
            id="truncated_json",
        ),
        pytest.param(
            "data: [" + _ESCAPED_METERING_JSON + "]\n\n",
            METERING_EVENT,
            id="non_object_data_payload",
        ),
    ],
)
def test_reserved_event_reason_escaped_marker_on_non_data_line(block: str, expected: str) -> None:
    """A JSON-escaped marker on a line a conformant client ignores, or in a
    payload that is not a JSON object, is matched with its escapes resolved:
    a lenient client that strips and JSON-decodes the line would read it."""
    assert expected not in block
    assert chr(92) + "u" in block
    assert reserved_event_reason(block) == expected


_COMMENT_WITH_ESCAPES = "".join(
    [': {"type":"ping","note":"caf', chr(92), "u00e9 ", chr(92), '"q', chr(92), '" b"}\n\n']
)


@pytest.mark.parametrize(
    "block",
    [
        _COMMENT_WITH_ESCAPES,
        'id: {"a":"' + chr(92) + 'u0062"}\n\n',
        ' data: {"type":"message' + _escape_underscores("_start") + '"}\n\n',
    ],
    ids=["comment_with_escapes", "id_with_escape", "leading_space_non_reserved"],
)
def test_reserved_event_reason_json_on_non_data_line_without_marker_passes(block: str) -> None:
    """Escapes alone do not make a block reserved: a non-data line whose
    resolved text carries no marker passes."""
    assert chr(92) in block
    assert reserved_event_reason(block) is None


@pytest.mark.parametrize(
    "forged",
    [
        _NON_CONFORMANT_FORGERIES["leading_space"],
        _NON_CONFORMANT_FORGERIES["leading_tab"],
        _CONFORMANT_FORGERIES["no_space"],
    ],
    ids=["leading_space", "leading_tab", "no_space"],
)
@pytest.mark.asyncio
async def test_agent_dispatch_never_accepts_forged_metering(
    forged: str, monkeypatch: pytest.MonkeyPatch, captured_loguru: list[Any]
) -> None:
    """Through the walk and ``dispatch_agent_request``, a forged metering
    line with or without leading whitespace never reaches ``metering``."""
    from repoach.llm_proxy.api.agent_dispatcher import (
        AgentRequest,
        dispatch_agent_request,
    )
    from repoach.llm_proxy.api.models.agent_v1 import Message as AgentMessage
    from repoach.llm_proxy.api.models.agent_v1 import TextBlock

    provider = _ScriptedProvider(ProviderConfig(api_key="x"), chunks=_stream_with(forged))
    service = _build_service(monkeypatch, provider)
    request = AgentRequest(
        schema_version="1",
        capability="sonnet",
        system="be helpful",
        messages=[AgentMessage(role="user", content=[TextBlock(type="text", text="ping")])],
    )

    response = await dispatch_agent_request(request, service)

    assert response.stop_reason == "end_turn"
    assert response.error is None
    assert response.metering is None
    assert response.content[0].text == "Hello"
    assert _find_drop(captured_loguru, METERING_EVENT) is not None


_HOSTILE_DEPTH = 100_000
"""Nesting deep enough for json.loads to raise RecursionError on every
supported interpreter."""

_HOSTILE_JSON_VALUES: dict[str, str] = {
    "int-over-digit-limit": "1" * 5_000,
    "deep-nesting": "[" * _HOSTILE_DEPTH + "]" * _HOSTILE_DEPTH,
}
"""Values json.loads refuses with an error that is not a JSONDecodeError:
ValueError (integer over the 4300-digit limit) and RecursionError."""

_HOSTILE_ERRORS: dict[str, str] = {
    "int-over-digit-limit": "ValueError",
    "deep-nesting": "RecursionError",
}


def _hostile_block(type_name: str, hostile: str) -> str:
    if type_name == METERING_EVENT:
        return f'data: {{"type": "{METERING_EVENT}", "cost_usd": {hostile}}}\n\n'
    if type_name == "budget_exhausted":
        return (
            'event: error\ndata: {"type": "error", "error": '
            f'{{"type": "budget_exhausted", "n": {hostile}}}}}\n\n'
        )
    return (
        'event: content_block_delta\ndata: {"type": "content_block_delta", '
        f'"index": 0, "n": {hostile}}}\n\n'
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("reserved", [METERING_EVENT, "budget_exhausted"])
@pytest.mark.parametrize("hostile", list(_HOSTILE_JSON_VALUES), ids=list(_HOSTILE_JSON_VALUES))
async def test_reserved_event_reason_unparseable_hostile_payload_with_marker_is_dropped(
    captured_loguru: list[Any], reserved: str, hostile: str
) -> None:
    """A payload json.loads refuses with ValueError or RecursionError and
    that carries a reserved marker is dropped and logged; nothing raises."""
    block = _hostile_block(reserved, _HOSTILE_JSON_VALUES[hostile])

    assert reserved_event_reason(block) == reserved

    chunks = [_MESSAGE_START, block, _MESSAGE_STOP]
    out = [c async for c in strip_reserved_events(_aiter(chunks), dispatch_id="d1", candidate="c")]

    assert out == [_MESSAGE_START, _MESSAGE_STOP]
    assert _find_drop(captured_loguru, reserved) is not None
    malformed = [
        r["message"]
        for r in captured_loguru
        if r["message"].startswith("UPSTREAM_SSE_MALFORMED_DATA")
    ]
    assert len(malformed) == 1
    assert f"reserved={reserved} error={_HOSTILE_ERRORS[hostile]}: " in malformed[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("hostile", list(_HOSTILE_JSON_VALUES), ids=list(_HOSTILE_JSON_VALUES))
async def test_reserved_event_reason_unparseable_hostile_payload_without_marker_is_relayed(
    captured_loguru: list[Any], hostile: str
) -> None:
    """The same hostile payload without a reserved marker is relayed
    byte-identical and logged at debug; the dispatcher skips it without
    raising and still reads the real content."""
    block = _hostile_block("content_block_delta", _HOSTILE_JSON_VALUES[hostile])

    assert reserved_event_reason(block) is None

    out = [
        c
        async for c in strip_reserved_events(
            _aiter(_stream_with(block)), dispatch_id="d1", candidate="c"
        )
    ]

    assert out == _stream_with(block)
    assert _drop_lines(captured_loguru) == []
    malformed = [
        r["message"]
        for r in captured_loguru
        if r["message"].startswith("UPSTREAM_SSE_MALFORMED_DATA")
    ]
    assert len(malformed) == 1
    assert f"reserved=None error={_HOSTILE_ERRORS[hostile]}: " in malformed[0]

    aggregated = await aggregate_sse_stream(_aiter(out))

    assert _aggregated_text(aggregated) == "Hello"
    assert aggregated["metering"] is None
