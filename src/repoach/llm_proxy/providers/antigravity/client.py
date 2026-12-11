"""Antigravity CLI (``agy``) subprocess provider (SP-PROVIDER-ANTIGRAVITY-CLI).

Routes Anthropic ``Messages`` requests through the local ``agy`` CLI in
headless ``stream-json`` mode. ``agy`` authenticates with its own login,
Application Default Credentials or a Gemini API key.

The prompt carries untrusted pull-request text, so a turn must not run a
tool, read or write a file, open a URL or search the web, whatever the
user's own ``agy`` settings, agents or hooks allow:

* the model gets a text-only agent whose only tool is ``finish`` (G6, the
  one preventive layer);
* ``--settings`` denies every permission action ``agy`` documents (G5);
* each turn runs in a fresh workdir inside a private 0700 directory of
  the current user that no repository or ``.agents`` tree encloses,
  re-checked just before the spawn (G9);
* the child environment is the repo's single secret scrubber plus a
  three-name keep-list, with self-update disabled (G10);
* each message of the flattened prompt sits between delimiter lines that
  carry a nonce drawn per turn, so message text cannot forge a role
  header (G12);
* every argv value taken from the request or the settings (the model
  slug, the executable path) must match a strict allow pattern before
  anything is spawned, so none can pass for a flag (G14);
* an ``agy`` older than :data:`AGY_MIN_VERSION` is refused (G8);
* a tool step on stdout discards the turn and kills the child's process
  group (G7, detective: it cannot undo a tool that already started).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import shutil
import uuid
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from loguru import logger

from repoach.llm_proxy.cli.process_registry import register_pid, unregister_pid
from repoach.llm_proxy.core.anthropic import (
    HeuristicToolParser,
    SSEBuilder,
    append_request_id,
)
from repoach.llm_proxy.providers.antigravity.framing import (
    AGY_MESSAGE_CLOSE,
    AGY_MESSAGE_NONCE_BYTES,
    AGY_MESSAGE_OPEN,
    build_full_prompt,
    render_tools_appendix,
)
from repoach.llm_proxy.providers.antigravity.measure import (
    AGY_MEASURE_STATUS_MAX_CHARS,
    AgyFailureMeasurement,
    clip_agy_text,
    measure_agy_failure,
    non_event_text,
)
from repoach.llm_proxy.providers.antigravity.probe import (
    AGY_MIN_VERSION,
    AGY_VERSION_PROBE_TIMEOUT_S,
    AgyVersionError,
    agy_version_problem,
    parse_agy_version,
)
from repoach.llm_proxy.providers.antigravity.workdir import (
    AGY_TEXT_ONLY_AGENT,
    check_turn_workdir,
    make_turn_workdir,
    remove_workdir,
)
from repoach.llm_proxy.providers.base import BaseProvider, ProviderConfig
from repoach.llm_proxy.providers.cli_common import (
    CLI_ERROR_TEXT_MAX_CHARS,
    CLI_OUTPUT_CAP_ERROR,
    kill_subprocess_on_exit,
    resolve_output_tokens,
)
from repoach.llm_proxy.providers.defaults import AGY_DEFAULT_MODEL
from repoach.llm_proxy.providers.exceptions import (
    AuthenticationError,
    InvalidRequestError,
    OutputCapExceededError,
    ProviderError,
)
from repoach.llm_proxy.providers.rate_limit import GlobalRateLimiter

AGY_LOG_PREFIX = "ANTIGRAVITY"
"""Prefix of every log tag this provider emits, the child teardown tags included."""

# AGY_MIN_VERSION is imported from .probe
# AGY_VERSION_PROBE_TIMEOUT_S is imported from .probe
AGY_TIER_MODELS: dict[str, str] = {
    "opus": "gemini-4-argon-high",
    "sonnet": "gemini-4-argon-medium",
    "haiku": AGY_DEFAULT_MODEL,
}
"""``agy`` model slugs for the three capability tier aliases (G2)."""

# AGY_MESSAGE_NONCE_BYTES is imported from .framing
# AGY_MESSAGE_OPEN is imported from .framing
# AGY_MESSAGE_CLOSE is imported from .framing
AGY_DENIED_TOOLS: tuple[str, ...] = (
    "command(*)",
    "read_file(*)",
    "write_file(*)",
    "mcp(*)",
    "read_url(*)",
    "execute_url(*)",
    "download_url(*)",
    "unsandboxed(*)",
)
"""Every permission action ``agy`` documents, all denied on every spawn (G5, F4).

