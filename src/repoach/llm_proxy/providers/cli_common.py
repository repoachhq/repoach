"""Helpers shared by the CLI subprocess providers.

A CLI provider flattens an Anthropic ``Messages`` request into one text
prompt, spawns a CLI child per request and must never leave it running.
The request readers, the output-token estimate and the child teardown
live here, under public names, so a provider does not import another
provider's private helpers. ``cli_result_error`` and the usage-limit path
stay in ``claude_code``: they read that CLI's result payload.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
from collections.abc import Mapping
from typing import Any

from loguru import logger

SUBPROCESS_KILL_GRACE_S: float = 2.0
"""Seconds a CLI child gets to exit after SIGTERM before SIGKILL."""

CLI_OUTPUT_CAP_ERROR = "max_output_tokens"
"""The ``api_error`` the CLI reports when a reply outgrew the output cap set for it."""

CLI_ERROR_TEXT_MAX_CHARS = 2000
"""The most of the CLI's ``result`` text an error message keeps."""


def thinking_disabled(request: Any) -> bool:
    """Return True when the request itself turns thinking off (``{"type": "disabled"}``)."""
    thinking = getattr(request, "thinking", None)
    kind = thinking.get("type") if isinstance(thinking, dict) else getattr(thinking, "type", None)
    enabled = (
        thinking.get("enabled")
        if isinstance(thinking, dict)
        else getattr(thinking, "enabled", None)
    )
    return kind == "disabled" or enabled is False


def send_signal(proc: asyncio.subprocess.Process, sig: int, *, group: bool) -> None:
    """Send ``sig`` to ``proc``, or to its whole process group when ``group``.

    The single-process path keeps ``terminate`` / ``kill`` (SIGTERM /
    SIGKILL), exactly the calls the gateway always made.
    """
    if group:
        os.killpg(proc.pid, sig)
    elif sig == signal.SIGKILL:
        proc.kill()
    else:
        proc.terminate()


async def kill_subprocess_on_exit(
    proc: asyncio.subprocess.Process, req_tag: str, *, log_prefix: str, group: bool = False
) -> None:
    """Ensure ``proc`` is not left running past the end of a stream call.

    Best-effort, never raises: sends SIGTERM and waits up to
    ``SUBPROCESS_KILL_GRACE_S`` seconds for a clean exit; escalates to
    SIGKILL and waits again if the child is still alive. A no-op if the
    process has already exited or already vanished.

    Args:
        proc: The spawned CLI child process.
        req_tag: Request-id log suffix for correlating cleanup log
            lines with the originating request.
        log_prefix: Provider tag that starts every teardown log tag, so
            ``CLAUDE_CODE`` yields ``CLAUDE_CODE_SUBPROCESS_KILL_RACE``.
        group: Signal the child's whole process group (it was spawned as
            a session leader), so the helpers the CLI starts die with it.
    """
    if proc.returncode is not None:
        return
    try:
        send_signal(proc, signal.SIGTERM, group=group)
    except ProcessLookupError as exc:
        logger.debug(
            "{}_SUBPROCESS_KILL_RACE:{} pid={} terminate raced with exit ({})",
            log_prefix,
            req_tag,
            proc.pid,
            exc,
        )
        return
    try:
        await asyncio.wait_for(proc.wait(), timeout=SUBPROCESS_KILL_GRACE_S)
        return
    except asyncio.TimeoutError:
        logger.warning(
            "{}_SUBPROCESS_KILL_ESCALATE:{} pid={} still alive {}s after SIGTERM, sending SIGKILL",
            log_prefix,
            req_tag,
            proc.pid,
            SUBPROCESS_KILL_GRACE_S,
        )
    try:
        send_signal(proc, signal.SIGKILL, group=group)
    except ProcessLookupError as exc:
        logger.debug(
            "{}_SUBPROCESS_KILL_RACE:{} pid={} kill raced with exit ({})",
            log_prefix,
            req_tag,
            proc.pid,
            exc,
        )
        return
    await proc.wait()


def extract_tool_meta(tool: Any) -> tuple[str, str, dict[str, Any] | None]:
    """Pull (name, description, input_schema) from an Anthropic / OpenAI tool entry.

    Supports three input shapes:

    * OpenAI dict form
      ``{"type": "function", "function": {"name": ..., "parameters": ...}}``
    * Anthropic dict form
      ``{"name": ..., "description": ..., "input_schema": ...}``
    * Pydantic-like object exposing ``name`` / ``description`` /
      ``input_schema`` (or a nested ``function`` attribute for
      OpenAI ergonomics).
    """
    if isinstance(tool, dict):
        if isinstance(tool.get("function"), dict):
            fn = tool["function"]
            return (
                str(fn.get("name") or ""),
                str(fn.get("description") or ""),
                fn.get("parameters") if isinstance(fn.get("parameters"), dict) else None,
            )
        return (
            str(tool.get("name") or ""),
            str(tool.get("description") or ""),
            tool.get("input_schema") if isinstance(tool.get("input_schema"), dict) else None,
        )
    name = getattr(tool, "name", None)
    if name is None and hasattr(tool, "function"):
        fn = tool.function
        return (
            str(getattr(fn, "name", "") or ""),
            str(getattr(fn, "description", "") or ""),
            getattr(fn, "parameters", None),
        )
    return (
        str(name or ""),
        str(getattr(tool, "description", "") or ""),
        getattr(tool, "input_schema", None),
    )


