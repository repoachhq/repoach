"""Per-turn workdir isolation for the ``agy`` provider (SP-PROVIDER-ANTIGRAVITY-CLI G9).

Each turn runs in a fresh directory inside a private 0700 directory of the
current user that no repository or ``.agents`` tree encloses, re-checked
just before the spawn.
"""

from __future__ import annotations

import os
import shutil
import stat
import tempfile
from pathlib import Path

from loguru import logger

from repoach.llm_proxy.providers.exceptions import ProviderError

AGY_TEXT_ONLY_AGENT = "repoach-text-only"
"""Name of the workspace agent every turn runs as (G6)."""

AGY_AGENT_MARKDOWN = f"""---
name: {AGY_TEXT_ONLY_AGENT}
description: Answers in text only, with no tool but finish.
tools: [finish]
---
Answer in plain text. You have no tool other than finish.
"""
"""The agent file written into each turn's workdir: its tool set is ``finish`` only (F5)."""

AGY_WORKDIR_MARKERS: tuple[str, ...] = (".git", ".agents", ".agent", "_agents", "_agent")
"""Entries that make ``agy`` load customizations from an ancestor of the cwd (F9)."""

AGY_WORKDIR_SUBPATH: tuple[str, ...] = ("repoach", "antigravity")
"""Path, under the XDG runtime or cache dir, of the private workdir parent (G9)."""


class AgyWorkdirError(ProviderError):
    """The per-turn workdir would sit inside a repository or an ``.agents`` tree."""


def _is_own_directory(path: Path, log_prefix: str) -> bool:
    """Return whether ``path`` is a directory (not a symlink) owned by the current user.

    A failed ``lstat`` is logged under ``log_prefix`` and counts as no.
    """
    try:
        info = path.lstat()
    except OSError as exc:
        logger.debug("{}_RUNTIME_DIR_UNUSABLE: {}: {}", log_prefix, path, exc)
        return False
    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()


def default_workdir_location(log_prefix: str) -> tuple[Path, tuple[str, ...]]:
    """Return the trusted root of the default workdir parent and the components below it.

    The root is ``$XDG_RUNTIME_DIR`` when that is set to an absolute
    directory the current user owns, and the components are
    :data:`AGY_WORKDIR_SUBPATH`. Otherwise the parent lives in the cache
    dir, ``$XDG_CACHE_HOME`` (when absolute) or ``~/.cache``: the root is
    ``$HOME`` when the cache dir lies under it, and the components run from
    there (``.cache`` included); a cache dir outside ``$HOME`` is its own
    root. The shared, world-writable system temp dir is never used: another
    local user could plant a ``.git`` or ``.agents`` entry in it
    (SP-PROVIDER-ANTIGRAVITY-CLI G9). Nothing is resolved here, so a
    symlink stays visible to :func:`ensure_private_chain`.

    Args:
        log_prefix: Prefix of the log tags emitted here, owned by the caller.
    """
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    if runtime and Path(runtime).is_absolute() and _is_own_directory(Path(runtime), log_prefix):
        return Path(runtime), AGY_WORKDIR_SUBPATH
    home = Path.home()
    cache_env = os.environ.get("XDG_CACHE_HOME", "")
    cache = Path(cache_env) if cache_env and Path(cache_env).is_absolute() else home / ".cache"
    if cache.is_relative_to(home):
        return home, (*cache.relative_to(home).parts, *AGY_WORKDIR_SUBPATH)
    return cache, AGY_WORKDIR_SUBPATH


def default_workdir_parent(log_prefix: str) -> Path:
    """Return the private directory per-turn workdirs are created in by default (G9).

    Args:
        log_prefix: Prefix of the log tags emitted while locating it.
    """
    root, components = default_workdir_location(log_prefix)
    return root.joinpath(*components)


def _check_chain_component(path: Path, info: os.stat_result) -> None:
    """Refuse a component of the default parent's path that another user could alter.

    Raises:
        AgyWorkdirError: ``path`` is a symlink or not a directory, is owned
            by another user, or is group- or world-writable.
    """
    if not stat.S_ISDIR(info.st_mode):
        raise AgyWorkdirError(f"agy workdir path component {path} is not a plain directory")
    if info.st_uid != os.getuid():
        raise AgyWorkdirError(
            f"agy workdir path component {path} is owned by uid {info.st_uid}, not {os.getuid()}"
        )
    mode = stat.S_IMODE(info.st_mode)
    if mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise AgyWorkdirError(
            f"agy workdir path component {path} is group- or world-writable (mode {mode:04o})"
        )


def _lstat_or_create(path: Path, log_prefix: str) -> os.stat_result:
    """Return ``lstat(path)``, creating ``path`` with mode 0700 first when it is missing."""
    try:
        return path.lstat()
    except FileNotFoundError as missing:
        logger.debug("{}_WORKDIR_COMPONENT_CREATE: {}: {}", log_prefix, path, missing)
    try:
        path.mkdir(mode=0o700)
    except FileExistsError as raced:
        logger.debug("{}_WORKDIR_COMPONENT_RACE: {}: {}", log_prefix, path, raced)
    return path.lstat()


