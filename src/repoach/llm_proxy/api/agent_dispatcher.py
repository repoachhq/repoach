"""Capability gateway dispatcher (SP-CAPABILITY-GATEWAY).

Translates an incoming :class:`AgentRequest` (``repoach/v1`` shape)
into the Anthropic-style :class:`MessagesRequest` consumed by the
existing proxy pipeline, runs it through
:class:`ClaudeProxyService.create_message`, consumes the resulting
SSE stream, and translates the aggregated message back into an
:class:`AgentResponse`.

The agentic *loop* (multi-turn tool_use ↔ tool_result) is **not** in
scope here — this dispatcher is single-turn-stateless. Multi-turn
orchestration lives in the Python SDK
(``repoach.llm.gateway.run_agent_loop``).
"""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Any

from fastapi import HTTPException
from loguru import logger

from ...llm.capability import CAPABILITY_TO_ALIAS
from ..metering import METERING_EVENT
from ..routing.breaker import SUBSCRIPTION_EXHAUSTED
from ..sse import decode_sse_data, parse_sse_fields, split_sse_events
from .models.agent_v1 import (
    AgentError,
    AgentRequest,
    AgentResponse,
    Metering,
    StopReason,
    TextBlock,
    ToolCallBlock,
    ToolResultBlock,
    ToolResultError,
    ToolResultOk,
    ToolSpec,
    TraceEntry,
    Usage,
)
from .models.agent_v1 import (
    Message as AgentMessage,
)
from .models.anthropic import (
    ContentBlockText,
    ContentBlockToolResult,
    ContentBlockToolUse,
    MessagesRequest,
)
from .models.anthropic import (
    Message as AnthropicMessage,
)
from .models.anthropic import (
    Tool as AnthropicTool,
)
from .models.reserved import GATEWAY_ERROR_TYPES
from .services import ClaudeProxyService

_CAPABILITY_TO_ANTHROPIC_MODEL: dict[str, str] = {
    capability.value: alias for capability, alias in CAPABILITY_TO_ALIAS.items()
}


OUTPUT_CAP_ERROR_CODE = "output_cap_exceeded"
"""The ``AgentError.code`` of a reply that outgrew its output cap (SP-REVIEW-SURVIVES-TRANSPORT-FAILURES D6).

The gateway returned an empty ``end_turn`` for it on #288 (``AGENT_DISPATCH
stop_reason=end_turn tokens=0 n_text_blocks=0``); the reviewer then asked
again, at $2.16 a try. An ``error`` response with this code tells it not to."""

BUDGET_ERROR_CODES: frozenset[str] = GATEWAY_ERROR_TYPES
"""Terminal stream error types of a metered hop refused under ``on_exhausted = refuse`` (reserved: the walk never relays them from an upstream stream, SP-STRIP-RESERVED-EVENTS)."""

ANTHROPIC_TO_AGENT_STOP: dict[str, StopReason] = {
    "end_turn": "end_turn",
    "tool_use": "tool_use",
    "max_tokens": "max_turns",
    "stop_sequence": "end_turn",
    "refusal": "content_filter",
}


