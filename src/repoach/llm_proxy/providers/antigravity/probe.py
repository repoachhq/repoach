"""Synchronous ``agy --version`` probe for preflight checks (SP-DIRECT-ANTIGRAVITY-ROUTE).

The transport probes the version asynchronously inside a turn. Preflight
callers (``repoach doctor``, the direct route's readiness check) have no event
loop, so they use this synchronous probe instead. It runs the binary in its
own session so a timeout kills every process the CLI forked, with a
credential-free environment and in a private temporary directory.
"""

from __future__ import annotations

import re
import signal
import subprocess
import tempfile

from loguru import logger

from repoach.llm_proxy.providers.antigravity.measure import clip_agy_text
from repoach.llm_proxy.providers.cli_common import send_signal
from repoach.llm_proxy.providers.exceptions import ProviderError

KILL_DRAIN_TIMEOUT_S = 5.0
"""Seconds the probe waits for the output pipes to close after the group kill."""


def run_in_own_session(
    argv: list[str], *, env: dict[str, str], cwd: str, timeout_s: float
) -> subprocess.CompletedProcess[str]:
    """Run ``argv`` as a session leader and kill its whole process group on timeout.

    ``subprocess.run`` kills only the direct child when the timeout fires, so
    a helper the CLI forked would outlive the probe. The child is started
    with ``start_new_session=True`` and, on :class:`subprocess.TimeoutExpired`,
    its group is sent SIGKILL through the transport's own
    :func:`~repoach.llm_proxy.providers.cli_common.send_signal` before the
    timeout is re-raised.

    A helper that called ``setsid()`` itself is outside that group and is not
    killed; if it keeps the output pipes open, the post-kill drain is bounded
    by :data:`KILL_DRAIN_TIMEOUT_S`, after which the pipes are closed and the
    original timeout is raised, so a hostile ``agy`` cannot block the
    preflight.

    Args:
        argv: The command and its arguments.
        env: The complete environment the child receives.
        cwd: The child's working directory.
        timeout_s: Seconds the command may run before its group is killed.

    Returns:
        The finished process, with its exit code and decoded stdout/stderr.

    Raises:
        OSError: The command could not start.
        subprocess.TimeoutExpired: The command outlived ``timeout_s``.
    """
    with subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        cwd=cwd,
        start_new_session=True,
    ) as proc:
        try:
            stdout, stderr = proc.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired as timeout:
            try:
                send_signal(proc, signal.SIGKILL, group=True)
            except ProcessLookupError as exc:
                logger.debug("agy_probe_kill_raced pid={} error={}", proc.pid, exc)
            try:
                proc.communicate(timeout=KILL_DRAIN_TIMEOUT_S)
            except subprocess.TimeoutExpired as drain:
                logger.warning(
                    "agy_probe_drain_abandoned pid={} after_s={} error={}",
                    proc.pid,
                    KILL_DRAIN_TIMEOUT_S,
                    drain,
                )
                for pipe in (proc.stdout, proc.stderr):
                    if pipe is not None:
                        pipe.close()
            raise timeout
        return subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)


def run_agy_version_probe(cli: str, *, timeout_s: float) -> subprocess.CompletedProcess[str]:
    from repoach.llm_proxy.providers.antigravity.client import AGY_KEPT_ENV, scrub_antigravity_env

    """Run ``<cli> --version`` and return the finished process, judging nothing.

    The environment is :func:`scrub_antigravity_env` minus ``AGY_KEPT_ENV``
    (``--version`` authenticates nothing, so the probe holds no
    ``GEMINI_API_KEY``). The working directory is a fresh private directory
    (``mkdtemp``, mode 0700, removed afterwards), never the caller's cwd: a
    checkout's ``.agents`` or ``.git`` customizations must not load next to
    credentials (``SP-PROVIDER-ANTIGRAVITY-CLI`` G13). The exit code and the
    floor are the caller's to check
    (:func:`~repoach.llm_proxy.providers.antigravity.agy_version_problem`).

    Args:
        cli: Path of the ``agy`` executable to probe.
        timeout_s: Seconds the probe may run before its group is killed.

    Returns:
        The finished ``<cli> --version`` process, exit code unchecked.

    Raises:
        OSError: The command could not start.
        subprocess.TimeoutExpired: The command outlived ``timeout_s``; its
            whole process group was killed first.
    """
    probe_env = {
        name: value for name, value in scrub_antigravity_env().items() if name not in AGY_KEPT_ENV
    }
    with tempfile.TemporaryDirectory(prefix="repoach-agy-probe-") as probe_dir:
        return run_in_own_session(
            [cli, "--version"], env=probe_env, cwd=probe_dir, timeout_s=timeout_s
        )


AGY_MIN_VERSION: tuple[int, int, int] = (1, 5, 8)
"""Oldest ``agy`` honouring ``mcp(...)`` deny rules for eager MCP tools (F10)."""

AGY_VERSION_PROBE_TIMEOUT_S = 15.0
"""Seconds ``agy --version`` gets before the provider refuses it."""

_VERSION_RE = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")

_VERSION_TEXT_MAX_CHARS = 200
"""Cap of the unreadable ``--version`` output quoted in the refusal."""


class AgyVersionError(ProviderError):
    """``agy --version`` failed, timed out, printed no ``X.Y.Z``, or is below the floor."""


def parse_agy_version(text: str) -> tuple[int, int, int] | None:
    """Return the ``(X, Y, Z)`` of ``agy --version`` output, or None."""
    lines = text.strip().splitlines()
    if not lines:
        return None
    match = _VERSION_RE.fullmatch(lines[0].strip())
    if match is None:
        return None
    major, minor, patch = (int(part) for part in match.groups())
    return major, minor, patch


def agy_version_problem(output: str) -> str | None:
    """Return why ``agy --version`` output is unusable, or None when it is accepted."""
    version = parse_agy_version(output)
    if version is None:
        shown = clip_agy_text(output.strip(), _VERSION_TEXT_MAX_CHARS)
        return f"agy --version printed no X.Y.Z: {shown!r}"
    if version < AGY_MIN_VERSION:
        floor = ".".join(str(part) for part in AGY_MIN_VERSION)
        found = ".".join(str(part) for part in version)
        return f"agy {found} is below the supported floor {floor}"
    return None
