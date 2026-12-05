"""Claude Code subprocess provider.

Routes Anthropic ``Messages`` requests through the local ``claude``
CLI in ``--print`` mode, which authenticates via OAuth and bills
against the user's Claude MAX subscription rather than API credits.

Tradeoffs vs the native Anthropic API:
- One subprocess per request (latency overhead ~0.5-2 s).
- No mid-stream cancellation; the CLI returns a single JSON object.
- Output is a final assistant text — emitted as a single SSE
  ``content_block`` to the caller. ``<tool_use>`` text blocks
  produced by the model are converted to native ``tool_use`` SSE
  blocks via :class:`HeuristicToolParser`, matching what the rest
  of the proxy expects.
- Token counts are the CLI's own ``usage`` report (input, prompt
  cache, output) copied onto the terminal ``message_delta``; a count
  the CLI does not report falls back to the caller's estimate.
"""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import shutil
import tempfile
import uuid
from collections.abc import AsyncIterator, Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from loguru import logger

from repoach.llm_proxy.cli.process_registry import register_pid, unregister_pid
from repoach.llm_proxy.core.anthropic import (
    HeuristicToolParser,
    SSEBuilder,
    append_request_id,
)
from repoach.llm_proxy.providers.base import BaseProvider, ProviderConfig
from repoach.llm_proxy.providers.cli_common import (
    CLI_ERROR_TEXT_MAX_CHARS,
    CLI_OUTPUT_CAP_ERROR,
    content_text,
    extract_system_prompt,
    extract_tool_meta,
    kill_subprocess_on_exit,
    resolve_output_tokens,
    role_of,
    thinking_disabled,
)
from repoach.llm_proxy.providers.exceptions import (
    OutputCapExceededError,
    ProviderError,
    SubscriptionLimitError,
)
from repoach.llm_proxy.providers.rate_limit import GlobalRateLimiter

from .usage_limit import MAX_HOLD_S, parse_usage_limit, until_phrase

OUTPUT_CAP_ENV = "CLAUDE_CODE_MAX_OUTPUT_TOKENS"
"""The variable ``claude`` reads its per-reply output-token cap from."""

THINKING_BUDGET_ENV = "MAX_THINKING_TOKENS"
"""The variable ``claude`` reads its thinking budget from; 0 turns thinking off.

Measured 2026-11-04 with ``claude`` 2.1.317 on ``claude-opus-5-5``: the
model ignores it. The same prompt thought 3 960 tokens with a budget of
512 and 3 709 with 0 (SP-REVIEW-SURVIVES-TRANSPORT-FAILURES F12)."""

CLI_THINKING_HEADROOM_TOKENS = 32_000
"""Tokens added to the caller's ``max_tokens`` for the CLI's output cap.

The CLI applies :data:`OUTPUT_CAP_ENV` to each reply, thinking included,
and :data:`THINKING_BUDGET_ENV` does not bound the thinking (above). On
2026-11-04 the Sentinel asked for 4 096 tokens on #288: four replies of
4 096 thinking tokens, then ``max_output_tokens``, $2.16 and no answer.
The answer keeps the caller's cap; the thinking gets this headroom
(SP-REVIEW-SURVIVES-TRANSPORT-FAILURES D6)."""


def _cli_payload(stdout: str) -> dict[str, Any] | None:
    """Return the CLI's JSON object from ``stdout``, None when it printed none."""
    try:
        payload = json.loads(stdout.strip())
    except (json.JSONDecodeError, ValueError) as exc:
        logger.debug("CLAUDE_CODE_STDOUT_NOT_JSON: {}", exc)
        return None
    return payload if isinstance(payload, dict) else None


