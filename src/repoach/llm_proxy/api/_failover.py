"""Chain-failover helpers for the proxy dispatcher (SP-PROXY-CHAIN-FAILOVER).

The proxy iterates the resolved chain when streaming a response: each
candidate provider is tried in turn until one yields meaningful content
within the peek window.  This module isolates the SSE event inspection
so the policy can be unit-tested without touching the FastAPI service.

Failure modes considered transient and triggering failover:

- Exceptions during ``stream_response`` startup or first-event yield —
  including ``httpx.TransportError`` / ``TimeoutException`` /
  ``RemoteProtocolError`` and OpenAI-style ``APIConnectionError``.
- A completed stream whose final ``message_delta.usage.output_tokens``
  is zero.  This catches both the silent NIM transport-error symptom
  (``RemoteProtocolError: Server disconnected without sending a
  response`` → empty completion) **and** the variant where the NIM
  provider disguises the connection error as a fake text content block
  (``content_block_delta`` with ``text_delta = "Connection error.
  (request_id=…)"``) — observed live on 2026-05-04 17:31.  In both
  cases the upstream produced zero billable tokens, so any text we
  saw is a synthetic placeholder, not real model output.
- A non-zero ``stop_reason`` of ``"error"`` reported by any
  ``message_delta``.
- A native Anthropic ``error`` event, the shape the Anthropic Messages
  transport degrades a caught upstream failure to.  Its ``status_code``
  and ``type`` are kept on the :class:``PeekResult`` so the dispatcher can
  name the cause and tell a rejected request from a provider outage
  (SP-REVIEW-SURVIVES-TRANSPORT-FAILURES D12).  Before this rule the event
  was ignored and the stream was misread as ``output_tokens_zero``.
- A completed stream whose accumulated ``text_delta`` content is
  empty or whitespace-only **even when** ``output_tokens > 0``
  (SP-PROXY-FAILOVER-WHITESPACE — observed live 2026-05-21 17:09
  on PR #175 Sentinel pass : Kimi K2.6 returned a single space
  ``" "`` with ``output_tokens=1`` ; the previous rules treated
  that as success, but the downstream reviewer's parser strips
  whitespace and classifies the response as TRANSPORT failure
  anyway).  Whitespace-only text carries no information — the
  upstream is effectively silent — so the chain failover must
  take over rather than letting the empty reply reach the caller.

Failure modes **not** triggering failover (genuine model output):

- A ``content_block_start`` of type ``tool_use`` (the model picked a
  tool — that's what we wanted).  Note : the tool-use shortcut wins
  unconditionally ; the whitespace check applies only to
  text-only completions where ``tool_use`` was never seen.
- A ``message_delta.usage.output_tokens > 0`` after the stream
  completes **and** at least one non-whitespace character was
  emitted via ``content_block_delta.text_delta``.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass

from loguru import logger

from ..metering import METERING_EVENT
from .models.reserved import GATEWAY_ERROR_TYPES


class FirstByteTimeoutError(Exception):
    """Raised when a stream's first SSE chunk misses its deadline.

    Distinct from the transport-level ``http_read_timeout``
    (``providers/base.py``), which only bounds the gap between two
    already-started reads: this error fires when a hop accepts the
    connection and then sends nothing at all, a state otherwise
    indistinguishable from a legitimately slow-but-alive stream until
    the full read timeout elapses.
    """


@dataclass(frozen=True, slots=True)
class PeekResult:
    """Outcome of inspecting an SSE event stream for content.

    Attributes:
        buffered: All events buffered from the stream, in order.  When
            :attr:`got_content` is ``True`` the caller forwards these
            events to the client; when ``False`` they are discarded
            and the next chain candidate is tried.
        got_content: ``True`` if the stream represents a successful
            upstream response — either a ``tool_use`` content block
            was emitted, or the final ``message_delta`` reported a
            non-zero ``usage.output_tokens``.
        stream_done: ``True`` once the stream emitted ``message_stop``.
            ``False`` when :func:`peek_for_content` exited early after a
            per-chunk terminal-error signal fired (``stop_reason == "error"``
            on a ``message_delta``, or the documented disguised-error text
            pattern) — in that case the remaining chunks were never read and
            the caller's ``stream`` was explicitly closed via ``aclose()``
            instead of drained to completion.
        looks_budget_starved: ``True`` when ``got_content`` is ``False``
            because the stream completed normally but produced no usable
            text (``output_tokens`` was zero, or the text was
            whitespace-only) — the signature of a model whose hidden
            reasoning consumed the whole ``max_tokens`` budget.
            ``False`` for a transport/error empty, which must not be
            retried.  The dispatcher retries a budget-starved candidate
            with a larger budget before failing over
            (SP-PROXY-THINKING-BUDGET-RETRY).
        final_output_tokens: The ``usage.output_tokens`` from the final
            ``message_delta`` emitted by the stream, if any.
            ``None`` when no ``message_delta`` arrived before
            ``message_stop`` (or stream exhaustion).  Exposed so
            callers can compute tokens-per-second for slow-completion
            policies without re-parsing the buffered stream.
        upstream_status_code: The real upstream HTTP status code recovered
            from the terminal ``message_delta``'s ``error_status_code``
            field, when the transport carried one through
            (SP-BREAKER-LIVE-REASONS).  ``None`` for a genuinely
            content-less, non-errored stream, or when the transport could
            not recover a status — callers must fall back to the generic
            ``empty_completion`` reason in that case, never worse than
            before this field existed.  Also read from a native Anthropic
            ``error`` event's ``error.status_code``.
        upstream_error_type: The Anthropic error type of the upstream
            failure (e.g. ``invalid_request_error``), read from a native
            ``error`` event's ``error.type`` or a terminal ``message_delta``'s
            ``error_type``.  ``None`` when the stream carried neither.
    """

    buffered: list[str]
    got_content: bool
    stream_done: bool
    looks_budget_starved: bool = False
    final_output_tokens: int | None = None
    upstream_status_code: int | None = None
    upstream_error_type: str | None = None


_EVENT_TYPE_PATTERN = re.compile(r"^event:\s*(\S+)", re.MULTILINE)
_DATA_LINE_PATTERN = re.compile(r"^data:\s*(.*)$", re.MULTILINE)
_DISGUISED_ERROR_TEXT_PATTERN = re.compile(r"^Connection error\.\s*\(request_id=")


def _parse_event(chunk: str) -> tuple[str | None, dict | None]:
    """Extract ``(event_type, data_obj)`` from a single SSE chunk.

    Returns ``(None, None)`` for chunks that do not contain a parseable
    event/data pair (heartbeats, partial buffers, comments).
    """
    type_match = _EVENT_TYPE_PATTERN.search(chunk)
    data_match = _DATA_LINE_PATTERN.search(chunk)
    if type_match is None or data_match is None:
        return None, None
    raw = data_match.group(1).strip()
    if not raw or raw == "[DONE]":
        return type_match.group(1), None
    try:
        return type_match.group(1), json.loads(raw)
    except json.JSONDecodeError:
        return type_match.group(1), None


def _is_tool_use_start(event_type: str | None, data: dict | None) -> bool:
    if event_type != "content_block_start" or data is None:
        return False
    block = data.get("content_block") or {}
    return block.get("type") == "tool_use"


def _message_delta_usage(event_type: str | None, data: dict | None) -> dict | None:
    if event_type != "message_delta" or data is None:
        return None
    usage = data.get("usage")
    return usage if isinstance(usage, dict) else None


def _message_delta_error_status(event_type: str | None, data: dict | None) -> int | None:
    if event_type != "message_delta" or data is None:
        return None
    status = data.get("error_status_code")
    return status if isinstance(status, int) else None


def _message_delta_error_type(event_type: str | None, data: dict | None) -> str | None:
    if event_type != "message_delta" or data is None:
        return None
    error_type = data.get("error_type")
    return error_type if isinstance(error_type, str) else None


def _error_event_payload(event_type: str | None, data: dict | None) -> dict | None:
    """Return the ``error`` object of a native Anthropic ``error`` event.

    ``None`` for any other event type, an unparseable chunk, or an
    ``error`` event whose ``error`` field is not an object.
    """
    if event_type != "error" or data is None:
        return None
    payload = data.get("error")
    return payload if isinstance(payload, dict) else None


def _message_delta_stop_reason(event_type: str | None, data: dict | None) -> str | None:
    if event_type != "message_delta" or data is None:
        return None
    delta = data.get("delta") or {}
    reason = delta.get("stop_reason")
    return reason if isinstance(reason, str) else None


def _marks_stream_end(event_type: str | None) -> bool:
    return event_type == "message_stop"


def _text_delta(event_type: str | None, data: dict | None) -> str | None:
    if event_type != "content_block_delta" or data is None:
        return None
    delta = data.get("delta") or {}
    if delta.get("type") != "text_delta":
        return None
    text = delta.get("text")
    return text if isinstance(text, str) else None


def chunk_is_tool_use_start(chunk: str) -> bool:
    """Return whether an SSE chunk is a ``content_block_start`` for a
    ``tool_use`` block.  These cannot be faked by transport-error
    handlers (NIM disguises errors as text, never as tool_use), so
    they are an unambiguous success signal."""
    event_type, data = _parse_event(chunk)
    return _is_tool_use_start(event_type, data)


def chunk_message_delta_usage(chunk: str) -> dict | None:
    """Return the ``usage`` payload of a terminal ``message_delta`` chunk.

    Returns ``None`` for any other event type or unparseable chunk.
    """
    event_type, data = _parse_event(chunk)
    return _message_delta_usage(event_type, data)


def chunk_message_delta_error_status(chunk: str) -> int | None:
    """Return the recovered upstream HTTP status of a terminal ``message_delta``.

    ``None`` for any other event type, an unparseable chunk, or a
    ``message_delta`` whose ``error_status_code`` field is absent or not
    an integer — the transport only sets this field when it caught a
    real upstream exception it could map to a status
    (SP-BREAKER-LIVE-REASONS).
    """
    event_type, data = _parse_event(chunk)
    return _message_delta_error_status(event_type, data)


def chunk_message_delta_stop_reason(chunk: str) -> str | None:
    """Return the ``stop_reason`` of a terminal ``message_delta`` chunk."""
    event_type, data = _parse_event(chunk)
    return _message_delta_stop_reason(event_type, data)


def chunk_marks_stream_end(chunk: str) -> bool:
    """Return whether a chunk is a normal ``message_stop`` terminator."""
    event_type, _ = _parse_event(chunk)
    return _marks_stream_end(event_type)


def chunk_text_delta(chunk: str) -> str | None:
    """Return the text payload of a ``content_block_delta`` text chunk.

    The helper isolates the SSE event inspection so callers (notably
    :func:`peek_for_content`) can accumulate text content across the
    stream without re-implementing the parse + type-check chain.

    Args:
        chunk: A single SSE chunk as produced by the upstream
            provider's ``stream_response`` iterator.  Heartbeats,
            partial buffers, and comments are accepted and yield
            ``None``.

    Returns:
        The literal ``text`` field of the inner delta when the chunk
        is a ``content_block_delta`` whose ``delta.type`` is
        ``"text_delta"``.  May be the empty string when the upstream
        emitted an empty ``text`` field — callers should treat
        empty / whitespace-only payloads as carrying no real
        information (SP-PROXY-FAILOVER-WHITESPACE).
        Returns ``None`` for any other event type, unparseable
        chunks, or deltas of a different type (e.g.
        ``input_json_delta`` for tool calls).
    """
    event_type, data = _parse_event(chunk)
    return _text_delta(event_type, data)


def text_is_disguised_error(text: str) -> bool:
    """Return whether accumulated ``text_delta`` content opens with the
    documented NIM disguised-connection-error signature.

    Matches the literal shape observed live on 2026-05-04 17:31 (module
    docstring above): a synthetic ``"Connection error. (request_id=…)"``
    text block a broken upstream emits in place of a real completion.
    Any other text, including partial prefixes still arriving, returns
    ``False``.
    """
    return _DISGUISED_ERROR_TEXT_PATTERN.match(text) is not None


async def peek_for_content(
    stream: AsyncIterator[str],
    *,
    first_byte_deadline_s: float | None = None,
) -> PeekResult:
    """Drain the stream and decide whether it carried real content.

    Reads chunks until ``message_stop``, the iterator is exhausted, or
    a per-chunk terminal-error signal fires, buffering them so the
    caller can replay them on success.

    Decision rule (in order):

    1. If any ``message_delta`` carried ``stop_reason == "error"``,
       the stream is a failure regardless of any prior content. This
       signal is checked per-chunk and breaks the drain the instant it
       fires, without waiting for ``message_stop``.  A native Anthropic
       ``error`` event is the same terminal signal, reported as
       ``upstream_error`` with its status and error type.
    2. If the accumulated ``text_delta`` content matches
       :func:`text_is_disguised_error`, the stream is a failure. Also
       checked per-chunk and breaks the drain immediately — this is
       the common case for the disguised NIM connection error, which
       previously required draining to the terminal ``message_delta``
       to see ``output_tokens == 0``.
    3. If any chunk is a ``content_block_start`` of type ``tool_use``,
       the response is real (NIM never disguises errors as tool_use).
    4. Otherwise, the final ``message_delta.usage.output_tokens`` is
       authoritative: ``> 0`` means real model output ; ``0`` (or no
       ``message_delta`` at all) means transient failure — even if
       earlier ``content_block_*`` events appeared, those are the
       provider's synthetic error placeholder.
    5. **SP-PROXY-FAILOVER-WHITESPACE** : when ``output_tokens > 0``
       *and* no ``tool_use`` block was seen, the accumulated
       ``text_delta`` content must contain at least one
       non-whitespace character.  Otherwise the upstream produced
       only whitespace — observed live with Kimi K2.6 returning
       ``" "`` on PR #175 Sentinel — which carries no information
       and must trigger failover.

    Buffering the full response loses streaming-as-tokens-arrive on
    successful first attempts, but the wa_chat / agent traffic that
    motivated this dispatcher does not display tokens incrementally,
    and correctness on the failover path matters more than that
    perceived latency.

    Args:
        stream: Async iterator yielding raw SSE chunks from the
            current chain candidate's ``stream_response`` call.  The
            iterator must terminate (either via ``message_stop`` or
            natural exhaustion) ; long-running streams without a
            terminator are not supported by this peek window.
        first_byte_deadline_s: Bounds the wait for the stream's FIRST
            chunk, distinct from the transport-level
            ``http_read_timeout`` that bounds gaps between reads once
            streaming has started. ``None`` or any value ``<= 0``
            disables enforcement (byte-for-byte identical to the
            behavior before this parameter existed). SP-PROXY-FIRST-BYTE-DEADLINE.

    Returns:
        A :class:`PeekResult` carrying the buffered events (so the
        caller can replay them on success), a ``got_content``
        boolean computed per the decision rule above, and
        ``stream_done`` reflecting whether ``message_stop`` was
        reached (``False`` on an early terminal-error abort — see
        :attr:`PeekResult.stream_done`).

    Raises:
        FirstByteTimeoutError: ``first_byte_deadline_s`` elapsed before
            the stream yielded a single chunk. An immediately-exhausted
            stream (``StopAsyncIteration`` on the very first
            ``__anext__()``, itself within the deadline) is NOT this
            error — it falls through to the ordinary empty-completion
            decision rules below.
    """
    buffered: list[str] = []
    saw_tool_use = False
    final_output_tokens: int | None = None
    saw_error_stop_reason = False
    saw_disguised_error_text = False
    exited_on_terminal_error = False
    accumulated_text: list[str] = []
    stream_done = False
    upstream_status_code: int | None = None
    upstream_error_type: str | None = None
    saw_error_event = False

    def _absorb(chunk: str) -> bool:
        nonlocal saw_tool_use, final_output_tokens, saw_error_stop_reason
        nonlocal saw_disguised_error_text, exited_on_terminal_error, upstream_status_code
        nonlocal upstream_error_type, saw_error_event
        buffered.append(chunk)
        event_type, data = _parse_event(chunk)
        error_payload = _error_event_payload(event_type, data)
        if error_payload is not None:
            status = error_payload.get("status_code")
            if isinstance(status, int):
                upstream_status_code = status
            error_type = error_payload.get("type")
            if isinstance(error_type, str):
                upstream_error_type = error_type
            saw_error_event = True
            exited_on_terminal_error = True
            return False
        if _is_tool_use_start(event_type, data):
            saw_tool_use = True
        usage = _message_delta_usage(event_type, data)
        if usage is not None:
            tokens = usage.get("output_tokens")
            if isinstance(tokens, int):
                final_output_tokens = tokens
        error_status = _message_delta_error_status(event_type, data)
        if error_status is not None:
            upstream_status_code = error_status
        delta_error_type = _message_delta_error_type(event_type, data)
        if delta_error_type is not None:
            upstream_error_type = delta_error_type
        stop_reason = _message_delta_stop_reason(event_type, data)
        if stop_reason == "error":
            saw_error_stop_reason = True
            exited_on_terminal_error = True
            return False
        text = _text_delta(event_type, data)
        if text is not None:
            accumulated_text.append(text)
            if text_is_disguised_error("".join(accumulated_text)):
                saw_disguised_error_text = True
                exited_on_terminal_error = True
                return False
        return _marks_stream_end(event_type)

    stream_iter = stream.__aiter__()
    if first_byte_deadline_s is not None and first_byte_deadline_s > 0:
        try:
            first_chunk = await asyncio.wait_for(
                stream_iter.__anext__(), timeout=first_byte_deadline_s
            )
        except StopAsyncIteration:
            stream_done = True
        except TimeoutError as exc:
            raise FirstByteTimeoutError(
                f"no SSE chunk within first_byte_deadline_s={first_byte_deadline_s}"
            ) from exc
        else:
            if _absorb(first_chunk):
                stream_done = True

    if not stream_done and not exited_on_terminal_error:
        async for chunk in stream_iter:
            if _absorb(chunk):
                stream_done = True
                break
            if exited_on_terminal_error:
                break

    if exited_on_terminal_error:
        aclose = getattr(stream, "aclose", None)
        if aclose is not None:
            await aclose()

    text_buffer = "".join(accumulated_text)
    text_chars = len(text_buffer)
    text_strip_chars = len(text_buffer.strip())

    if saw_error_stop_reason:
        got_content = False
        decision_reason = "stop_reason_error"
    elif saw_error_event:
        got_content = False
        decision_reason = "upstream_error"
    elif saw_disguised_error_text:
        got_content = False
        decision_reason = "disguised_error_text"
    elif saw_tool_use:
        got_content = True
        decision_reason = "tool_use"
    elif final_output_tokens is None or final_output_tokens == 0:
        got_content = False
        decision_reason = "output_tokens_zero"
    elif text_strip_chars == 0:
        got_content = False
        decision_reason = "whitespace_only"
    else:
        got_content = True
        decision_reason = "real_text"

    looks_budget_starved = (
        not got_content
        and stream_done
        and decision_reason in ("output_tokens_zero", "whitespace_only")
    )

    logger.info(
        "PEEK_DECISION: got_content={} reason={} upstream_status={} upstream_error_type={} "
        "budget_starved={} output_tokens={} text_chars={} text_strip_chars={} text_preview={!r}",
        got_content,
        decision_reason,
        upstream_status_code,
        upstream_error_type,
        looks_budget_starved,
        final_output_tokens,
        text_chars,
        text_strip_chars,
        text_buffer[:80],
    )
    return PeekResult(
        buffered=buffered,
        got_content=got_content,
        stream_done=stream_done,
        looks_budget_starved=looks_budget_starved,
        final_output_tokens=final_output_tokens,
        upstream_status_code=upstream_status_code,
        upstream_error_type=upstream_error_type,
    )


_SSE_LINE_ENDING = re.compile(r"\r\n|\r|\n")
"""One SSE line terminator: CRLF, LF, or CR — the only line breaks the SSE spec defines."""

_RESERVED_EVENT_SEPARATOR = re.compile(r"(?>(?:\r\n|\r|\n)){2,}")
"""An SSE event separator: a blank line, i.e. two or more consecutive line terminators
(any mix of CRLF, LF, CR). The atomic group keeps a CRLF a single terminator, so one
``\\r\\n`` is never misread as two."""

_SEPARATOR_LOOKBACK_CHARS = 3
"""How far before the old end of the buffer the separator scan resumes.

