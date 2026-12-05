"""The helpers the CLI subprocess providers share, pinned one by one.

They moved out of ``claude_code/client.py`` unchanged; every expectation
here is the one the former private helpers already had. The teardown
tests spawn real child processes and read the real process table.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import time
from types import SimpleNamespace
from typing import Any

import pytest
from loguru import logger

from repoach.llm_proxy.providers import cli_common
from repoach.llm_proxy.providers.cli_common import (
    CLI_ERROR_TEXT_MAX_CHARS,
    CLI_OUTPUT_CAP_ERROR,
    SUBPROCESS_KILL_GRACE_S,
    content_text,
    extract_system_prompt,
    extract_tool_meta,
    kill_subprocess_on_exit,
    resolve_output_tokens,
    role_of,
    send_signal,
    thinking_disabled,
)

_IGNORE_TERM_SOURCE = (
    "import signal, time\n"
    "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
    "print('ready', flush=True)\n"
    "time.sleep(60)\n"
)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError as exc:
        logger.debug("pid {} liveness probe raised {}", pid, exc)
        return False
    return True


async def _spawn(source: str, *, group: bool) -> asyncio.subprocess.Process:
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        source,
        stdout=asyncio.subprocess.PIPE,
        start_new_session=group,
    )
    assert proc.stdout is not None
    await proc.stdout.readline()
    return proc


def test_constants_keep_their_values() -> None:
    assert CLI_OUTPUT_CAP_ERROR == "max_output_tokens"
    assert CLI_ERROR_TEXT_MAX_CHARS == 2000
    assert SUBPROCESS_KILL_GRACE_S == 2.0


@pytest.mark.parametrize(
    ("thinking", "expected"),
    [
        ({"type": "disabled"}, True),
        ({"enabled": False}, True),
        ({"type": "enabled", "budget_tokens": 10}, False),
        ({"enabled": True}, False),
        (SimpleNamespace(type="disabled"), True),
        (SimpleNamespace(enabled=False), True),
        (SimpleNamespace(type="enabled"), False),
        (None, False),
    ],
)
def test_thinking_disabled(thinking: Any, expected: bool) -> None:
    assert thinking_disabled(SimpleNamespace(thinking=thinking)) is expected


def test_thinking_disabled_without_the_field() -> None:
    assert thinking_disabled(SimpleNamespace()) is False


def test_extract_system_prompt_shapes() -> None:
    assert extract_system_prompt(SimpleNamespace()) == ""
    assert extract_system_prompt(SimpleNamespace(system=None)) == ""
    assert extract_system_prompt(SimpleNamespace(system="plain")) == "plain"
    blocks = [
        "a",
        {"type": "text", "text": "b"},
        {"content": "c"},
        SimpleNamespace(text="d"),
        {"text": 3},
    ]
    assert extract_system_prompt(SimpleNamespace(system=blocks)) == "a\n\nb\n\nc\n\nd"
    assert extract_system_prompt(SimpleNamespace(system=42)) == "42"


def test_role_of_dict_object_and_default() -> None:
    assert role_of({"role": "assistant"}) == "assistant"
    assert role_of({"content": "x"}) == "user"
    assert role_of(SimpleNamespace(role="assistant")) == "assistant"
    assert role_of(SimpleNamespace()) == "user"


def test_content_text_string_none_and_other() -> None:
    assert content_text({"content": "hi"}) == "hi"
    assert content_text({"content": None}) == ""
    assert content_text(SimpleNamespace(content=None)) == ""
    assert content_text({"content": 7}) == "7"


def test_content_text_dict_blocks() -> None:
    message = {
        "content": [
            "raw",
            {"type": "text", "text": "said"},
            {"type": "tool_use", "name": "read_file", "input": {"path": "a.py"}},
            {
                "type": "tool_result",
                "content": [{"type": "text", "text": "line1"}, "line2"],
            },
            {"type": "tool_result", "content": "flat"},
            {"type": "other", "text": "fallback"},
            {"type": "image"},
        ]
    }
    assert content_text(message) == "\n".join(
        [
            "raw",
            "said",
            '<tool_use>{"name": "read_file", "args": {"path": "a.py"}}</tool_use>',
            "<tool_result>line1line2</tool_result>",
            "<tool_result>flat</tool_result>",
            "fallback",
        ]
    )


def test_content_text_object_blocks() -> None:
    message = SimpleNamespace(
        content=[
            SimpleNamespace(type="text", text="said"),
            SimpleNamespace(type="tool_use", name="grep", input={"q": "x"}),
            SimpleNamespace(type="tool_result", content="out"),
            SimpleNamespace(type="thinking"),
        ]
    )
    assert content_text(message) == "\n".join(
        [
            "said",
            '<tool_use>{"name": "grep", "args": {"q": "x"}}</tool_use>',
            "<tool_result>out</tool_result>",
        ]
    )


def test_content_text_tool_use_is_valid_json() -> None:
    text = content_text({"content": [{"type": "tool_use", "name": "n", "input": {"k": 1}}]})
    body = text.removeprefix("<tool_use>").removesuffix("</tool_use>")
    assert json.loads(body) == {"name": "n", "args": {"k": 1}}


def test_extract_tool_meta_openai_form() -> None:
    tool = {
        "type": "function",
        "function": {"name": "f", "description": "d", "parameters": {"type": "object"}},
    }
    assert extract_tool_meta(tool) == ("f", "d", {"type": "object"})
    assert extract_tool_meta({"function": {"name": "g", "parameters": "no"}}) == ("g", "", None)


def test_extract_tool_meta_anthropic_form() -> None:
    tool = {"name": "n", "description": "d", "input_schema": {"type": "object"}}
    assert extract_tool_meta(tool) == ("n", "d", {"type": "object"})
    assert extract_tool_meta({"name": "n", "input_schema": []}) == ("n", "", None)


def test_extract_tool_meta_objects() -> None:
    plain = SimpleNamespace(name="n", description="d", input_schema={"a": 1})
    assert extract_tool_meta(plain) == ("n", "d", {"a": 1})
    nested = SimpleNamespace(
        function=SimpleNamespace(name="f", description="d", parameters={"b": 2})
    )
    assert extract_tool_meta(nested) == ("f", "d", {"b": 2})


def test_resolve_output_tokens_prefers_the_cli_report() -> None:
    assert resolve_output_tokens({"usage": {"output_tokens": 42}}, 4000) == 42


def test_resolve_output_tokens_estimates_from_characters() -> None:
    assert resolve_output_tokens({}, 4) == 1
    assert resolve_output_tokens({}, 5) == 2
    assert resolve_output_tokens({"usage": {"output_tokens": 0}}, 400) == 100
    assert resolve_output_tokens({"usage": {"output_tokens": "9"}}, 8) == 2
    assert resolve_output_tokens({"usage": []}, 8) == 2


def test_resolve_output_tokens_is_never_zero() -> None:
    assert resolve_output_tokens({}, 0) == 1
    assert resolve_output_tokens({"usage": {"output_tokens": 0}}, 0) == 1


def test_send_signal_group_reaches_the_whole_group() -> None:
    async def run() -> tuple[bool, bool]:
        proc = await _spawn(_IGNORE_TERM_SOURCE, group=True)
        send_signal(proc, signal.SIGKILL, group=True)
        await proc.wait()
        return proc.returncode == -signal.SIGKILL, _alive(proc.pid)

    killed, alive = asyncio.run(run())
    assert killed is True
    assert alive is False


def test_send_signal_single_process_terminates_then_kills() -> None:
    async def run() -> tuple[int | None, int | None]:
        term = await _spawn(
            "import time\nprint('ready', flush=True)\ntime.sleep(60)\n", group=False
        )
        send_signal(term, signal.SIGTERM, group=False)
        await term.wait()
        kill = await _spawn(_IGNORE_TERM_SOURCE, group=False)
        send_signal(kill, signal.SIGKILL, group=False)
        await kill.wait()
        return term.returncode, kill.returncode

    term_code, kill_code = asyncio.run(run())
    assert term_code == -signal.SIGTERM
    assert kill_code == -signal.SIGKILL


def test_kill_subprocess_on_exit_is_a_noop_for_an_exited_child() -> None:
    async def run() -> int | None:
        proc = await asyncio.create_subprocess_exec(sys.executable, "-c", "pass")
        await proc.wait()
        await kill_subprocess_on_exit(proc, "req_x", log_prefix="X")
        return proc.returncode

    assert asyncio.run(run()) == 0


def test_kill_subprocess_on_exit_terminates_a_cooperative_child() -> None:
    async def run() -> tuple[float, int | None]:
        proc = await _spawn("import time\nprint('ready', flush=True)\ntime.sleep(60)\n", group=True)
        started = time.monotonic()
        await kill_subprocess_on_exit(proc, "req_x", log_prefix="X", group=True)
        return time.monotonic() - started, proc.returncode

    elapsed, code = asyncio.run(run())
    assert code == -signal.SIGTERM
    assert elapsed < SUBPROCESS_KILL_GRACE_S


def test_kill_subprocess_on_exit_escalates_to_sigkill(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_common, "SUBPROCESS_KILL_GRACE_S", 0.3)

    async def run() -> tuple[int | None, bool]:
        proc = await _spawn(_IGNORE_TERM_SOURCE, group=True)
        await kill_subprocess_on_exit(proc, "req_x", log_prefix="X", group=True)
        return proc.returncode, _alive(proc.pid)

    code, alive = asyncio.run(run())
    assert code == -signal.SIGKILL
    assert alive is False


def test_kill_subprocess_on_exit_builds_tags_from_the_given_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli_common, "SUBPROCESS_KILL_GRACE_S", 0.3)
    messages: list[str] = []
    sink_id = logger.add(lambda message: messages.append(message.record["message"]), level="DEBUG")

    async def run() -> None:
        proc = await _spawn(_IGNORE_TERM_SOURCE, group=True)
        await kill_subprocess_on_exit(proc, "req_x", log_prefix="OTHER_CLI", group=True)

    try:
        asyncio.run(run())
    finally:
        logger.remove(sink_id)
    assert any(m.startswith("OTHER_CLI_SUBPROCESS_KILL_ESCALATE:req_x") for m in messages)
    assert not any("CLAUDE_CODE" in m for m in messages)


def test_claude_code_stream_teardown_passes_the_claude_code_log_prefix() -> None:
    from unittest.mock import AsyncMock, patch

    from repoach.llm_proxy.providers.base import ProviderConfig
    from repoach.llm_proxy.providers.claude_code import client

    class _CompletedProcess:
        returncode = 0
        pid = 999999

        async def communicate(self, input: bytes | None = None) -> tuple[bytes, bytes]:
            return json.dumps({"result": "ok", "usage": {"output_tokens": 1}}).encode(), b""

        async def wait(self) -> int:
            return self.returncode

    async def fake_exec(*args: Any, **kwargs: Any) -> _CompletedProcess:
        return _CompletedProcess()

    request = SimpleNamespace(
        model="claude-sonnet-4-6",
        system=None,
        messages=[{"role": "user", "content": "hello"}],
        tools=None,
    )
    provider = client.ClaudeCodeProvider(ProviderConfig(api_key="unused"), cli_path="claude-stub")
    teardown = AsyncMock()

    async def run() -> None:
        with (
            patch.object(client, "kill_subprocess_on_exit", teardown),
            patch.object(client.asyncio, "create_subprocess_exec", side_effect=fake_exec),
        ):
            async for _ in provider.stream_response(request):
                pass

    asyncio.run(run())

    teardown.assert_awaited_once()
    assert teardown.await_args.kwargs["log_prefix"] == "CLAUDE_CODE"
