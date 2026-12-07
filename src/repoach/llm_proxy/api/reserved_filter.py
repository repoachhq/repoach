"""Reserved gateway events are dropped from upstream streams (SP-STRIP-RESERVED-EVENTS).

The trust-boundary filter the chain walk wraps every upstream
``stream_response`` in, before :func:`~repoach.llm_proxy.api._failover.peek_for_content`
reads it. It reassembles complete SSE events across arbitrary chunk
boundaries, classifies each block with the one SSE parser the agent
dispatcher reads blocks with (:mod:`repoach.llm_proxy.sse`), drops the event
types only the gateway itself may emit (the ``repoach_metering`` event and the
budget refusal ``error`` types), logs the drops (one line each for the
first five of a stream, then one summary line), and caps the unterminated
reassembly buffer.

It lives apart from the peek policy in ``_failover.py`` so the failover
rules and the forgery rules change independently (SP-STRIP-RESERVED-EVENTS
v0.4).
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from dataclasses import dataclass

from loguru import logger

from ..metering import METERING_EVENT
from ..sse import SSE_EVENT_SEPARATOR, decode_json_object, decode_sse_data, parse_sse_fields
from .models.reserved import GATEWAY_ERROR_TYPES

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

The cap bounds the remainder left once a chunk's complete events are cut, so
a complete event of any size passes. It is checked once per chunk, right
after that chunk's scan: the scan walks the chunk with an offset and the
remainder is kept with one slice, so a chunk costs time linear in its length
plus the remainder, however many events it packs (SP-STRIP-RESERVED-EVENTS
v0.4).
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
class _BlockVerdict:
    """Classification of one SSE block.

    Attributes:
        reason: The reserved type the block carries, or None to relay it.
        malformed: Why the block's joined ``data`` payload is not a JSON
            object, or None when it is one (or the block has no data).
    """

    reason: str | None
    malformed: str | None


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

    The block is read with :func:`~repoach.llm_proxy.sse.parse_sse_fields`
    and :func:`~repoach.llm_proxy.sse.decode_sse_data`, the parser the agent
    dispatcher reads it with, so the payload classified here is the one the
    dispatcher interprets (SP-STRIP-RESERVED-EVENTS v0.3). The block is
    reserved when its ``event`` field is ``repoach_metering``, when its data
    payload or any single ``data`` value decodes to a reserved event, when
    the payload is not a JSON object and the block text contains a reserved
    marker (v0.2), or when a line that is not a ``data`` field contains one
    (v0.3): an ``event`` value, or a line a conformant client ignores but a
    lenient one may read as data, such as `` data:`` after a leading space,
    tab or form feed, or ``data:`` after a U+2028 inside an ``event`` line.
    Both marker checks also match a JSON-escaped marker such as
    ``repoach\\u005fmetering`` (v0.4). A legitimate upstream carries text
    only in ``data`` values.

    Args:
        block: One complete SSE event, separator included.

    Returns:
        The reserved type (or None) and why the joined payload is malformed.
    """
    fields = parse_sse_fields(block)
    event_name = fields.event.strip() if fields.event is not None else None
    joined = decode_sse_data(fields)
    malformed = joined.error
    if joined.payload is not None:
        reason = _payload_reason(event_name, joined.payload)
        if reason is not None:
            return _BlockVerdict(reason=reason, malformed=None)
    if event_name == METERING_EVENT:
        return _BlockVerdict(reason=METERING_EVENT, malformed=malformed)
    if len(fields.data_lines) > 1:
        for value in fields.data_lines:
            decoded = decode_json_object(value)
            if decoded.payload is not None:
                reason = _payload_reason(event_name, decoded.payload)
                if reason is not None:
                    return _BlockVerdict(reason=reason, malformed=malformed)
    if malformed is not None:
        marker = _first_reserved_marker(block)
        if marker is not None:
            return _BlockVerdict(reason=marker, malformed=malformed)
    for line in fields.non_data_lines:
        marker = _first_reserved_marker(line)
        if marker is not None:
            return _BlockVerdict(reason=marker, malformed=malformed)
    return _BlockVerdict(reason=None, malformed=malformed)