async def dispatch_agent_request(
    request: AgentRequest,
    service: ClaudeProxyService,
) -> AgentResponse:
    """Run a single capability-gateway turn and return a :class:`AgentResponse`.

    Args:
        request: ``repoach/v1`` request body.
        service: The existing proxy service that knows how to walk the
            chain stored in MODEL_<CAPABILITY>.

    Returns:
        A populated :class:`AgentResponse`.
    """
    started_ms = _now_ms()
    capability_model = _CAPABILITY_TO_ANTHROPIC_MODEL[request.capability]

    try:
        messages_request = translate_request(request, capability_model)
    except ValueError as exc:
        return _error_response(
            request=request,
            code="invalid_request",
            message=str(exc),
            started_ms=started_ms,
        )

    try:
        response_obj = service.create_message(
            messages_request,
            skip_models=frozenset(request.skip_models),
        )
    except HTTPException as exc:
        detail = exc.detail
        if isinstance(detail, dict) and detail.get("error") == SUBSCRIPTION_EXHAUSTED:
            return _subscription_response(request, str(detail.get("message") or ""), started_ms)
        raise
    aggregated = await aggregate_sse_stream(response_obj.body_iterator)
    elapsed_ms = _now_ms() - started_ms
    failure = aggregated.get("error")
    if failure is not None and failure.get("type") == SUBSCRIPTION_EXHAUSTED:
        return _subscription_response(request, str(failure.get("message") or ""), started_ms)
    if failure is not None and failure.get("type") == OUTPUT_CAP_ERROR_CODE:
        logger.warning(
            "AGENT_DISPATCH_OUTPUT_CAP model={} elapsed_ms={} message={!r}",
            capability_model,
            elapsed_ms,
            str(failure.get("message") or "")[:400],
        )
        return _error_response(
            request=request,
            code=OUTPUT_CAP_ERROR_CODE,
            message=str(failure.get("message") or ""),
            started_ms=started_ms,
        )
    if failure is not None and failure.get("type") in BUDGET_ERROR_CODES:
        logger.warning(
            "AGENT_DISPATCH_BUDGET_REFUSED code={} message={!r}",
            failure.get("type"),
            str(failure.get("message") or "")[:400],
        )
        return _error_response(
            request=request,
            code=str(failure.get("type")),
            message=str(failure.get("message") or ""),
            started_ms=started_ms,
        )
    model_used = aggregated.get("model") or capability_model
    stop_reason = ANTHROPIC_TO_AGENT_STOP.get(aggregated.get("stop_reason") or "", "end_turn")
    usage = aggregated["usage"]
    content = translate_content_blocks(aggregated["content_blocks"])

    text_blocks = [b for b in content if isinstance(b, TextBlock)]
    tool_blocks = [b for b in content if isinstance(b, ToolCallBlock)]
    logger.info(
        (
            "AGENT_DISPATCH model={} stop_reason={} elapsed_ms={} "
            "tokens={} n_text_blocks={} n_tool_calls={} text_preview={!r} "
            "tool_calls={}"
        ),
        model_used,
        stop_reason,
        elapsed_ms,
        usage.total_tokens,
        len(text_blocks),
        len(tool_blocks),
        ("\n".join(b.text for b in text_blocks))[:400],
        [{"name": tc.name, "id": tc.id, "args_preview": str(tc.args)[:200]} for tc in tool_blocks],
    )

    return AgentResponse(
        schema_version="1",
        capability=request.capability,
        stop_reason=stop_reason,
        model_used=model_used,
        content=content,
        usage=usage,
        elapsed_ms=elapsed_ms,
        trace=[
            TraceEntry(
                model=model_used,
                outcome="ok",
                elapsed_ms=elapsed_ms,
                usage=usage,
            )
        ],
        metering=Metering.model_validate(aggregated["metering"])
        if aggregated["metering"]
        else None,
    )


def translate_request(request: AgentRequest, model_alias: str) -> MessagesRequest:
    """Build the Anthropic-style request the existing service consumes."""
    return MessagesRequest(
        model=model_alias,
        max_tokens=request.max_tokens or 1500,
        messages=[_translate_message(m) for m in request.messages],
        system=request.system,
        stream=True,
        temperature=request.temperature,
        tools=[_translate_tool(t) for t in request.tools] or None,
        thinking=request.thinking,
    )


def _translate_message(message: AgentMessage) -> AnthropicMessage:
    """Translate a repoach/v1 message → Anthropic message."""
    role = message.role
    blocks: list[Any] = []
    for block in message.content:
        if isinstance(block, TextBlock):
            blocks.append(ContentBlockText(type="text", text=block.text))
        elif isinstance(block, ToolCallBlock):
            blocks.append(
                ContentBlockToolUse(
                    type="tool_use",
                    id=block.id,
                    name=block.name,
                    input=block.args,
                )
            )
        elif isinstance(block, ToolResultBlock):
            blocks.append(
                ContentBlockToolResult(
                    type="tool_result",
                    tool_use_id=block.tool_call_id,
                    content=_serialise_tool_result(block.result),
                )
            )
        else:
            raise ValueError(f"unknown block type {type(block).__name__}")
    return AnthropicMessage(role=role, content=blocks)


def _serialise_tool_result(result: ToolResultOk | ToolResultError) -> str:
    """Encode a typed tool_result into the string Anthropic expects."""
    if isinstance(result, ToolResultOk):
        return json.dumps({"ok": True, "value": result.value})
    return json.dumps({"ok": False, "error": result.error})


def _translate_tool(tool: ToolSpec) -> AnthropicTool:
    return AnthropicTool(
        name=tool.name,
        description=tool.description,
        input_schema=tool.parameters_schema,
    )