def extract_system_prompt(request: Any) -> str:
    """Extract a flat system prompt string from the request."""
    system = getattr(request, "system", None)
    if system is None:
        return ""
    if isinstance(system, str):
        return system
    if isinstance(system, list):
        chunks: list[str] = []
        for entry in system:
            if isinstance(entry, str):
                chunks.append(entry)
            elif isinstance(entry, dict):
                text = entry.get("text") or entry.get("content") or ""
                if isinstance(text, str):
                    chunks.append(text)
            else:
                text = getattr(entry, "text", None)
                if isinstance(text, str):
                    chunks.append(text)
        return "\n\n".join(chunks)
    return str(system)


def role_of(msg: Any) -> str:
    """Return the role of ``msg`` (``user`` when absent)."""
    if isinstance(msg, dict):
        return str(msg.get("role") or "user")
    return str(getattr(msg, "role", "user"))


def content_text(msg: Any) -> str:
    """Extract the human-readable text from a message content payload."""
    content = msg.get("content") if isinstance(msg, dict) else getattr(msg, "content", None)
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks: list[str] = []
        for entry in content:
            if isinstance(entry, str):
                chunks.append(entry)
                continue
            if isinstance(entry, dict):
                etype = entry.get("type")
                if etype == "text":
                    chunks.append(str(entry.get("text") or ""))
                elif etype == "tool_use":
                    chunks.append(
                        f"<tool_use>{json.dumps({'name': entry.get('name'), 'args': entry.get('input')})}</tool_use>"
                    )
                elif etype == "tool_result":
                    result = entry.get("content")
                    if isinstance(result, list):
                        inner = "".join(
                            str(item.get("text", "")) if isinstance(item, dict) else str(item)
                            for item in result
                        )
                    else:
                        inner = str(result or "")
                    chunks.append(f"<tool_result>{inner}</tool_result>")
                elif "text" in entry:
                    chunks.append(str(entry.get("text") or ""))
                continue
            etype = getattr(entry, "type", None)
            if etype == "text":
                chunks.append(str(getattr(entry, "text", "") or ""))
            elif etype == "tool_use":
                chunks.append(
                    f"<tool_use>{json.dumps({'name': getattr(entry, 'name', None), 'args': getattr(entry, 'input', None)})}</tool_use>"
                )
            elif etype == "tool_result":
                chunks.append(f"<tool_result>{getattr(entry, 'content', '')}</tool_result>")
        return "\n".join(c for c in chunks if c)
    return str(content)


def resolve_output_tokens(payload: Mapping[str, Any], text_chars: int) -> int:
    """Pick the best output-token estimate for the terminal ``message_delta``.

    The proxy's :func:`peek_for_content` failover oracle keys off
    ``message_delta.usage.output_tokens > 0`` ; emitting ``0`` (or never
    emitting ``message_delta`` at all) makes the proxy mark this
    candidate dead and skip to the next chain entry — an outright
    breakage of the Claude Max code path observed via
    ``tests/smoke/test_provider_chains_reachability.py`` on 2026-05-09.

    Order of preference :

    1. ``payload["usage"]["output_tokens"]`` — what the CLI itself reports
       when the upstream session populates it (newer Claude Code releases
       expose this).
    2. ``ceil(text_chars / 4)`` — a conservative chars-to-tokens estimate
       that yields a non-zero positive integer whenever the model emitted
       any text or tool_use payload.
    3. ``1`` — a sentinel for empty completions ; better than ``0`` so
       the proxy doesn't classify a clean ``end_turn`` with no output
       as a transport failure.

    Args:
        payload: Decoded JSON object returned by the Claude Code CLI.
        text_chars: Total number of text characters streamed to the
            client (excludes tool_use payload, which is bookkept by the
            tool blocks themselves).

    Returns:
        A positive integer suitable for ``message_delta.usage.output_tokens``.
    """
    usage = payload.get("usage")
    if isinstance(usage, dict):
        candidate = usage.get("output_tokens")
        if isinstance(candidate, int) and candidate > 0:
            return candidate
    if text_chars > 0:
        return max(1, (text_chars + 3) // 4)
    return 1
