"""SP-CI-PROVIDER-KEYS-PROXY-ONLY AC3-AC5: JOB_PROXY_PROVIDER_ENV scopes the
provider keys to the spawned proxy child.

The fake proxy package dumps the REPOACH_* entries of its own environment to
a file, so the test can assert exactly which process received the keys from
the dedicated env file.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from tests.job_proxy_fakes import HELPER, ROOT, helper_env

SENTINEL_KEY = "REPOACH_ANTHROPIC_API_KEY"
SENTINEL_VALUE = "sentinel-key-from-provider-env"


def _write_dump_proxy_main(path: Path) -> None:
    # The f.write line in the generated source must contain literal
    # backslash-n so that when the fake proxy runs, it writes actual newlines.
    # Use a raw string for that line WITHOUT trailing newline in the raw string.
    line_fh_write = r"                fh.write(name + '=' + value + '\n')"
    content = (
        ""
        "import http.server\n"
        "import json\n"
        "import os\n"
        "\n"
        "dump = os.environ.get('JOB_PROXY_TEST_ENV_DUMP')\n"
        "if dump:\n"
        "    with open(dump, 'w', encoding='utf-8') as fh:\n"
        "        for name, value in sorted(os.environ.items()):\n"
        "            if name.startswith('REPOACH_') or name == 'JOB_PROXY_TEST_ENV_DUMP':\n"
        + line_fh_write
        + "\n"
        "\n"
        "port = int(os.environ['REPOACH_PROXY_PORT'])\n"
        "host = os.environ.get('REPOACH_PROXY_HOST', '127.0.0.1')\n"
        "\n"
        "class Handler(http.server.BaseHTTPRequestHandler):\n"
        "    def do_GET(self):\n"
        "        self.send_response(200)\n"
        "        self.send_header('Content-Type', 'application/json')\n"
        "        self.end_headers()\n"
        "        self.wfile.write(json.dumps({'status': 'healthy'}).encode())\n"
        "\n"
        "    def log_message(self, *args):\n"
        "        return\n"
        "\n"
        "http.server.HTTPServer((host, port), Handler).serve_forever()\n"
    )
    path.write_text(content, encoding="utf-8")


def _write_dump_proxy(tmp_path: Path) -> Path:
    pkg = tmp_path / "shadow_src" / "repoach" / "llm_proxy"
    pkg.mkdir(parents=True)
    (pkg.parent / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    _write_dump_proxy_main(pkg / "__main__.py")
    return pkg.parent.parent


def _start(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(HELPER), "start"],
        env=env,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


def _read_env_dump(dump_path: Path) -> dict[str, str]:
    env = {}
    if dump_path.exists():
        for line in dump_path.read_text(encoding="utf-8").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                env[k] = v.rstrip("\n")
    return env


def test_start_injects_provider_env_into_the_proxy_child(tmp_path: Path) -> None:
    """With JOB_PROXY_PROVIDER_ENV set, the proxy child gets the keys from the file."""
    keys = tmp_path / "provider.env"
    keys.write_text(f"{SENTINEL_KEY}={SENTINEL_VALUE}\n", encoding="utf-8")
    dump = tmp_path / "child_env.txt"

    env = helper_env(tmp_path, "with_keys", "token", pythonpath=str(_write_dump_proxy(tmp_path)))
    env["JOB_PROXY_PROVIDER_ENV"] = str(keys)
    env["JOB_PROXY_TEST_ENV_DUMP"] = str(dump)
    # Ensure no provider keys in the parent env
    for name in (
        "REPOACH_NVIDIA_NIM_API_KEY",
        "REPOACH_OPENROUTER_API_KEY",
        "REPOACH_DEEPSEEK_API_KEY",
        "REPOACH_KIMI_API_KEY",
        "REPOACH_GROQ_API_KEY",
        "REPOACH_CEREBRAS_API_KEY",
        "REPOACH_ANTHROPIC_API_KEY",
    ):
        env.pop(name, None)

    result = _start(env)
    assert result.returncode == 0, result.stderr

    child_env = _read_env_dump(dump)
    assert child_env.get(SENTINEL_KEY) == SENTINEL_VALUE, (
        f"Expected {SENTINEL_KEY}={SENTINEL_VALUE!r} in child env, got {child_env.get(SENTINEL_KEY)!r}"
    )

    # Cleanup
    stop_env = dict(env)
    stop_env["JOB_PROXY_DIR"] = str(tmp_path / "with_keys")
    subprocess.run(
        ["bash", str(HELPER), "stop"], env=stop_env, cwd=ROOT, check=False, capture_output=True
    )


def test_start_without_provider_env_ignores_the_file(tmp_path: Path) -> None:
    """Without JOB_PROXY_PROVIDER_ENV, the proxy child does not read the file."""
    keys = tmp_path / "provider.env"
    keys.write_text(f"{SENTINEL_KEY}={SENTINEL_VALUE}\n", encoding="utf-8")
    dump = tmp_path / "child_env.txt"

    env = helper_env(tmp_path, "without_keys", "token", pythonpath=str(_write_dump_proxy(tmp_path)))
    # No JOB_PROXY_PROVIDER_ENV set
    env["JOB_PROXY_TEST_ENV_DUMP"] = str(dump)
    for name in (
        "REPOACH_NVIDIA_NIM_API_KEY",
        "REPOACH_OPENROUTER_API_KEY",
        "REPOACH_DEEPSEEK_API_KEY",
        "REPOACH_KIMI_API_KEY",
        "REPOACH_GROQ_API_KEY",
        "REPOACH_CEREBRAS_API_KEY",
        "REPOACH_ANTHROPIC_API_KEY",
    ):
        env.pop(name, None)

    result = _start(env)
    assert result.returncode == 0, result.stderr

    child_env = _read_env_dump(dump)
    assert SENTINEL_KEY not in child_env, (
        f"Expected {SENTINEL_KEY!r} NOT in child env (file should be ignored), but found {child_env.get(SENTINEL_KEY)!r}"
    )

    stop_env = dict(env)
    stop_env["JOB_PROXY_DIR"] = str(tmp_path / "without_keys")
    subprocess.run(
        ["bash", str(HELPER), "stop"], env=stop_env, cwd=ROOT, check=False, capture_output=True
    )


def test_start_with_unreadable_provider_env_fails_closed(tmp_path: Path) -> None:
    """JOB_PROXY_PROVIDER_ENV set but file missing/unreadable → exit 1, nothing spawned."""
    env = helper_env(tmp_path, "fail_closed", "token", pythonpath=str(_write_dump_proxy(tmp_path)))
    env["JOB_PROXY_PROVIDER_ENV"] = str(tmp_path / "missing.env")

    result = _start(env)
    assert result.returncode == 1
    assert "JOB_PROXY_PROVIDER_ENV" in result.stderr
    assert "not readable" in result.stderr or "is set but not readable" in result.stderr

    # No pid file should have been created
    assert not (tmp_path / "fail_closed" / "llm_proxy.pid").exists()