async def aggregate_sse_stream(
    body_iterator: AsyncIterator[bytes | str],
) -> dict[str, Any]:
    """Walk the Anthropic SSE stream and collect the final message.

    Returns a dict with keys:
        * ``content_blocks``: list of ``{type, text|name|id|input_json}`` entries
        * ``stop_reason``: Anthropic stop_reason string (may be empty)
        * ``model``: provider/model id (proxy decorates ``message_start``
          with the resolved model alias)
        * ``usage``: aggregated :class:`Usage` (best effort — every
          count takes the larger of ``message_start`` and
          ``message_delta``: the Messages API reports cumulative counts
          on ``message_delta`` after a placeholder on ``message_start``,
          and a transport that learns the real count only at the end
          reports it there; summing the two counted the placeholder
          output token twice)
        * ``error``: ``{"message", "status_code", "type"}`` of the last in-band
          ``error`` event; else, for a stream that ended with
          ``stop_reason`` ``error`` (an OpenAI-style transport degrades a
          caught upstream failure to error text plus
          ``message_delta.error_status_code``), its text and that status;
          else None.  The gateway's own dispatch ignores it (its failover
          already judged the stream), except an ``output_cap_exceeded``
          error, which it returns as an ``error`` response so the caller
          does not repeat the request, and a budget refusal
          (SP-ANTHROPIC-BUDGET-GUARD), which it returns as an ``error``
          response naming the figures; the in-process direct providers
          (SP-UNIVERSAL-PROVIDERS) have no failover and read it to raise
          a typed error instead of returning an empty answer.
        * ``metering``: the merged ``repoach_metering`` events the gateway's
          budget guard emitted (cost, running total, a refused hop and who
          served instead), None when there were none.  ``cost_usd`` is the
          sum over the events (a billed hop that failed over, then the one
          that served); every other key is the last event's, so ``budget``
          is the latest running total.
    """
    blocks_by_index: dict[int, dict[str, Any]] = {}
    stop_reason: str = ""
    model: str = ""
    input_tokens = 0
    output_tokens = 0
    reasoning_tokens = 0
    cache_read_tokens = 0
    cache_write_tokens = 0
    error: dict[str, Any] | None = None
    delta_error_status: int | None = None
    metering: dict[str, Any] = {}

    async for chunk in body_iterator:
        text = chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk
        for raw_event in split_sse_events(text):
            data = _parse_sse_data(raw_event)
            if not data:
                continue
            event_type = data.get("type") or ""
            if event_type == "message_start":
                msg = data.get("message", {}) or {}
                model = str(msg.get("model") or "") or model
                usage = msg.get("usage") or {}
                input_tokens = max(input_tokens, int(usage.get("input_tokens") or 0))
                output_tokens = max(output_tokens, int(usage.get("output_tokens") or 0))
                cache_read_tokens = max(
                    cache_read_tokens, int(usage.get("cache_read_input_tokens") or 0)
                )
                cache_write_tokens = max(
                    cache_write_tokens, int(usage.get("cache_creation_input_tokens") or 0)
                )
            elif event_type == "content_block_start":
                idx = int(data.get("index") or 0)
                cb = data.get("content_block") or {}
                blocks_by_index[idx] = {
                    "type": cb.get("type"),
                    "id": cb.get("id"),
                    "name": cb.get("name"),
                    "text": "",
                    "input_json": "",
                }
            elif event_type == "content_block_delta":
                idx = int(data.get("index") or 0)
                delta = data.get("delta") or {}
                target = blocks_by_index.setdefault(
                    idx,
                    {"type": None, "id": None, "name": None, "text": "", "input_json": ""},
                )
                if delta.get("type") == "text_delta":
                    target["text"] += str(delta.get("text") or "")
                elif delta.get("type") == "input_json_delta":
                    target["input_json"] += str(delta.get("partial_json") or "")
            elif event_type == "message_delta":
                delta = data.get("delta") or {}
                if delta.get("stop_reason"):
                    stop_reason = str(delta.get("stop_reason"))
                usage = data.get("usage") or {}
                output_tokens = max(output_tokens, int(usage.get("output_tokens") or 0))
                input_tokens = max(input_tokens, int(usage.get("input_tokens") or 0))
                cache_read_tokens = max(
                    cache_read_tokens, int(usage.get("cache_read_input_tokens") or 0)
                )
                cache_write_tokens = max(
                    cache_write_tokens, int(usage.get("cache_creation_input_tokens") or 0)
                )
                reasoning_tokens += int(data.get("reasoning_tokens") or 0)
                status = data.get("error_status_code")
                if isinstance(status, int):
                    delta_error_status = status
            elif event_type == METERING_EVENT:
                earlier_cost = metering.get("cost_usd")
                metering.update({k: v for k, v in data.items() if k != "type" and v is not None})
                if earlier_cost is not None and data.get("cost_usd") is not None:
                    metering["cost_usd"] = str(
                        Decimal(str(earlier_cost)) + Decimal(str(data["cost_usd"]))
                    )
            elif event_type == "error":
                payload = data.get("error") or {}
                status = payload.get("status_code")
                error = {
                    "message": str(payload.get("message") or ""),
                    "status_code": status if isinstance(status, int) else None,
                    "type": str(payload.get("type") or ""),
                }

    ordered_blocks = [blocks_by_index[i] for i in sorted(blocks_by_index)]
    if error is None and stop_reason == "error":
        error = {
            "message": "".join(str(b.get("text") or "") for b in ordered_blocks).strip(),
            "status_code": delta_error_status,
            "type": "",
        }
    return {
        "content_blocks": ordered_blocks,
        "stop_reason": stop_reason,
        "model": model,
        "usage": Usage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=input_tokens + output_tokens,
            reasoning_tokens=reasoning_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_write_tokens=cache_write_tokens,
        ),
        "error": error,
        "metering": metering or None,
    }