def cli_result_error(
    payload: Mapping[str, Any],
    request_id: str | None,
    *,
    prefix: str = "",
    now: datetime | None = None,
) -> ProviderError:
    """Turn the CLI's error result into the error the failover reads.

    The message is the CLI's own ``result`` text (``API Error: Claude's
    response exceeded the 4096 output token maximum…``), not the head of
    its JSON, which ends before ``is_error`` and ``result`` (#288, where
    the logged error stopped after 200 characters of usage counts).
    ``api_error == "max_output_tokens"`` is an
    :class:`~repoach.llm_proxy.providers.exceptions.OutputCapExceededError`;
    the usage-limit answer
    (:func:`~repoach.llm_proxy.providers.claude_code.usage_limit.parse_usage_limit`)
    is a :class:`~repoach.llm_proxy.providers.exceptions.SubscriptionLimitError`
    carrying the time the provider is held until.

    Args:
        payload: The CLI's JSON object.
        request_id: The request id appended to the message.
        prefix: Optional prefix prepended before the CLI's result text.
        now: The current time the hold is counted from; the breaker's
            wall clock when omitted.
    """
    text = str(payload.get("result") or payload.get("error") or "claude CLI returned is_error")
    message = append_request_id(f"{prefix}{text[:CLI_ERROR_TEXT_MAX_CHARS]}", request_id)
    if (
        payload.get("api_error") == CLI_OUTPUT_CAP_ERROR
        or payload.get("error") == CLI_OUTPUT_CAP_ERROR
    ):
        return OutputCapExceededError(message, raw_error=dict(payload))
    limit = parse_usage_limit(payload, now=now)
    if limit is not None:
        logger.warning(
            "claude_code_subscription_exhausted resets_at={} until={} ttl_s={:.0f} "
            "defaulted={} capped={} cap_s={:.0f}",
            limit.resets_at.isoformat() if limit.resets_at else None,
            limit.until.isoformat(),
            limit.ttl_s,
            limit.defaulted,
            limit.capped,
            MAX_HOLD_S,
        )
        return SubscriptionLimitError(
            message, limit=limit, until=until_phrase(limit), raw_error=dict(payload)
        )
    return ProviderError(message)


def cli_exit_error(
    returncode: int | None, stdout: str, stderr: str, request_id: str | None
) -> ProviderError:
    """Turn a non-zero CLI exit into the error the failover reads.

    A CLI that printed its JSON result says why in it
    (:func:`cli_result_error`); otherwise stderr, else the head of
    stdout, names the failure as before.

    Args:
        returncode: The CLI's exit status.
        stdout: What it printed on stdout.
        stderr: What it printed on stderr.
        request_id: The request id appended to the message.
    """
    prefix = f"claude CLI exited {returncode}: "
    payload = _cli_payload(stdout)
    if payload is not None and payload.get("is_error"):
        return cli_result_error(payload, request_id, prefix=prefix)
    err = f"{prefix}{stderr.strip() or stdout.strip()[:200]}"
    return ProviderError(append_request_id(err, request_id))