_JSON_ESCAPE = re.compile(r"\\(?:u([0-9a-fA-F]{4})|(.))", re.DOTALL)
"""One JSON string escape: ``\\uXXXX`` or a backslash before one character."""

_JSON_SHORT_ESCAPES: dict[str, str] = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
"""The one-character JSON escapes that do not stand for the character itself."""


def _resolve_json_escapes(text: str) -> str:
    """Resolve the JSON string escapes in ``text``, left to right.

    A JSON decoder reads ``repoach\\u005fmetering`` as ``repoach_metering``;
    the classifier must see the name the same way. Escapes are resolved with
    a regex, not :func:`json.loads`, so a value that is not valid JSON is
    resolved too and nothing can raise.

    Args:
        text: A block or one of its lines.

    Returns:
        ``text`` with every escape replaced by the character it stands for.
    """

    def resolve(match: re.Match[str]) -> str:
        code, char = match.groups()
        if code is not None:
            return chr(int(code, 16))
        return _JSON_SHORT_ESCAPES.get(char, char)

    return _JSON_ESCAPE.sub(resolve, text)


def _first_reserved_marker(text: str) -> str | None:
    """Return the first reserved marker ``text`` contains, metering first.

    ``text`` is searched raw and, when it holds a backslash, with its JSON
    escapes resolved, so ``repoach\\u005fmetering`` is found
    (SP-STRIP-RESERVED-EVENTS v0.4).

    Args:
        text: A block or one of its lines.

    Returns:
        The marker, or None when ``text`` contains none.
    """
    candidates = (text, _resolve_json_escapes(text)) if "\\" in text else (text,)
    for marker in _RESERVED_MARKERS:
        if any(marker in candidate for candidate in candidates):
            return marker
    return None


def reserved_event_reason(block: str) -> str | None:
    """Classify one complete SSE block against the reserved gateway event types.

    The block is reserved, and dropped by the filter, when any of these holds:

    - its ``event`` field is ``repoach_metering``, whatever its data says;
    - its data payload decodes to a metering event, or to an ``error``
      event whose ``error.type`` is a gateway refusal type;
    - it carries several ``data`` lines and one of them, decoded on its
      own, is such an event;
    - its data payload is not a JSON object and the block text contains a
      reserved marker (fail closed on what cannot be decoded);
    - a line that is not a ``data`` field (a comment, an ``event``, ``id``
      or ``retry`` field, or an unknown field such as `` data`` after a
      leading space) contains a reserved marker, even when the data
      payload is a valid, non-reserved object.

    Marker matches also see JSON-escaped markers. A marker inside a
    ``data`` value that decodes to a non-reserved object is model text
    and does not make the block reserved.

    Args:
        block: One complete SSE event including its trailing blank-line separator.

    Returns:
        "repoach_metering", "budget_exhausted", "unpriced_model" or
        "budget_ledger_unwritable" when the block is reserved, else None.
    """
    return _classify_block(block).reason


_LOGGED_DROPS_PER_STREAM = 5
"""How many drops of one stream are logged one WARNING line each.

An upstream decides how many reserved blocks it sends, so one line per drop
would let it set the volume of WARNING logs. Past this many, drops are
counted and :meth:`_DropLog.summarize` records them in one line when the
stream ends (SP-STRIP-RESERVED-EVENTS v0.5). Five keeps a whole forged
sequence (metering plus a refusal, a few events) logged line by line.
"""