def _parse_sse_data(raw_event: str) -> dict[str, Any] | None:
    """Return the JSON object one SSE block's data payload carries, else None.

    The block is read with :func:`~repoach.llm_proxy.sse.parse_sse_fields`
    and :func:`~repoach.llm_proxy.sse.decode_sse_data`, the parser the walk's
    reserved-event filter classifies blocks with, so nothing read here as
    metering or a budget refusal can have been relayed by that filter
    (SP-STRIP-RESERVED-EVENTS v0.3).

    Args:
        raw_event: One SSE block.

    Returns:
        The decoded object, or None for no data, ``[DONE]`` or a payload
        that is not a JSON object (logged at debug level).
    """
    decoded = decode_sse_data(parse_sse_fields(raw_event))
    if decoded.error is not None:
        logger.debug("agent_dispatcher.sse_parse_skip error={}", decoded.error[:120])
    return decoded.payload


def translate_content_blocks(blocks: list[dict[str, Any]]) -> list[Any]:
    """Translate raw aggregated blocks → typed repoach/v1 content.

    Unknown block types (``thinking``, ``redacted_thinking``, …) are
    silently dropped because they don't fit the ``repoach/v1``
    vocabulary and never carry actionable signal for the client.
    """
    out: list[Any] = []
    for block in blocks:
        block_type = block.get("type")
        if block_type == "text":
            text = str(block.get("text") or "")
            out.append(TextBlock(type="text", text=text))
        elif block_type == "tool_use":
            args_raw = block.get("input_json") or "{}"
            try:
                args = json.loads(args_raw) if args_raw else {}
            except json.JSONDecodeError:
                args = {"_raw_args": args_raw}
            out.append(
                ToolCallBlock(
                    type="tool_call",
                    id=str(block.get("id") or ""),
                    name=str(block.get("name") or ""),
                    args=args,
                )
            )
    return out


def _now_ms() -> int:
    return time.monotonic_ns() // 1_000_000


def _subscription_response(request: AgentRequest, message: str, started_ms: int) -> AgentResponse:
    """Return the ``subscription_exhausted`` error of a chain that lost its last hop to the limit.

    SP-SUBSCRIPTION-LIMIT-IS-NAMED D4: the caller gets the sentence that
    names the provider and when its hold lifts, as an error it does not
    retry, instead of an empty answer or a ``breaker-tripped`` 502.
    """
    logger.warning("AGENT_DISPATCH_SUBSCRIPTION_EXHAUSTED message={!r}", message[:400])
    return _error_response(
        request=request,
        code=SUBSCRIPTION_EXHAUSTED,
        message=message,
        started_ms=started_ms,
    )


def _error_response(
    *,
    request: AgentRequest,
    code: str,
    message: str,
    started_ms: int,
) -> AgentResponse:
    """Build an `error`-typed AgentResponse (an invalid request, a reply past its output cap)."""
    elapsed_ms = _now_ms() - started_ms
    return AgentResponse(
        schema_version="1",
        capability=request.capability,
        stop_reason="error",
        model_used=None,
        content=[],
        usage=Usage(input_tokens=0, output_tokens=0, total_tokens=0),
        elapsed_ms=elapsed_ms,
        trace=[],
        error=AgentError(code=code, message=message),
    )