The eight actions are those of https://antigravity.google/docs/permissions/;
the first six were also measured on ``agy`` 1.5.10.
"""

AGY_SESSION_SETTINGS: str = json.dumps(
    {
        "allowNonWorkspaceAccess": False,
        "permissions": {"allow": [], "deny": list(AGY_DENIED_TOOLS)},
    },
    separators=(",", ":"),
)
"""The ``--settings`` object each ``agy`` child runs under (session only, never saved)."""

AGY_KEPT_ENV: frozenset[str] = frozenset(
    {"GEMINI_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS", "AGY_ADC_AUTH"}
)
"""Credentials ``agy`` needs to authenticate, copied back after the scrub (G10, A1)."""

AGY_DROPPED_HANDLES: frozenset[str] = frozenset({"SSH_AGENT_PID", "GPG_AGENT_INFO", "KRB5CCNAME"})
"""Agent and ticket handles the secret markers do not catch, dropped as well (G10)."""

AGY_FORCED_ENV: Mapping[str, str] = {"AGY_CLI_DISABLE_AUTO_UPDATE": "true"}
"""Variables set on every ``agy`` child, overriding the parent's value (G10, A4).

``AGY_CLI_DISABLE_AUTO_UPDATE=true`` stops ``agy`` from updating itself
during the version probe or a turn
(https://antigravity.google/docs/cli/troubleshooting/).
"""

AGY_STDOUT_LINE_LIMIT = 64 * 1024 * 1024
"""Longest single NDJSON line read from ``agy`` (the ``result`` line holds the whole reply)."""

AGY_MODEL_SLUG_PATTERN = r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}"
"""The only shape a ``--model`` value may take (G14): no leading dash, no whitespace."""

AGY_CLI_PATH_PATTERN = r"[^\x00-\x1f\x7f-][^\x00-\x1f\x7f]{0,4095}"
"""The only shape the ``agy`` executable path may take (G14).

No leading dash and no control character; spaces are allowed because
``argv[0]`` is never parsed as an option. Kept as a plain
string: the module's only compiled pattern is the version regex (AC11).
"""

_VERSION_RE = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")

_AGY_SHORT_TEXT_MAX_CHARS = 200
"""Cap of the ``agy`` text quoted by the no-result, tool-step and version errors."""


# AgyVersionError is imported from .probe


class AgyToolUseError(ProviderError):
    """A tool step other than ``finish`` appeared on the ``agy`` stdout stream."""


class AgyOutputLineError(ProviderError):
    """One ``agy`` stdout line outgrew :data:`AGY_STDOUT_LINE_LIMIT`."""


def scrub_antigravity_env() -> dict[str, str]:
    """Return the environment an ``agy`` child (turn or version probe) runs with.

    It is :func:`repoach.review.secret_env.scrubbed_env` plus three things:
    :data:`AGY_KEPT_ENV` copied back from ``os.environ`` when set,
    :data:`AGY_DROPPED_HANDLES` removed, and :data:`AGY_FORCED_ENV` set.
    There is no second marker list.

    ``scrubbed_env`` is imported here rather than at module level:
    :mod:`repoach.review` imports ``.reviewer`` from its ``__init__``, so a
    module-level import would initialise the whole ``review`` package when
    the proxy loads this provider and could close an import cycle. The same
    edge is settled the same way in ``repoach.gates.commands._scrubbed_env``
    (SP-PROVIDER-ANTIGRAVITY-CLI D8).
    """
    from repoach.review.secret_env import scrubbed_env

    env = scrubbed_env()
    for name in AGY_KEPT_ENV:
        value = os.environ.get(name)
        if value is not None:
            env[name] = value
    for name in AGY_DROPPED_HANDLES:
        env.pop(name, None)
    env.update(AGY_FORCED_ENV)
    return env


# parse_agy_version and agy_version_problem are imported from .probe


def checked_argv_value(
    name: str,
    value: str,
    pattern: str,
    error: type[ProviderError] = InvalidRequestError,
) -> str:
    """Return ``value`` when the whole of it matches ``pattern``, else refuse it (G14).

    Every ``agy`` argv token taken from request or settings data goes
    through here before any child is spawned, so none can pass for a flag
    of its own. A request value is refused as ``InvalidRequestError``
    (400); a settings value is refused at construction with the class
    the registry uses for an invalid provider configuration.

    Args:
        name: What the value is, for the error text.
        value: The candidate argv token.
        pattern: The allow pattern the whole value must match.
        error: The class raised on a mismatch.

    Raises:
        ProviderError: ``error`` when ``value`` does not match ``pattern``.
    """
    if re.fullmatch(pattern, value) is None:
        raise error(f"agy {name} {value[:200]!r} is not a valid {name}")
    return value


def _json_object(line: str) -> dict[str, Any] | None:
    """Decode one NDJSON line into a dict, or None when it is not a JSON object."""
    stripped = line.strip()
    if not stripped:
        return None
    try:
        obj = json.loads(stripped)
    except ValueError as exc:
        logger.debug("{}_STDOUT_LINE_NOT_JSON: {}", AGY_LOG_PREFIX, exc)
        return None
    return obj if isinstance(obj, dict) else None


def tool_step_name(event: Mapping[str, Any]) -> str | None:
    """Return the tool name of a ``step_update`` tool step, or None for any other event.

    A tool step with no ``tool_name`` yields ``""``, so the caller treats it
    as a tool that is not ``finish``.
    """
    if event.get("event") != "step_update":
        return None
    step = event.get("step_update")
    if not isinstance(step, dict) or step.get("step_type") != "tool":
        return None
    return str(step.get("tool_name") or "")


def extract_agy_result(stdout: str) -> dict[str, Any] | None:
    """Return the terminal ``{"event": "result", "result": {...}}`` payload, or None."""
    for line in reversed(stdout.splitlines()):
        obj = _json_object(line)
        if obj is not None and obj.get("event") == "result" and isinstance(obj.get("result"), dict):
            return obj["result"]
    return None


@dataclass(frozen=True)
class AgyTurnOutput:
    """What one ``agy`` turn printed, with the result parsed from it once.

    Attributes:
        stdout: Everything the turn printed on stdout.
        stderr: Everything the turn printed on stderr.
        payload: :func:`extract_agy_result` of ``stdout``. It is derived at
            construction and cannot be passed in, so it never disagrees
            with ``stdout``.
    """

    stdout: str
    stderr: str
    payload: dict[str, Any] | None = field(init=False)

    def __post_init__(self) -> None:
        """Parse the result event of ``stdout``."""
        object.__setattr__(self, "payload", extract_agy_result(self.stdout))


def agy_result_error(
    payload: Mapping[str, Any],
    request_id: str | None,
    *,
    prefix: str = "",
    measurement: AgyFailureMeasurement | None = None,
) -> ProviderError:
    """Turn a non-``SUCCESS`` ``agy`` result into the error the failover reads.

    Every status other than ``SUCCESS`` lands here: ``ERROR``,
    ``CANCELED``, ``INTERRUPTED``, ``INVALID``, ``WAITING``, ``RUNNING``, a
    status ``agy`` does not document, and a missing one (G3). The partial
    ``response`` of such a turn is never surfaced. An error text of
    :data:`CLI_OUTPUT_CAP_ERROR` is an :class:`OutputCapExceededError`;
    anything else, an exhausted quota or an unauthenticated turn included,
    is a plain :class:`ProviderError` (SP-PROVIDER-ANTIGRAVITY-CLI D2).

    Args:
        payload: The ``result`` object ``agy`` emitted.
        request_id: Optional request id appended to the message.
        prefix: Text put before the ``agy`` error text.
        measurement: Optional structured failure measurement to attach as
            ``raw_error``.
    """
    error = payload.get("error")
    status = payload.get("status")
    text = str(error or f"agy returned status={status!r}")
    if status is not None:
        status = clip_agy_text(status, AGY_MEASURE_STATUS_MAX_CHARS)
    shown = clip_agy_text(error or f"agy returned status={status!r}", CLI_ERROR_TEXT_MAX_CHARS)
    message = append_request_id(f"{prefix}{shown}", request_id)
    raw = measurement.as_dict() if measurement is not None else None
    if CLI_OUTPUT_CAP_ERROR in text.lower():
        return OutputCapExceededError(message, raw_error=raw if raw is not None else dict(payload))
    return ProviderError(message, raw_error=raw)


def agy_exit_error(
    returncode: int | None,
    output: AgyTurnOutput,
    request_id: str | None,
    *,
    measurement: AgyFailureMeasurement | None = None,
) -> ProviderError:
    """Turn a non-zero ``agy`` exit into the error the failover reads.

    A non-``SUCCESS`` result event's error text is preferred. Without one,
    the detail is stderr, else the non-event lines of stdout (never a stream
    event, so no model output or prompt echo framed as one), redacted and
    then cut at :data:`CLI_ERROR_TEXT_MAX_CHARS`.

    Args:
        returncode: The CLI's exit status.
        output: What the turn printed. Its ``payload`` is the only result
            read; stdout is not parsed for one again.
        request_id: Optional request id appended to the message.
        measurement: Optional structured failure measurement to attach as
            ``raw_error``.
    """
    prefix = f"agy CLI exited {returncode}: "
    payload = output.payload
    if payload is not None and payload.get("status") != "SUCCESS":
        return agy_result_error(payload, request_id, prefix=prefix, measurement=measurement)
    detail = output.stderr.strip() or non_event_text(output.stdout)
    shown = clip_agy_text(detail, CLI_ERROR_TEXT_MAX_CHARS)
    return ProviderError(
        append_request_id(f"{prefix}{shown}", request_id),
        raw_error=measurement.as_dict() if measurement is not None else None,
    )


def _apply_agy_usage(sse: SSEBuilder, payload: Mapping[str, Any]) -> None:
    """Copy ``agy`` input token counts onto ``sse``.

    ``usage.input_tokens`` includes ``cache_read_tokens``, so the uncached
    part stored on ``sse.input_tokens`` is the difference, floored at 0.
    """
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return
    cache_read = usage.get("cache_read_tokens")
    if not isinstance(cache_read, int) or cache_read < 0:
        cache_read = 0
    sse.cache_read_tokens = cache_read
    reported = usage.get("input_tokens")
    if isinstance(reported, int) and reported >= 0:
        sse.input_tokens = max(0, reported - cache_read)


def _emit_reply(sse: SSEBuilder, response: str) -> tuple[list[str], bool, int]:
    """Translate an ``agy`` reply text into Anthropic SSE content blocks.

    The text ``<tool_use>`` blocks :class:`HeuristicToolParser` finds become
    ``tool_use`` content blocks; the rest is one text block.

    Args:
        sse: The turn's SSE builder; its block state advances.
        response: The ``response`` of a ``SUCCESS`` result event.

    Returns:
        The SSE events in emission order, whether a ``tool_use`` block was
        emitted, and the number of text characters emitted.
    """
    events: list[str] = []
    heuristic = HeuristicToolParser()
    filtered_text, detected_tools = heuristic.feed(response)
    tool_use_emitted = False
    text_chars_emitted = 0
    if filtered_text:
        events.extend(sse.ensure_text_block())
        events.append(sse.emit_text_delta(filtered_text))
        text_chars_emitted += len(filtered_text)
    for tool_use in (*detected_tools, *heuristic.flush()):
        events.extend(sse.close_content_blocks())
        block_idx = sse.blocks.allocate_index()
        events.append(
            sse.content_block_start(block_idx, "tool_use", id=tool_use["id"], name=tool_use["name"])
        )
        events.append(
            sse.content_block_delta(block_idx, "input_json_delta", json.dumps(tool_use["input"]))
        )
        events.append(sse.content_block_stop(block_idx))
        tool_use_emitted = True
    return events, tool_use_emitted, text_chars_emitted


def _error_events(sse: SSEBuilder, message: str) -> list[str]:
    """Close the turn's open content blocks, then emit ``message`` as the SSE error block.

    Every failure branch of :meth:`AntigravityProvider.stream_response`
    ends its stream with these events, in this order.
    """
    return [*sse.close_content_blocks(), *sse.emit_error(message)]


class AntigravityProvider(BaseProvider):
    """Runs one headless ``agy`` child per request and replays its answer as Anthropic SSE."""

    def __init__(
        self,
        config: ProviderConfig,
        *,
        cli_path: str = "agy",
        default_model: str = AGY_DEFAULT_MODEL,
        subprocess_timeout: float = 600.0,
        workdir_parent: Path | None = None,
    ) -> None:
        """Initialise the provider.

        Args:
            config: Common provider config (timeouts, rate limit).
            cli_path: Path or name of the ``agy`` executable.
            default_model: ``agy`` slug used when the request names no model.
            subprocess_timeout: Hard cap in seconds on a single turn.
            workdir_parent: Directory the per-turn workdirs are created
                in; :func:`default_workdir_parent` when None. It must be
                a private 0700 directory of the current user.

        Raises:
            AuthenticationError: ``cli_path``, the executable it resolves to,
                or ``default_model`` is not a safe argv value (G14); the
                class the registry raises for an invalid provider
                configuration.
        """
        super().__init__(config)
        checked_argv_value("cli path", cli_path, AGY_CLI_PATH_PATTERN, AuthenticationError)
        checked_argv_value("model", default_model, AGY_MODEL_SLUG_PATTERN, AuthenticationError)
        resolved = shutil.which(cli_path)
        if resolved is None:
            logger.warning(
                "{}_CLI_UNRESOLVABLE: cli_path={!r} not found on PATH; spawns will fail",
                AGY_LOG_PREFIX,
                cli_path,
            )
        self._cli_path = checked_argv_value(
            "cli path", resolved or cli_path, AGY_CLI_PATH_PATTERN, AuthenticationError
        )
        self._default_model = default_model
        self._subprocess_timeout = subprocess_timeout
        self._workdir_parent = workdir_parent
        self._version_checked = False
        self._version_lock = asyncio.Lock()
        self._global_rate_limiter = GlobalRateLimiter.get_scoped_instance(
            "antigravity",
            rate_limit=config.rate_limit,
            rate_window=config.rate_window,
            max_concurrency=config.max_concurrency,
        )

    async def cleanup(self) -> None:
        """No persistent resources held: each turn removes its own workdir."""
        return None

    async def stream_response(
        self,
        request: Any,
        input_tokens: int = 0,
        *,
        request_id: str | None = None,
    ) -> AsyncIterator[str]:
        """Run one ``agy`` turn and yield Anthropic SSE events.

        This generator builds the prompt and argv, hands the process work
        to :meth:`_run_validated_turn`, maps its errors and emits the SSE.
        Every failure emits an SSE error event and raises a
        :class:`ProviderError`; the helper has already killed the child's
        process group and removed the workdir by then.
        """
        message_id = f"msg_{uuid.uuid4()}"
        sse = SSEBuilder(
            message_id,
            request.model,
            input_tokens,
            log_full_content=self._config.log_full_content,
        )
        full_prompt = self._build_full_prompt(request)
        cli_model = self._cli_model_for(request.model)
        cmd = self._turn_argv(cli_model)
        req_tag = f" request_id={request_id}" if request_id else ""
        logger.info(
            "{}_STREAM:{} model={} prompt_chars={} cmd={}",
            AGY_LOG_PREFIX,
            req_tag,
            cli_model,
            len(full_prompt),
            shlex.join(cmd),
        )

        yield sse.message_start()

        async with self._global_rate_limiter.concurrency_slot():
            try:
                payload = await self._run_validated_turn(cmd, full_prompt, request_id, req_tag)
                reply_events, tool_use_emitted, text_chars_emitted = _emit_reply(
                    sse, str(payload.get("response") or "")
                )
                for event in reply_events:
                    yield event

                stop_reason = "tool_use" if tool_use_emitted else "end_turn"
                output_tokens = resolve_output_tokens(payload, text_chars_emitted)
                _apply_agy_usage(sse, payload)

            except (asyncio.CancelledError, GeneratorExit):
                raise
            except asyncio.TimeoutError as exc:
                err = f"agy CLI timed out after {self._subprocess_timeout}s"
                logger.error("{}_TIMEOUT:{} {}", AGY_LOG_PREFIX, req_tag, err)
                for event in _error_events(sse, append_request_id(err, request_id)):
                    yield event
                raise ProviderError(err) from exc
            except OSError as exc:
                err = f"agy CLI spawn failed: {exc}"
                logger.error("{}_SPAWN_FAILED:{} {}", AGY_LOG_PREFIX, req_tag, err)
                for event in _error_events(sse, append_request_id(err, request_id)):
                    yield event
                raise ProviderError(err) from exc
            except ProviderError as exc:
                logger.error("{}_ERROR:{} {}", AGY_LOG_PREFIX, req_tag, exc)
                for event in _error_events(sse, str(exc)):
                    yield event
                raise

        for event in sse.close_content_blocks():
            yield event
        yield sse.message_delta(stop_reason, output_tokens)
        yield sse.message_stop()

    def _turn_argv(self, cli_model: str) -> list[str]:
        """Return the argv of one turn (G1); ``cli_model`` has passed G14 already."""
        return [
            self._cli_path,
            "--disable-slash-commands",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--model",
            cli_model,
            "--settings",
            AGY_SESSION_SETTINGS,
            "--agent",
            AGY_TEXT_ONLY_AGENT,
        ]

    async def _run_validated_turn(
        self, cmd: list[str], full_prompt: str, request_id: str | None, req_tag: str
    ) -> dict[str, Any]:
        """Spawn one ``agy`` turn, read it and return its validated ``SUCCESS`` result.

        Waits out the rate limiter's block, checks the version (G8), makes
        and re-checks the turn's workdir (G9), spawns ``cmd`` there with the
        scrubbed env (G10), sends ``full_prompt`` as one ``stream-json`` user
        event, reads stdout line by line (G7) under ``subprocess_timeout``
        and validates the exit status and the ``result`` event (G3). The
        child's process group is killed and the workdir removed on every
        exit path, before this returns or raises.

        Args:
            cmd: The turn's argv from :meth:`_turn_argv`.
            full_prompt: The flattened prompt from :meth:`_build_full_prompt`.
            request_id: Optional request id appended to error messages.
            req_tag: The ``request_id=`` log suffix, or empty.

        Returns:
            The ``result`` payload, whose ``status`` is ``SUCCESS``.

        Raises:
            asyncio.TimeoutError: The turn outran ``subprocess_timeout``.
            OSError: ``agy`` could not be spawned.
            ProviderError: Any other failure, with the class the caller maps.
        """
        stdin_line = (
            json.dumps({"event": "user", "message": {"content": full_prompt}}, ensure_ascii=False)
            + "\n"
        )
        proc: asyncio.subprocess.Process | None = None
        workdir: Path | None = None
        try:
            await self._global_rate_limiter.wait_if_blocked()
            await self._ensure_version(req_tag)
            workdir = make_turn_workdir(self._workdir_parent, log_prefix=AGY_LOG_PREFIX)
            check_turn_workdir(workdir)
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(workdir),
                start_new_session=True,
                env=scrub_antigravity_env(),
                limit=AGY_STDOUT_LINE_LIMIT,
            )
            register_pid(proc.pid)
            stdout, stderr = await asyncio.wait_for(
                self._run_turn(proc, stdin_line.encode("utf-8"), request_id),
                timeout=self._subprocess_timeout,
            )
            output = AgyTurnOutput(stdout=stdout, stderr=stderr)
            payload = output.payload
            succeeded = payload is not None and payload.get("status") == "SUCCESS"
            if proc.returncode == 0 and succeeded:
                return payload
            measurement = measure_agy_failure(
                returncode=proc.returncode,
                stdout=stdout,
                stderr=stderr,
                result_payload=payload,
                req_tag=req_tag,
            )
            if proc.returncode != 0:
                raise agy_exit_error(proc.returncode, output, request_id, measurement=measurement)
            if payload is None:
                shown = clip_agy_text(non_event_text(stdout), _AGY_SHORT_TEXT_MAX_CHARS)
                raise ProviderError(
                    append_request_id(f"agy CLI emitted no result event: {shown}", request_id),
                    raw_error=measurement.as_dict(),
                )
            raise agy_result_error(payload, request_id, measurement=measurement)
        finally:
            if proc is not None:
                await kill_subprocess_on_exit(proc, req_tag, log_prefix=AGY_LOG_PREFIX, group=True)
                unregister_pid(proc.pid)
            if workdir is not None:
                remove_workdir(workdir, req_tag, AGY_LOG_PREFIX)

    async def _run_turn(
        self, proc: asyncio.subprocess.Process, stdin_bytes: bytes, request_id: str | None
    ) -> tuple[str, str]:
        """Feed the prompt, read stdout line by line, and return ``(stdout, stderr)``.

        Raises:
            AgyToolUseError: A tool step other than ``finish`` was read; the
                caller's cleanup kills the child's process group.
        """
        if proc.stdin is None or proc.stdout is None or proc.stderr is None:
            raise ProviderError(append_request_id("agy child spawned without pipes", request_id))
        stderr_task = asyncio.ensure_future(proc.stderr.read())
        try:
            try:
                proc.stdin.write(stdin_bytes)
                await proc.stdin.drain()
                proc.stdin.close()
            except (BrokenPipeError, ConnectionResetError) as exc:
                logger.warning(
                    "{}_STDIN_CLOSED: agy closed stdin before the prompt was sent: {}",
                    AGY_LOG_PREFIX,
                    exc,
                )
            lines: list[str] = []
            while raw := await self._read_stdout_line(proc.stdout, request_id):
                line = raw.decode("utf-8", errors="replace")
                lines.append(line)
                event = _json_object(line)
                tool = tool_step_name(event) if event is not None else None
                if tool is not None and tool != "finish":
                    named = clip_agy_text(tool, _AGY_SHORT_TEXT_MAX_CHARS)
                    raise AgyToolUseError(
                        append_request_id(
                            f"agy turn discarded: tool step {named!r} in a text-only turn",
                            request_id,
                        )
                    )
            await proc.wait()
            stderr_b = await stderr_task
        finally:
            if not stderr_task.done():
                stderr_task.cancel()
        return "".join(lines), stderr_b.decode("utf-8", errors="replace")

    @staticmethod
    async def _read_stdout_line(stdout: asyncio.StreamReader, request_id: str | None) -> bytes:
        """Return the next stdout line, or ``b""`` at end of stream.

        Raises:
            AgyOutputLineError: The line outgrew :data:`AGY_STDOUT_LINE_LIMIT`;
                ``readline`` reports that as a ``ValueError``.
        """
        try:
            return await stdout.readline()
        except ValueError as exc:
            raise AgyOutputLineError(
                append_request_id(
                    f"agy stdout line longer than {AGY_STDOUT_LINE_LIMIT} bytes: {exc}",
                    request_id,
                )
            ) from exc

    async def _ensure_version(self, req_tag: str) -> None:
        """Run ``agy --version`` once per provider and refuse an old or unreadable ``agy``.

        Only a passing probe is remembered: a failed one (for instance a
        self-update that outran the cap, A4) is retried on the next turn.

        Raises:
            AgyVersionError: The probe failed, timed out, printed no
                ``X.Y.Z`` first line, or reported a version below
                :data:`AGY_MIN_VERSION`.
        """
        async with self._version_lock:
            if self._version_checked:
                return
            output = await self._probe_version(req_tag)
            problem = agy_version_problem(output)
            if problem is not None:
                raise AgyVersionError(problem)
            self._version_checked = True

    async def _probe_version(self, req_tag: str) -> str:
        """Return the stdout of ``agy --version``, run in its own private workdir like a turn.

        The probe never runs in the proxy's cwd: a checkout's ``.agents``
        or ``.git`` customizations (a PreInvocation hook among them) would
        load next to an environment that may hold ``GEMINI_API_KEY`` (G9).
        It gets a fresh workdir from :func:`make_turn_workdir` under the
        same parent as turns, re-checked by :func:`check_turn_workdir`, and
        removed afterwards.

        Raises:
            AgyWorkdirError: The workdir cannot be made private, as for a turn.
            AgyVersionError: The probe could not start, timed out or failed.
        """
        workdir = make_turn_workdir(self._workdir_parent, log_prefix=AGY_LOG_PREFIX)
        try:
            check_turn_workdir(workdir)
            return await self._run_version_probe(workdir, req_tag)
        finally:
            remove_workdir(workdir, req_tag, AGY_LOG_PREFIX)

    async def _run_version_probe(self, workdir: Path, req_tag: str) -> str:
        """Run ``agy --version`` in ``workdir`` (scrubbed env, own process group, capped)."""
        try:
            proc = await asyncio.create_subprocess_exec(
                self._cli_path,
                "--version",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(workdir),
                start_new_session=True,
                env=scrub_antigravity_env(),
            )
        except OSError as exc:
            raise AgyVersionError(f"agy --version could not start: {exc}") from exc
        register_pid(proc.pid)
        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(), timeout=AGY_VERSION_PROBE_TIMEOUT_S
            )
        except asyncio.TimeoutError as exc:
            raise AgyVersionError(
                f"agy --version timed out after {AGY_VERSION_PROBE_TIMEOUT_S}s"
            ) from exc
        finally:
            await kill_subprocess_on_exit(proc, req_tag, log_prefix=AGY_LOG_PREFIX, group=True)
            unregister_pid(proc.pid)
        if proc.returncode != 0:
            detail = clip_agy_text(
                stderr_b.decode("utf-8", errors="replace").strip(), _AGY_SHORT_TEXT_MAX_CHARS
            )
            raise AgyVersionError(f"agy --version exited {proc.returncode}: {detail}")
        return stdout_b.decode("utf-8", errors="replace")

    def _cli_model_for(self, requested: str) -> str:
        """Resolve the ``agy`` model slug for a requested model (G2).

        ``antigravity/`` is stripped; an empty name is the default model, a
        tier alias (``opus``, ``sonnet``, ``haiku``) maps through
        :data:`AGY_TIER_MODELS`, and anything else is passed verbatim once
        it matches :data:`AGY_MODEL_SLUG_PATTERN` (G14). It travels as the
        separate token after ``--model``: no ``--model=<slug>`` form is
        documented for ``agy``.

        Raises:
            InvalidRequestError: The resolved slug is not a safe argv value;
                nothing has been spawned.
        """
        slug = (requested or "").removeprefix("antigravity/").strip()
        if not slug:
            return self._default_model
        return checked_argv_value(
            "model", AGY_TIER_MODELS.get(slug.lower(), slug), AGY_MODEL_SLUG_PATTERN
        )

    @classmethod
    def _build_full_prompt(cls, request: Any) -> str:
        """Flatten system prompt, tool appendix and chat history into one prompt (A2, G12)."""
        return build_full_prompt(request)

    @staticmethod
    def _render_tools_appendix(tools: Any) -> str:
        """Render the request's ``tools`` as the text ``<tool_use>`` contract."""
        return render_tools_appendix(tools)


# Re-exported from .probe and .framing for backward compatibility
__all__ = [
    "AGY_MESSAGE_CLOSE",
    "AGY_MESSAGE_NONCE_BYTES",
    "AGY_MESSAGE_OPEN",
    "AGY_MIN_VERSION",
    "AGY_VERSION_PROBE_TIMEOUT_S",
    "AgyVersionError",
    "AntigravityProvider",
    "agy_version_problem",
    "build_full_prompt",
    "parse_agy_version",
    "render_tools_appendix",
]
