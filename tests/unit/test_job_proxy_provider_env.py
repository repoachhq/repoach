"""SP-CI-PROVIDER-KEYS-PROXY-ONLY AC3-AC5, AC9, AC13, AC16, AC17:
JOB_PROXY_PROVIDER_ENV scopes the provider keys to the spawned proxy child,
which also survives a hangup.

The fake proxy package dumps the REPOACH_* entries of its own environment to
a file, so the test can assert exactly which process received the keys from
the dedicated env file.
"""

from __future__ import annotations

import os
import shlex
import signal
import subprocess
import time
import urllib.request
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from tests.job_proxy_fakes import HELPER, ROOT, helper_env

SENTINEL_KEY = "REPOACH_ANTHROPIC_API_KEY"
SENTINEL_VALUE = "sentinel-key-from-provider-env"
_PROVIDER_KEYS = (
    "REPOACH_NVIDIA_NIM_API_KEY",
    "REPOACH_OPENROUTER_API_KEY",
    "REPOACH_DEEPSEEK_API_KEY",
    "REPOACH_KIMI_API_KEY",
    "REPOACH_GROQ_API_KEY",
    "REPOACH_CEREBRAS_API_KEY",
    "REPOACH_ANTHROPIC_API_KEY",
)
_DUMP_PROXY_MAIN = r"""
import http.server
import json
import os

dump = os.environ.get("JOB_PROXY_TEST_ENV_DUMP")
if dump:
    with open(dump, "w", encoding="utf-8") as fh:
        for name, value in sorted(os.environ.items()):
            if name.startswith("REPOACH_"):
                fh.write(name + "=" + value + "\n")

port = int(os.environ["REPOACH_PROXY_PORT"])
host = os.environ.get("REPOACH_PROXY_HOST", "127.0.0.1")


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"status": "healthy"}).encode())

    def log_message(self, *args):
        return


http.server.HTTPServer((host, port), Handler).serve_forever()
"""

Start = Callable[[dict[str, str]], subprocess.CompletedProcess[str]]


def _run_helper(command: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(HELPER), command],
        env=env,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