class _DropLog:
    """Per-stream record of dropped blocks, with WARNING lines capped.

    Args:
        dispatch_id: Dispatch identifier recorded on the log lines.
        candidate: Provider model ref of the filtered hop.
    """

    def __init__(self, *, dispatch_id: str, candidate: str) -> None:
        self._dispatch_id = dispatch_id
        self._candidate = candidate
        self._by_type: dict[str, int] = {}
        self._dropped = 0
        self._suppressed_bytes = 0

    def record(self, reason: str, size: int) -> None:
        """Count one dropped block; log it while under the per-stream cap.

        Args:
            reason: The reserved type the block was dropped under.
            size: The block's size in UTF-8 bytes.
        """
        self._dropped += 1
        self._by_type[reason] = self._by_type.get(reason, 0) + 1
        if self._dropped > _LOGGED_DROPS_PER_STREAM:
            self._suppressed_bytes += size
            return
        logger.warning(
            "UPSTREAM_RESERVED_EVENT_DROPPED dispatch_id={} candidate={} dropped={} bytes={}",
            self._dispatch_id,
            self._candidate,
            reason,
            size,
        )

    def summarize(self) -> None:
        """Log one summary line when drops went unlogged, else nothing."""
        suppressed = self._dropped - _LOGGED_DROPS_PER_STREAM
        if suppressed <= 0:
            return
        logger.warning(
            "UPSTREAM_RESERVED_EVENT_DROP_SUMMARY dispatch_id={} candidate={} dropped={} "
            "logged={} suppressed={} suppressed_bytes={} by_type={}",
            self._dispatch_id,
            self._candidate,
            self._dropped,
            _LOGGED_DROPS_PER_STREAM,
            suppressed,
            self._suppressed_bytes,
            ",".join(f"{name}:{count}" for name, count in sorted(self._by_type.items())),
        )


def _keep_block(block: str, *, dispatch_id: str, candidate: str, drops: _DropLog) -> bool:
    """Classify one SSE block, log what the filter saw, and say whether to relay it.

    Args:
        block: One SSE event, separator included when the stream sent one.
        dispatch_id: Dispatch identifier recorded on the log lines.
        candidate: Provider model ref of the filtered hop.
        drops: The stream's drop record, which logs or counts a drop.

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
    drops.record(verdict.reason, len(block.encode()))
    return False


async def strip_reserved_events(
    stream: AsyncIterator[str],
    *,
    dispatch_id: str,
    candidate: str,
) -> AsyncIterator[str]:
    """Reassemble SSE events from ``stream``, drop reserved ones, log the drops.

    The first :data:`_LOGGED_DROPS_PER_STREAM` drops are logged one
    ``UPSTREAM_RESERVED_EVENT_DROPPED`` line each; when there were more, one
    ``UPSTREAM_RESERVED_EVENT_DROP_SUMMARY`` line counts them all when the
    stream ends, however it ends (stream end, close, cancel, overflow or
    upstream error).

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
    :func:`~repoach.llm_proxy.api._failover.peek_for_content`, so
    ``first_byte_deadline_s`` measures the arrival of the first complete,
    kept event, not of the first raw chunk. An upstream that trickles bytes without completing an event,
    or leads with a reserved event, gets no usable output to the client
    and is failed by the deadline (SP-STRIP-RESERVED-EVENTS v0.2).
    """
    buffer = ""
    drops = _DropLog(dispatch_id=dispatch_id, candidate=candidate)
    try:
        async for chunk in stream:
            scan_from = max(0, len(buffer) - _SEPARATOR_LOOKBACK_CHARS)
            buffer += chunk
            event_start = 0
            while True:
                match = SSE_EVENT_SEPARATOR.search(buffer, scan_from)
                if match is None or _separator_may_continue(buffer, match.end()):
                    break
                evt = buffer[event_start : match.end()]
                event_start = scan_from = match.end()
                if _keep_block(evt, dispatch_id=dispatch_id, candidate=candidate, drops=drops):
                    yield evt
            if event_start:
                buffer = buffer[event_start:]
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
        if buffer and _keep_block(
            buffer, dispatch_id=dispatch_id, candidate=candidate, drops=drops
        ):
            yield buffer
    finally:
        drops.summarize()
        aclose = getattr(stream, "aclose", None)
        if aclose is not None:
            await aclose()