class ClaudeCodeProvider(BaseProvider):
    """Wraps ``claude -p`` to expose MAX-billed completions.

    ``claude --print`` does not accept the Anthropic ``tools`` field as
    API input, so the provider strips ``tools`` from the request and
    renders the tool contract as a text appendix on the system prompt,
    then parses the model's ``<tool_use>`` text back into native
    ``tool_use`` blocks. It is therefore a first-class member of the one
    chain — the last-resort backstop that serves tool requests via
    emulation when the native providers ahead of it are all down.
    """

    def __init__(
        self,
        config: ProviderConfig,
        *,
        cli_path: str = "claude",
        default_model: str = "sonnet",
        subprocess_timeout: float = 600.0,
        own_process_group: bool = False,
        child_env: Callable[[Mapping[str, str]], dict[str, str]] | None = None,
    ) -> None:
        """Initialise the provider.

        Args:
            config: Common provider config (timeouts, rate limit).
            cli_path: Path or name of the ``claude`` executable.
            default_model: Fallback model alias when the request
                does not name an explicit Claude alias.
            subprocess_timeout: Hard cap (seconds) on a single
                ``claude -p`` invocation. Set higher than the proxy's
                generic HTTP read timeout because cold starts +
                cache-creation on the first turn can exceed 2 min.
            own_process_group: Spawn each ``claude`` in its own session
                and kill the whole group on timeout or cancellation.
                The in-process direct provider sets it
                (SP-UNIVERSAL-PROVIDERS); the gateway keeps the
                single-process kill it always had.
            child_env: Builds the CLI's environment from ``os.environ`` at
                each spawn. None (the gateway) inherits it unchanged; the
                direct provider strips every API key and token so
                ``claude --print`` answers on the login, never on a key.

        The provider runs ``claude`` from a clean tempdir so the CLI
        never auto-loads the proxy's own ``CLAUDE.md``, project
        sessions, or auto-memory; without that isolation the CLI
        would behave like an in-project assistant rather than a
        stateless LLM and contaminate responses.
        """
        super().__init__(config)
        if shutil.which(cli_path) is None:
            logger.warning(
                "CLAUDE_CODE_CLI_UNRESOLVABLE: cli_path={!r} not found on PATH; "
                "subprocess spawns will fail with OSError",
                cli_path,
            )
        resolved_cli = shutil.which(cli_path) or cli_path
        self._cli_path = resolved_cli
        self._default_model = default_model
        self._subprocess_timeout = subprocess_timeout
        self._own_process_group = own_process_group
        self._child_env = child_env
        self._workdir = Path(tempfile.mkdtemp(prefix="repoach_claude_code_"))
        self._global_rate_limiter = GlobalRateLimiter.get_scoped_instance(
            "claude_code",
            rate_limit=config.rate_limit,
            rate_window=config.rate_window,
            max_concurrency=config.max_concurrency,
        )

    async def cleanup(self) -> None:
        """No persistent resources held."""
        return None

    async def stream_response(
        self,
        request: Any,
        input_tokens: int = 0,
        *,
        request_id: str | None = None,
    ) -> AsyncIterator[str]:
        """Run ``claude -p`` and yield Anthropic SSE events.

        The prompt travels via STDIN, never argv: a Developer-session
        conversation serialized into one prompt exceeded the kernel's
        ARG_MAX and the spawn died with ``OSError: Argument list too
        long`` — surfaced as a naked 500 on the backstop hop
        (SP-DEV-PROMISE-DELIVERY step 2, 2026-07-05). The bounded
        system prompt stays in argv; spawn-time ``OSError`` maps to
        :class:`ProviderError` like every other provider failure.
        """
        message_id = f"msg_{uuid.uuid4()}"
        sse = SSEBuilder(
            message_id,
            request.model,
            input_tokens,
            log_full_content=self._config.log_full_content,
        )

        prompt, system_prompt = self._build_prompt(request)
        cli_model = self._cli_model_for(request.model)
        cmd = [
            self._cli_path,
            "--print",
            "--disable-slash-commands",
            "--output-format",
            "json",
            "--model",
            cli_model,
        ]
        sysprompt_path: Path | None = None
        if system_prompt:
            sysprompt_path = self._workdir / f"sysprompt_{uuid.uuid4().hex}.txt"
            sysprompt_path.write_text(system_prompt, encoding="utf-8")
            cmd += ["--system-prompt-file", str(sysprompt_path)]

        req_tag = f" request_id={request_id}" if request_id else ""
        logger.info(
            "CLAUDE_CODE_STREAM:{} model={} prompt_chars={} system_prompt_chars={} cmd={}",
            req_tag,
            cli_model,
            len(prompt),
            len(system_prompt),
            shlex.join(cmd),
        )

        yield sse.message_start()

        proc: asyncio.subprocess.Process | None = None
        async with self._global_rate_limiter.concurrency_slot():
            try:
                await self._global_rate_limiter.wait_if_blocked()
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=str(self._workdir),
                    start_new_session=self._own_process_group,
                    env=self._spawn_env(request),
                )
                register_pid(proc.pid)
                stdout_b, stderr_b = await asyncio.wait_for(
                    proc.communicate(input=prompt.encode("utf-8")),
                    timeout=self._subprocess_timeout,
                )
                stdout = stdout_b.decode("utf-8", errors="replace")
                stderr = stderr_b.decode("utf-8", errors="replace")

                if proc.returncode != 0:
                    raise cli_exit_error(proc.returncode, stdout, stderr, request_id)

                payload = self._parse_cli_json(stdout, request_id)
                if payload.get("is_error"):
                    raise cli_result_error(payload, request_id)

                result_text = payload.get("result") or ""

                heuristic = HeuristicToolParser()
                filtered_text, detected_tools = heuristic.feed(result_text)

                tool_use_emitted = False
                text_chars_emitted = 0

                if filtered_text:
                    for event in sse.ensure_text_block():
                        yield event
                    yield sse.emit_text_delta(filtered_text)
                    text_chars_emitted += len(filtered_text)

                for tool_use in detected_tools:
                    for event in sse.close_content_blocks():
                        yield event
                    block_idx = sse.blocks.allocate_index()
                    yield sse.content_block_start(
                        block_idx,
                        "tool_use",
                        id=tool_use["id"],
                        name=tool_use["name"],
                    )
                    yield sse.content_block_delta(
                        block_idx,
                        "input_json_delta",
                        json.dumps(tool_use["input"]),
                    )
                    yield sse.content_block_stop(block_idx)
                    tool_use_emitted = True

                for tool_use in heuristic.flush():
                    for event in sse.close_content_blocks():
                        yield event
                    block_idx = sse.blocks.allocate_index()
                    yield sse.content_block_start(
                        block_idx,
                        "tool_use",
                        id=tool_use["id"],
                        name=tool_use["name"],
                    )
                    yield sse.content_block_delta(
                        block_idx,
                        "input_json_delta",
                        json.dumps(tool_use["input"]),
                    )
                    yield sse.content_block_stop(block_idx)
                    tool_use_emitted = True

                stop_reason = "tool_use" if tool_use_emitted else "end_turn"
                output_tokens = resolve_output_tokens(payload, text_chars_emitted)
                _apply_cli_input_usage(sse, payload)

            except (asyncio.CancelledError, GeneratorExit):
                raise
            except asyncio.TimeoutError as exc:
                err = f"claude CLI timed out after {self._subprocess_timeout}s"
                logger.error("CLAUDE_CODE_TIMEOUT:{} {}", req_tag, err)
                for event in sse.close_content_blocks():
                    yield event
                for event in sse.emit_error(append_request_id(err, request_id)):
                    yield event
                raise ProviderError(err) from exc
            except OSError as exc:
                err = f"claude CLI spawn failed: {exc}"
                logger.error("CLAUDE_CODE_SPAWN_FAILED:{} {}", req_tag, err)
                for event in sse.close_content_blocks():
                    yield event
                for event in sse.emit_error(append_request_id(err, request_id)):
                    yield event
                raise ProviderError(err) from exc
            except ProviderError as exc:
                logger.error("CLAUDE_CODE_ERROR:{} {}", req_tag, exc)
                for event in sse.close_content_blocks():
                    yield event
                for event in sse.emit_error(str(exc)):
                    yield event
                raise
            finally:
                if proc is not None:
                    await kill_subprocess_on_exit(
                        proc,
                        req_tag,
                        log_prefix="CLAUDE_CODE",
                        group=self._own_process_group,
                    )
                    unregister_pid(proc.pid)
                if sysprompt_path is not None:
                    try:
                        sysprompt_path.unlink(missing_ok=True)
                    except OSError:
                        logger.warning(
                            "CLAUDE_CODE_SYSPROMPT_CLEANUP_FAILED:{} "
                            "could not unlink sysprompt file {}",
                            req_tag,
                            sysprompt_path,
                        )

        for event in sse.close_content_blocks():
            yield event
        yield sse.message_delta(stop_reason, output_tokens)
        yield sse.message_stop()

    def _spawn_env(self, request: Any) -> dict[str, str] | None:
        """Return the child's environment, carrying the request's ``max_tokens``.

        ``claude --print`` has no output-cap flag; it reads
        :data:`OUTPUT_CAP_ENV` instead. Without it the CLI answered past
        the cap the caller asked for (the refuter's 800 tokens, exceeded
        on 5 of 9 calls of Yoob !327, 2026-10-25). The cap is the
        caller's ``max_tokens`` plus :data:`CLI_THINKING_HEADROOM_TOKENS`:
        the CLI counts thinking in it and nothing bounds the thinking. A
        request whose ``thinking`` is ``{"type": "disabled"}`` sets
        :data:`THINKING_BUDGET_ENV` to 0. ``None`` keeps the parent
        environment when there is neither a filter, a cap nor a thinking
        switch.
        """
        base = None if self._child_env is None else self._child_env(os.environ)
        extra: dict[str, str] = {}
        cap = getattr(request, "max_tokens", None)
        if isinstance(cap, int) and not isinstance(cap, bool) and cap > 0:
            extra[OUTPUT_CAP_ENV] = str(cap + CLI_THINKING_HEADROOM_TOKENS)
        if thinking_disabled(request):
            extra[THINKING_BUDGET_ENV] = "0"
        if not extra:
            return base
        return {**(os.environ if base is None else base), **extra}

    def _cli_model_for(self, requested: str) -> str:
        """Pick a CLI model alias from the upstream Claude name."""
        lower = (requested or "").lower()
        if "haiku" in lower:
            return "haiku"
        if "opus" in lower:
            return "opus"
        if "sonnet" in lower:
            return "sonnet"
        return self._default_model

    def _build_prompt(self, request: Any) -> tuple[str, str]:
        """Flatten an Anthropic ``MessagesRequest`` into one prompt.

        The CLI does not accept structured chat history, so we stitch
        every prior turn into a single user prompt with explicit
        markers, leaving the genuine system prompt for
        ``--system-prompt``.

        The Anthropic ``tools`` field cannot be forwarded to ``claude
        -p`` (it would only be honoured via an MCP server). We instead
        render the schema as a text appendix that explicitly tells
        the model to emit text-based ``<tool_use>{...}</tool_use>``
        blocks — the harness's :class:`HeuristicToolParser` parses
        those out of the streamed response.
        """
        system_text = extract_system_prompt(request)
        tools_appendix = self._render_tools_appendix(getattr(request, "tools", None))
        if tools_appendix:
            system_text = system_text + "\n\n" + tools_appendix if system_text else tools_appendix
        messages = getattr(request, "messages", []) or []

        lines: list[str] = []
        for idx, msg in enumerate(messages):
            role = role_of(msg)
            text = content_text(msg)
            if not text.strip():
                continue
            if idx == len(messages) - 1 and role == "user":
                lines.append(text)
            else:
                lines.append(f"[{role}]\n{text}")
        prompt = "\n\n".join(lines).strip() or "(empty)"
        return prompt, system_text

    @staticmethod
    def _render_tools_appendix(tools: Any) -> str:
        """Render the ``tools`` schema as a text contract appended to the system prompt.

        ``claude -p`` cannot natively call structured tools without an
        MCP server, so without this appendix Claude Sonnet will see the
        prompt mention tool names but find no mounted tool, then refuse
        with a hallucinated MCP-not-mounted error instead of emitting
        the text-based ``<tool_use>`` blocks the harness expects.
        """
        if not tools:
            return ""
        lines = [
            "TOOL CALL PROTOCOL — READ CAREFULLY",
            "",
            "You do NOT have native (MCP) tool execution in this run. The",
            "harness expects you to emit tool calls as plain TEXT blocks",
            "in this exact format (one block per turn unless explicitly",
            "asked to chain):",
            "",
            '    <tool_use>{"name": "<tool_name>", "args": {<json args>}}</tool_use>',
            "",
            "Each tool call must be a single self-closed XML-like tag",
            "containing a JSON object with EXACTLY two keys: ``name`` and",
            "``args``. The harness parses these tags out of your text",
            "response, executes the tool, and re-injects the result on",
            "the next turn as a ``<tool_result>...</tool_result>`` block.",
            "",
            "Available tools:",
            "",
        ]
        for tool in tools:
            name, description, schema = extract_tool_meta(tool)
            if not name:
                continue
            lines.append(f"- **{name}**: {description or '(no description)'}")
            if schema:
                params = schema.get("properties") if isinstance(schema, dict) else None
                if isinstance(params, dict) and params:
                    arg_keys = ", ".join(sorted(params))
                    required = (
                        ", ".join(schema.get("required", [])) if isinstance(schema, dict) else ""
                    )
                    lines.append(
                        f"  args: {{{arg_keys}}}" + (f" required={required}" if required else "")
                    )
        lines += [
            "",
            "DO NOT call any other tool, search the file system, or write",
            "to disk. The harness only listens for ``<tool_use>`` text",
            "blocks. End your turn with the next required tool call,",
            "until the mission's `finish` tool is the appropriate next step.",
        ]
        return "\n".join(lines)

    @staticmethod
    def _parse_cli_json(stdout: str, request_id: str | None) -> dict[str, Any]:
        """Parse the JSON object emitted by ``claude -p --output-format json``."""
        text = stdout.strip()
        if not text:
            raise ProviderError(append_request_id("claude CLI returned empty stdout", request_id))
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise ProviderError(
                append_request_id(f"claude CLI emitted non-JSON: {text[:200]}", request_id)
            ) from exc


def _apply_cli_input_usage(sse: SSEBuilder, payload: dict[str, Any]) -> None:
    """Copy the CLI's reported input and prompt-cache counts onto ``sse``.

    ``claude --output-format json`` reports ``usage.input_tokens`` (the
    uncached part), ``cache_creation_input_tokens`` and
    ``cache_read_input_tokens``; the terminal ``message_delta`` then
    carries those counts instead of the caller's estimate.  A count that
    is missing or not an integer leaves the estimate in place.
    """
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return
    reported = usage.get("input_tokens")
    if isinstance(reported, int):
        sse.input_tokens = reported
    cache_write = usage.get("cache_creation_input_tokens")
    if isinstance(cache_write, int):
        sse.cache_write_tokens = cache_write
    cache_read = usage.get("cache_read_input_tokens")
    if isinstance(cache_read, int):
        sse.cache_read_tokens = cache_read