@pytest.fixture
def start() -> Iterator[Start]:
    """Run ``job_proxy.sh start`` and always ``stop`` what it started."""
    started: list[dict[str, str]] = []

    def _start(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        started.append(env)
        return _run_helper("start", env)

    yield _start
    for env in started:
        _run_helper("stop", env)


def _env(tmp_path: Path, name: str) -> dict[str, str]:
    """Helper env running the dump proxy, with no provider key inherited."""
    pkg = tmp_path / "shadow_src" / "repoach" / "llm_proxy"
    pkg.mkdir(parents=True)
    (pkg.parent / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__main__.py").write_text(_DUMP_PROXY_MAIN, encoding="utf-8")
    env = helper_env(tmp_path, name, "token", pythonpath=str(pkg.parent.parent))
    env["JOB_PROXY_TEST_ENV_DUMP"] = str(tmp_path / "child_env.txt")
    env.pop("JOB_PROXY_PROVIDER_ENV", None)
    for key in _PROVIDER_KEYS:
        env.pop(key, None)
    return env


def _read_env_dump(env: dict[str, str]) -> dict[str, str]:
    lines = Path(env["JOB_PROXY_TEST_ENV_DUMP"]).read_text(encoding="utf-8").splitlines()
    return dict(line.split("=", 1) for line in lines if "=" in line)


def _keys_file(tmp_path: Path, content: str) -> str:
    keys = tmp_path / "provider.env"
    keys.write_text(content, encoding="utf-8")
    return str(keys)


def test_start_injects_provider_env_into_the_proxy_child(tmp_path: Path, start: Start) -> None:
    """With JOB_PROXY_PROVIDER_ENV set, the proxy child gets the keys from the file."""
    env = _env(tmp_path, "with_keys")
    env["JOB_PROXY_PROVIDER_ENV"] = _keys_file(tmp_path, f"{SENTINEL_KEY}={SENTINEL_VALUE}\n")

    result = start(env)
    assert result.returncode == 0, result.stderr
    assert SENTINEL_VALUE not in result.stdout
    assert SENTINEL_VALUE not in result.stderr

    child_env = _read_env_dump(env)
    assert child_env.get(SENTINEL_KEY) == SENTINEL_VALUE, (
        f"Expected {SENTINEL_KEY}={SENTINEL_VALUE!r} in child env, got {child_env.get(SENTINEL_KEY)!r}"
    )


def test_start_without_provider_env_ignores_the_file(tmp_path: Path, start: Start) -> None:
    """Without JOB_PROXY_PROVIDER_ENV, the proxy child does not read the file."""
    _keys_file(tmp_path, f"{SENTINEL_KEY}={SENTINEL_VALUE}\n")
    env = _env(tmp_path, "without_keys")

    result = start(env)
    assert result.returncode == 0, result.stderr

    child_env = _read_env_dump(env)
    assert "REPOACH_PROXY_PORT" in child_env
    assert SENTINEL_KEY not in child_env, (
        f"Expected {SENTINEL_KEY!r} NOT in child env (file should be ignored), but found {child_env.get(SENTINEL_KEY)!r}"
    )


def test_start_without_provider_env_inherits_caller_keys(tmp_path: Path, start: Start) -> None:
    """AC13 (G3): without JOB_PROXY_PROVIDER_ENV the child inherits the caller's keys."""
    env = _env(tmp_path, "inherit")
    env[SENTINEL_KEY] = SENTINEL_VALUE

    result = start(env)
    assert result.returncode == 0, result.stderr

    assert _read_env_dump(env).get(SENTINEL_KEY) == SENTINEL_VALUE


def test_started_proxy_survives_sighup(tmp_path: Path, start: Start) -> None:
    """``start`` spawns the proxy with SIGHUP ignored, so a hangup does not end it.

    The test process restores the default disposition first: an inherited
    "ignore" would let the proxy survive whatever the helper does.
    """
    env = _env(tmp_path, "hangup")
    previous = signal.signal(signal.SIGHUP, signal.SIG_DFL)
    try:
        result = start(env)
    finally:
        signal.signal(signal.SIGHUP, previous)
    assert result.returncode == 0, result.stderr
    pid = int((tmp_path / "hangup" / "llm_proxy.pid").read_text(encoding="utf-8"))
    base_url = dict(line.split("=", 1) for line in result.stdout.splitlines())[
        "REPOACH_LLM_PROXY_BASE_URL"
    ]

    os.kill(pid, signal.SIGHUP)
    time.sleep(1)

    with urllib.request.urlopen(f"{base_url}/health", timeout=5) as response:
        assert response.status == 200


def test_start_provider_env_skips_blank_and_comment_lines(tmp_path: Path, start: Start) -> None:
    """AC9: comments and blank lines are skipped, values are exported as-is."""
    value = "head=tail with  spaces=="
    env = _env(tmp_path, "parser")
    env["JOB_PROXY_PROVIDER_ENV"] = _keys_file(
        tmp_path, f"# REPOACH_GROQ_API_KEY=commented-out\n\n{SENTINEL_KEY}={value}"
    )

    result = start(env)
    assert result.returncode == 0, result.stderr

    child_env = _read_env_dump(env)
    assert child_env.get(SENTINEL_KEY) == value
    assert "REPOACH_GROQ_API_KEY" not in child_env


def test_start_provider_env_exports_an_empty_value_as_a_blank_key(
    tmp_path: Path, start: Start
) -> None:
    """AC16: an unset secret lands as ``KEY=`` and reaches the child set to ""."""
    env = _env(tmp_path, "blank")
    env["JOB_PROXY_PROVIDER_ENV"] = _keys_file(tmp_path, f"{SENTINEL_KEY}=\n")

    result = start(env)
    assert result.returncode == 0, result.stderr

    assert _read_env_dump(env).get(SENTINEL_KEY) == ""


@pytest.mark.parametrize(
    "malformed",
    [
        f"BAD NAME={SENTINEL_VALUE}",
        SENTINEL_VALUE,
        f"={SENTINEL_VALUE}",
        f"CLÉ={SENTINEL_VALUE}",
        "sentinel_key_without_equals",
    ],
    ids=["space-in-name", "bare-value", "empty-name", "non-ascii-name", "identifier-no-equals"],
)
def test_start_provider_env_with_malformed_line_fails_closed(
    tmp_path: Path, start: Start, malformed: str
) -> None:
    """AC17: a malformed line stops the spawn and only its number is reported."""
    env = _env(tmp_path, "malformed")
    env["LC_ALL"] = "C.UTF-8"
    env["JOB_PROXY_PROVIDER_ENV"] = _keys_file(tmp_path, f"# keys\n{malformed}\n")
    secret = malformed.rpartition("=")[2]

    result = start(env)
    log = (tmp_path / "malformed" / "llm_proxy.log").read_text(encoding="utf-8")

    assert result.returncode == 1, result.stderr
    assert not Path(env["JOB_PROXY_TEST_ENV_DUMP"]).exists()
    for output in (result.stdout, result.stderr, log):
        assert secret not in output
    assert "line 2 is not KEY=VALUE" in log
    assert "line 2 is not KEY=VALUE" in result.stderr


@pytest.mark.parametrize("line", ["   ", "\t", "\r"], ids=["spaces", "tab", "carriage-return"])
def test_start_provider_env_rejects_whitespace_only_line(
    tmp_path: Path, start: Start, line: str
) -> None:
    """AC17: a whitespace-only line is not blank, it is malformed and stops the spawn."""
    env = _env(tmp_path, "whitespace")
    env["JOB_PROXY_PROVIDER_ENV"] = _keys_file(tmp_path, f"# keys\n{SENTINEL_KEY}=ok\n{line}\n")

    result = start(env)
    log = (tmp_path / "whitespace" / "llm_proxy.log").read_text(encoding="utf-8")

    assert result.returncode == 1, result.stderr
    assert not Path(env["JOB_PROXY_TEST_ENV_DUMP"]).exists()
    assert "line 3 is not KEY=VALUE" in log
    assert "line 3 is not KEY=VALUE" in result.stderr


def test_start_with_unreadable_provider_env_fails_closed(tmp_path: Path, start: Start) -> None:
    """JOB_PROXY_PROVIDER_ENV set but file missing/unreadable → exit 1, nothing spawned."""
    env = _env(tmp_path, "fail_closed")
    env["JOB_PROXY_PROVIDER_ENV"] = str(tmp_path / "missing.env")

    result = start(env)
    assert result.returncode == 1
    assert "JOB_PROXY_PROVIDER_ENV" in result.stderr
    assert "is set but not a readable file" in result.stderr

    assert not (tmp_path / "fail_closed" / "llm_proxy.pid").exists()
    assert not Path(env["JOB_PROXY_TEST_ENV_DUMP"]).exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode 000 file anyway")
def test_start_with_unreadable_regular_provider_env_fails_closed(
    tmp_path: Path, start: Start
) -> None:
    """AC5: a regular file without read permission → exit 1, nothing spawned."""
    env = _env(tmp_path, "mode_000")
    keys = Path(_keys_file(tmp_path, f"{SENTINEL_KEY}={SENTINEL_VALUE}\n"))
    keys.chmod(0o000)
    env["JOB_PROXY_PROVIDER_ENV"] = str(keys)

    result = start(env)

    assert result.returncode == 1, result.stderr
    assert not (tmp_path / "mode_000" / "llm_proxy.pid").exists()
    assert not Path(env["JOB_PROXY_TEST_ENV_DUMP"]).exists()


def test_start_with_directory_provider_env_fails_closed(tmp_path: Path, start: Start) -> None:
    """AC5: a directory is readable but not a keys file → exit 1, no proxy runs."""
    env = _env(tmp_path, "directory")
    keys_dir = tmp_path / "keys.d"
    keys_dir.mkdir()
    env["JOB_PROXY_PROVIDER_ENV"] = str(keys_dir)

    result = start(env)

    assert result.returncode == 1, result.stderr
    assert "not a readable file" in result.stderr
    assert not Path(env["JOB_PROXY_TEST_ENV_DUMP"]).exists()


def test_start_fails_closed_when_keys_file_is_swapped_after_check(
    tmp_path: Path, start: Start
) -> None:
    """AC5: a directory swapped in after ``start``'s check is caught by the loader.

    The ``PYTHON`` wrapper replaces the keys file on its first call, the port
    selection, which runs after the guard and before the spawn.
    """
    env = _env(tmp_path, "swapped")
    keys = _keys_file(tmp_path, f"{SENTINEL_KEY}={SENTINEL_VALUE}\n")
    wrapper = tmp_path / "python_swapping_keys"
    wrapper.write_text(
        "#!/usr/bin/env bash\n"
        'if [ -f "$JOB_PROXY_PROVIDER_ENV" ]; then\n'
        '    rm "$JOB_PROXY_PROVIDER_ENV" && mkdir "$JOB_PROXY_PROVIDER_ENV"\n'
        "fi\n"
        f'exec {shlex.quote(env["PYTHON"])} "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o700)
    env["PYTHON"] = str(wrapper)
    env["JOB_PROXY_PROVIDER_ENV"] = keys

    result = start(env)
    log = (tmp_path / "swapped" / "llm_proxy.log").read_text(encoding="utf-8")

    assert Path(keys).is_dir()
    assert result.returncode == 1, result.stderr
    assert not Path(env["JOB_PROXY_TEST_ENV_DUMP"]).exists()
    assert "provider env file is not a readable file" in log