def ensure_private_chain(root: Path, components: tuple[str, ...], log_prefix: str) -> Path:
    """Prove every directory from ``root`` down to the default parent is the user's own.

    Each path is checked with ``lstat`` (a symlink is never followed): the
    root must exist; a missing component below it is created with mode
    0700. Every one must be a plain directory owned by the current user and
    not group- or world-writable, so no other user can swap a component or
    plant a marker on the way down (G9, D10).

    Args:
        root: The trusted root (``$XDG_RUNTIME_DIR``, ``$HOME`` or the cache dir).
        components: The path components from ``root`` to the parent.
        log_prefix: Prefix of the log tags emitted while creating components.

    Returns:
        The unresolved parent, ``root`` joined with ``components``.

    Raises:
        AgyWorkdirError: A path holds ``..``, a check fails, or a component
            cannot be read or created.
    """
    if ".." in root.parts or ".." in components:
        raise AgyWorkdirError(f"agy workdir parent {root.joinpath(*components)} contains '..'")
    path = root
    try:
        _check_chain_component(path, path.lstat())
        for component in components:
            path = path / component
            _check_chain_component(path, _lstat_or_create(path, log_prefix))
    except OSError as exc:
        raise AgyWorkdirError(f"agy workdir path component {path} is unusable: {exc}") from exc
    return path


def ensure_private_directory(path: Path) -> Path:
    """Create ``path`` with mode 0700 when missing, then prove it is private.

    Args:
        path: The directory per-turn workdirs are created in.

    Returns:
        ``path`` resolved.

    Raises:
        AgyWorkdirError: It cannot be created, is a symlink or not a
            directory, is owned by another user, or its mode is not
            exactly 0700.
    """
    try:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = path.lstat()
    except OSError as exc:
        raise AgyWorkdirError(f"agy workdir parent {path} is unusable: {exc}") from exc
    if not stat.S_ISDIR(info.st_mode):
        raise AgyWorkdirError(f"agy workdir parent {path} is not a plain directory")
    if info.st_uid != os.getuid():
        raise AgyWorkdirError(
            f"agy workdir parent {path} is owned by uid {info.st_uid}, not {os.getuid()}"
        )
    mode = stat.S_IMODE(info.st_mode)
    if mode != 0o700:
        raise AgyWorkdirError(f"agy workdir parent {path} has mode {mode:04o}, not 0700")
    return path.resolve()


def refuse_marked_ancestors(base: Path) -> None:
    """Refuse ``base`` when it or an ancestor holds an :data:`AGY_WORKDIR_MARKERS` entry.

    Raises:
        AgyWorkdirError: A marker exists; ``agy`` would load repository or
            user customizations from it.
    """
    for ancestor in (base, *base.parents):
        for marker in AGY_WORKDIR_MARKERS:
            if (ancestor / marker).exists():
                raise AgyWorkdirError(
                    f"agy workdir refused: {ancestor / marker} would let agy load "
                    "repository or user customizations"
                )


def check_turn_workdir(workdir: Path) -> None:
    """Re-prove a turn's workdir just before ``agy`` is spawned in it.

    The parent must still be a private 0700 directory of the current user
    and no ancestor may have gained a marker since :func:`make_turn_workdir`
    ran (the workdir's own ``.agents`` tree is the text-only agent).

    Raises:
        AgyWorkdirError: Either condition no longer holds.
    """
    ensure_private_directory(workdir.parent)
    refuse_marked_ancestors(workdir.parent)


def make_turn_workdir(parent: Path | None = None, *, log_prefix: str) -> Path:
    """Create a fresh per-turn workdir holding only the text-only agent file.

    Args:
        parent: Directory to create it in; :func:`default_workdir_parent`
            when None, every directory from its trusted root down to it
            then proven by :func:`ensure_private_chain`. Either way it must
            be a private 0700 directory of the current user (created when
            missing).
        log_prefix: Prefix of the log tags emitted while preparing the
            default parent, owned by the caller.

    Returns:
        The new directory, ``<dir>/.agents/agents/repoach-text-only.md``
        written inside it.

    Raises:
        AgyWorkdirError: ``parent`` or, for the default, a directory on the
            way down to it is not private, or it or one of its
            ancestors holds an entry of :data:`AGY_WORKDIR_MARKERS`; no
            workdir is created.
    """
    if parent is None:
        parent = ensure_private_chain(*default_workdir_location(log_prefix), log_prefix)
    base = ensure_private_directory(parent)
    refuse_marked_ancestors(base)
    workdir = Path(tempfile.mkdtemp(prefix="repoach_antigravity_", dir=base))
    agent_file = workdir / ".agents" / "agents" / f"{AGY_TEXT_ONLY_AGENT}.md"
    agent_file.parent.mkdir(parents=True)
    agent_file.write_text(AGY_AGENT_MARKDOWN, encoding="utf-8")
    return workdir


def remove_workdir(workdir: Path, req_tag: str, log_prefix: str) -> None:
    """Remove a turn's workdir, logging (not raising) a failure under ``log_prefix``."""
    try:
        shutil.rmtree(workdir)
    except OSError as exc:
        logger.warning(
            "{}_WORKDIR_CLEANUP_FAILED:{} could not remove {}: {}",
            log_prefix,
            req_tag,
            workdir,
            exc,
        )
