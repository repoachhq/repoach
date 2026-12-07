"""The one SSE field parser the gateway reads upstream events with.

The reserved-event filter (``api/reserved_filter.py``) and the agent dispatcher's
aggregator (``api/agent_dispatcher.py``) both read SSE blocks through
:func:`parse_sse_fields` and :func:`decode_sse_data`, so the filter
classifies exactly the fields and payload the dispatcher interprets
(SP-STRIP-RESERVED-EVENTS v0.3). Before, the dispatcher stripped each block
and split lines with ``str.splitlines``, so a forged `` data: {...}`` line
(leading space, tab, form feed, U+2028 ...) that the filter did not read as
``data`` was read as metering downstream.

Parsing follows the SSE specification (WHATWG HTML, "Interpreting an event
stream"): lines end only at CRLF, LF or CR; an empty line ends an event; a
line starting with ``:`` is a comment; the field name is everything before
the first ``:``, and one leading space is removed from the value. A line
whose field name is not exactly ``event`` or ``data`` carries no event
field: a leading space before ``data:`` makes the field name `` data``.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

SSE_LINE_ENDING = re.compile(r"\r\n|\r|\n")
"""One SSE line terminator: CRLF, LF, or CR, the only line breaks the SSE spec defines."""

SSE_EVENT_SEPARATOR = re.compile(r"(?>(?:\r\n|\r|\n)){2,}")
"""An SSE event separator: a blank line, i.e. two or more consecutive line terminators
(any mix of CRLF, LF, CR). The atomic group keeps a CRLF a single terminator, so one
``\\r\\n`` is never misread as two."""


@dataclass(frozen=True)
class SseFields:
    """The fields of one SSE block, as an SSE-conformant client reads them.

    Attributes:
        event: The last ``event`` field value, or None when the block has none.
        data_lines: Each ``data`` field value, in order.
        non_data_lines: Every other non-empty line, whole: comments,
            ``event``, ``id`` and ``retry`` fields, and lines whose field
            name the SSE spec does not define (a conformant client ignores
            those, a lenient one may not).
    """

    event: str | None
    data_lines: tuple[str, ...]
    non_data_lines: tuple[str, ...]

    @property
    def data(self) -> str | None:
        """The event data: the ``data`` values joined by LF, None when there are none."""
        if not self.data_lines:
            return None
        return "\n".join(self.data_lines)


@dataclass(frozen=True)
class SseData:
    """Outcome of decoding an SSE data payload as one JSON object.

    Attributes:
        payload: The decoded object, or None when there is none.
        error: Why the data is not a JSON object, or None when it is one
            or when the block carries no payload (no data, empty, ``[DONE]``).
    """

    payload: dict | None
    error: str | None


def parse_sse_fields(block: str) -> SseFields:
    """Read the fields of one SSE block the way the SSE spec defines.

    Args:
        block: One SSE event, with or without its trailing blank line.

    Returns:
        The block's ``event`` value, ``data`` values and other lines.
    """
    event: str | None = None
    data_lines: list[str] = []
    non_data_lines: list[str] = []
    for line in SSE_LINE_ENDING.split(block):
        if not line:
            continue
        name, colon, value = line.partition(":")
        if colon and value.startswith(" "):
            value = value[1:]
        if name == "data":
            data_lines.append(value)
            continue
        if name == "event":
            event = value
        non_data_lines.append(line)
    return SseFields(
        event=event, data_lines=tuple(data_lines), non_data_lines=tuple(non_data_lines)
    )


def decode_json_object(text: str) -> SseData:
    """Decode one text as a JSON object.

    Args:
        text: A data payload, or a single ``data`` value.

    Returns:
        The object, or the reason the text is not one. The decode error is
        returned, not swallowed: callers log it.

    Besides :class:`json.JSONDecodeError`, :func:`json.loads` refuses
    hostile text with a plain :class:`ValueError` (an integer over the
    interpreter's digit limit) or a :class:`RecursionError` (deep nesting).
    Both are returned as the decode error too, so an upstream payload can
    never raise past the reserved-event filter or the dispatcher; the
    filter then fails closed on it (SP-STRIP-RESERVED-EVENTS v0.5).
    """
    try:
        parsed = json.loads(text)
    except (ValueError, RecursionError) as exc:
        return SseData(payload=None, error=f"{type(exc).__name__}: {exc}")
    if not isinstance(parsed, dict):
        return SseData(payload=None, error=f"not a JSON object: {type(parsed).__name__}")
    return SseData(payload=parsed, error=None)


def decode_sse_data(fields: SseFields) -> SseData:
    """Decode a block's data payload as one JSON object.

    Args:
        fields: The block's parsed fields.

    Returns:
        No payload and no error when the block has no data, empty data or
        ``[DONE]``; else the decoded object or why it is not one.
    """
    data = fields.data
    if not data or data == "[DONE]":
        return SseData(payload=None, error=None)
    return decode_json_object(data)


def split_sse_events(text: str) -> list[str]:
    """Split SSE text into its non-empty blocks at blank lines.

    Args:
        text: SSE text holding whole events.

    Returns:
        The blocks, separators removed, in order.
    """
    return [block for block in SSE_EVENT_SEPARATOR.split(text) if block]


__all__ = [
    "SSE_EVENT_SEPARATOR",
    "SSE_LINE_ENDING",
    "SseData",
    "SseFields",
    "decode_json_object",
    "decode_sse_data",
    "parse_sse_fields",
    "split_sse_events",
]