A buffer left after a scan either holds no separator, and then ends with at
most one line terminator (two characters for a CRLF), or ends with a separator
held back by :func:`_separator_may_continue`. Three characters before the old
end therefore still holds two terminators of any separator the next chunk
completes, and the match end, which is all the cut uses, is the same.
Resuming there, not at index 0, keeps the scan linear in the stream length
when an upstream sends tiny chunks.
"""


def _separator_may_continue(buffer: str, end: int) -> bool:
    """Say whether a separator match must wait for the next chunk.

    A match that ends the buffer on a CR may be the first half of a CRLF the
    next chunk completes. Cutting there would leave that LF at the head of
    the next event, so the cut waits for more bytes, or for stream end.

    Args:
        buffer: The reassembly buffer.
        end: End offset of the separator match.

    Returns:
        True when the match ends the buffer with a CR.
    """
    return end == len(buffer) and buffer.endswith("\r")


_MAX_REASSEMBLY_BUFFER_CHARS = 1_048_576
"""Cap on the unterminated reassembly buffer (1 MiB).

A stream that never emits a separator would otherwise grow the reassembly buffer
without bound. When the cap is reached the candidate is failed instead of
buffered further.
"""


class SseReassemblyOverflowError(Exception):
    """Raised when an upstream stream sends no SSE event separator within the
    reassembly cap.

    A stream that never emits a blank line would otherwise grow the reassembly
    buffer without bound. The walk treats this raise like any other upstream failure and moves on to the
    next chain candidate.
    """


_RESERVED_MARKERS: tuple[str, ...] = (METERING_EVENT, *sorted(GATEWAY_ERROR_TYPES))
"""Reserved type names, metering first; a block that cannot be decoded and
contains one of them is reserved under the first one it contains."""


@dataclass(frozen=True)
class _DecodedData:
    """Outcome of decoding one SSE ``data`` payload.

    Attributes:
        payload: The decoded JSON object, or None when the text is not one.
        error: Why the text is not a JSON object, or None when it is.
    """

    payload: dict | None
    error: str | None


@dataclass(frozen=True)
class _BlockVerdict:
    """Classification of one SSE block.

    Attributes:
        reason: The reserved type the block carries, or None to relay it.
        malformed: Why the block's joined ``data`` payload is not a JSON
            object, or None when it is one (or the block has no data).
    """

    reason: str | None
    malformed: str | None


def _decode_data(text: str) -> _DecodedData:
    """Decode one SSE ``data`` payload into a JSON object.

    Args:
        text: The payload, ``data:`` prefixes removed.

    Returns:
        The object, or the reason the text is not one. The decode error is
        returned, not swallowed: :func:`strip_reserved_events` logs it.
    """
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        return _DecodedData(payload=None, error=f"JSONDecodeError: {exc}")
    if not isinstance(parsed, dict):
        return _DecodedData(payload=None, error=f"not a JSON object: {type(parsed).__name__}")
    return _DecodedData(payload=parsed, error=None)


def _payload_reason(event_name: str | None, payload: dict) -> str | None:
    """Return the reserved type a decoded payload carries, else None.

    Args:
        event_name: The block's ``event:`` field, or None.
        payload: One decoded ``data`` object.

    Returns:
        ``repoach_metering`` or the reserved ``error.type``, else None.
    """
    data_type = payload.get("type")
    if data_type == METERING_EVENT:
        return METERING_EVENT
    if event_name == "error" or data_type == "error":
        error_payload = payload.get("error")
        if isinstance(error_payload, dict):
            error_type = error_payload.get("type")
            if isinstance(error_type, str) and error_type in GATEWAY_ERROR_TYPES:
                return error_type
    return None


def _classify_block(block: str) -> _BlockVerdict:
    """Classify one SSE block, failing closed on what cannot be decoded.

    The block is reserved when its ``event:`` field is ``repoach_metering``,
    when its joined ``data`` payload or any single ``data:`` line decodes to
    a reserved event, or when the joined payload is not a JSON object and the
    block text contains a reserved marker (SP-STRIP-RESERVED-EVENTS v0.2).

    Args:
        block: One complete SSE event, separator included.

    Returns:
        The reserved type (or None) and why the joined payload is malformed.
    """
    event_name: str | None = None
    data_lines: list[str] = []
    for line in _SSE_LINE_ENDING.split(block):
        if line.startswith("event:"):
            event_name = line[len("event:") :].strip()
        elif line.startswith("data:"):
            data_lines.append(line[len("data:") :].strip())
    raw_data = "\n".join(data_lines)
    malformed: str | None = None
    if raw_data and raw_data != "[DONE]":
        joined = _decode_data(raw_data)
        malformed = joined.error
        if joined.payload is not None:
            reason = _payload_reason(event_name, joined.payload)
            if reason is not None:
                return _BlockVerdict(reason=reason, malformed=None)
    if event_name == METERING_EVENT:
        return _BlockVerdict(reason=METERING_EVENT, malformed=malformed)
    if len(data_lines) > 1:
        for line_data in data_lines:
            decoded = _decode_data(line_data)
            if decoded.payload is not None:
                reason = _payload_reason(event_name, decoded.payload)
                if reason is not None:
                    return _BlockVerdict(reason=reason, malformed=malformed)
    if malformed is not None:
        for marker in _RESERVED_MARKERS:
            if marker in block:
                return _BlockVerdict(reason=marker, malformed=malformed)
    return _BlockVerdict(reason=None, malformed=malformed)


def reserved_event_reason(block: str) -> str | None:
    """Classify one complete SSE block against the reserved gateway event types.

    Fails closed: a block whose ``data`` cannot be decoded into one JSON
    object is reserved when one of its ``data:`` lines, decoded on its own,
    is a reserved event, or when it contains a reserved marker.

    Args:
        block: One complete SSE event including its trailing blank-line separator.

    Returns:
        "repoach_metering", "budget_exhausted", "unpriced_model" or
        "budget_ledger_unwritable" when the block is reserved, else None.
    """
    return _classify_block(block).reason


def _keep_block(block: str, *, dispatch_id: str, candidate: str) -> bool:
    """Classify one SSE block, log what the filter saw, and say whether to relay it.

    Args:
        block: One SSE event, separator included when the stream sent one.
        dispatch_id: Dispatch identifier recorded on the log lines.
        candidate: Provider model ref of the filtered hop.

    Returns:
        True to relay the block, False when it is reserved and dropped.
    """
    verdict = _classify_block(block)
    if verdict.malformed is not None:
        logger.debug(
            "UPSTREAM_SSE_MALFORMED_DATA dispatch_id={} candidate={} reserved={} error={}",
            dispatch_id,
            candidate,
            verdict.reason,
            verdict.malformed,
        )
    if verdict.reason is None:
        return True
    logger.warning(
        "UPSTREAM_RESERVED_EVENT_DROPPED dispatch_id={} candidate={} dropped={} bytes={}",
        dispatch_id,
        candidate,
        verdict.reason,
        len(block.encode()),
    )
    return False


async def strip_reserved_events(
    stream: AsyncIterator[str],
    *,
    dispatch_id: str,
    candidate: str,
) -> AsyncIterator[str]:
    """Reassemble SSE events from ``stream``, drop reserved ones, log each drop.

    Args:
        stream: Raw upstream chunks; a chunk boundary may fall anywhere,
            including inside an event or its blank-line separator.
        dispatch_id: Dispatch identifier recorded on every drop log line.
        candidate: Provider model ref of the filtered hop, recorded on
            every drop log line.

    Yields:
        The non-reserved events, byte-for-byte identical to the upstream
        bytes, separator included. A trailing block left when the stream
        ends without a separator is classified too and flushed (or
        dropped) at stream end.

    Raises:
        SseReassemblyOverflowError: The stream sent no event separator
            within :data:`_MAX_REASSEMBLY_BUFFER_CHARS`; the candidate is
            failed instead of buffered without bound.

    Closing this generator, its overflow raise, or a cancel awaits
    ``stream.aclose()`` when the upstream has one, so the provider
    generator is released at once rather than at garbage collection.

    First-byte deadline contract: the walk wraps the upstream before
    :func:`peek_for_content`, so ``first_byte_deadline_s`` measures the
    arrival of the first complete, kept event, not of the first raw
    chunk. An upstream that trickles bytes without completing an event,
    or leads with a reserved event, gets no usable output to the client
    and is failed by the deadline (SP-STRIP-RESERVED-EVENTS v0.2).
    """
    buffer = ""
    try:
        async for chunk in stream:
            scan_from = max(0, len(buffer) - _SEPARATOR_LOOKBACK_CHARS)
            buffer += chunk
            while True:
                match = _RESERVED_EVENT_SEPARATOR.search(buffer, scan_from)
                if match is None or _separator_may_continue(buffer, match.end()):
                    break
                evt = buffer[: match.end()]
                buffer = buffer[match.end() :]
                scan_from = 0
                if _keep_block(evt, dispatch_id=dispatch_id, candidate=candidate):
                    yield evt
            if len(buffer) > _MAX_REASSEMBLY_BUFFER_CHARS:
                logger.warning(
                    "UPSTREAM_SSE_BUFFER_OVERFLOW dispatch_id={} candidate={} buffered_chars={}",
                    dispatch_id,
                    candidate,
                    len(buffer),
                )
                raise SseReassemblyOverflowError(
                    f"no SSE event separator within {_MAX_REASSEMBLY_BUFFER_CHARS} chars "
                    f"(dispatch_id={dispatch_id} candidate={candidate})"
                )
        if buffer and _keep_block(buffer, dispatch_id=dispatch_id, candidate=candidate):
            yield buffer
    finally:
        aclose = getattr(stream, "aclose", None)
        if aclose is not None:
            await aclose()
