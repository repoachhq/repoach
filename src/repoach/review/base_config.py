"""The project configuration a pull request cannot change: the one at its base.

In CI the review and the Coder run from the pull request's own checkout,
so ``repoach.toml`` there is written by whoever opened the pull request.
A value that controls the review of that pull request must therefore be
read at its base (SP-REVIEW-ROUND-BUDGET 0.4 D2b). This module is the one
seam for it: :func:`trusted_base_config` parses ``repoach.toml`` at the
resolved base tip, and :func:`trusted_bot_username` derives the bot
identity from it. The round budget reads ``[review].max_rounds`` and the
identity its archive check trusts through it; the other consumers of the
checkout's configuration move onto it in their own change (the spec's
FU1), never onto a second reader.
"""

from __future__ import annotations

from pathlib import Path
from typing import get_args

from pydantic import BaseModel, ConfigDict

from ..core.config import configured_env_value
from ..core.logging import get_logger
from ..project.config import ConfigError, ForgeName, ProjectConfig, parse_project_config
from ..project.resolve import ENV_NAMES, default_bot_username
from .generated_git import blob_at, resolve_commit

_log = get_logger(__name__)

__all__ = ["CONFIG_FILE", "BaseConfig", "trusted_base_config", "trusted_bot_username"]

CONFIG_FILE = "repoach.toml"
"""The project configuration, read at the base revision."""

_BOT_KEY = "review.bot_username"


class BaseConfig(BaseModel):
    """The project configuration at a pull request's base.

    Attributes:
        config: The configuration parsed at the base, or the built-in
            defaults when it could not be.
        base: The base revision it was read at; None when unknown.
        from_base: True when ``repoach.toml`` at the base was parsed.
        known: False when the base's configuration is unknown: no base
            revision, one that does not resolve, or a ``repoach.toml``
            there that does not parse (0.5 D2b). The defaults then stand
            in for values nobody read, so a caller that decides from
            them (the round budget) treats them as unknown. True when
            the file was parsed, or the resolved base has none.
        reason: Why the defaults apply; empty when ``from_base``.
    """

    model_config = ConfigDict(frozen=True)

    config: ProjectConfig
    base: str | None
    from_base: bool
    known: bool
    reason: str = ""


def _defaults(base: str | None, reason: str, *, known: bool) -> BaseConfig:
    """Return the built-in defaults, logged with why they apply."""
    _log.info("base_config.defaults", base=(base or "")[:40], reason=reason, known=known)
    return BaseConfig(
        config=ProjectConfig(), base=base, from_base=False, known=known, reason=reason
    )


def trusted_base_config(root: Path, base: str | None) -> BaseConfig:
    """Read ``repoach.toml`` at ``base``; never the checkout, never raises.

    No base, a base that does not resolve, no file at the base, or a file
    that does not parse there is the built-in defaults, with the reason:
    never the pull request's own values. Only the missing file is a
    known configuration; the other cases are ``known`` False.

    Args:
        root: Any checkout of the repository.
        base: The base revision (the resolved base tip); None when unknown.

    Returns:
        The :class:`BaseConfig`.
    """
    if not base:
        return _defaults(base, "no base revision", known=False)
    if resolve_commit(root, base) is None:
        return _defaults(base, f"base revision {base[:40]!r} does not resolve", known=False)
    blob = blob_at(root, base, CONFIG_FILE)
    if blob is None:
        return _defaults(base, "no repoach.toml at the base", known=True)
    try:
        config = parse_project_config(blob.decode("utf-8"), Path(f"{base}:{CONFIG_FILE}"))
    except (ConfigError, UnicodeDecodeError) as exc:
        _log.warning(
            "base_config.unparsable",
            base=base[:40],
            exc=type(exc).__name__,
            message=str(exc)[:200],
        )
        return _defaults(
            base,
            f"repoach.toml at the base does not parse ({type(exc).__name__})",
            known=False,
        )
    return BaseConfig(config=config, base=base, from_base=True, known=True)


def trusted_bot_username(base_config: BaseConfig, *, forge_name: str, root: Path) -> str:
    """Return the bot identity a pull request cannot rename.

    The operator's environment layer first (``REPOACH_REVIEW_BOT_LOGIN``:
    the process environment or an untracked env file, never a file the
    pull request ships), then ``[review].bot_username`` when the base's
    ``repoach.toml`` sets it, then the forge's default
    (``github-actions[bot]`` on GitHub, empty on GitLab). A forge name
    that is neither has no default: it is logged and trusts nobody.

    Args:
        base_config: The configuration at the base.
        forge_name: The name of the forge actually in use.
        root: The project root the environment layer is read for.

    Returns:
        The login; empty when nothing names one (trust nobody).
    """
    from_env = configured_env_value(ENV_NAMES[_BOT_KEY], root)
    if from_env:
        return from_env
    if base_config.from_base and base_config.config.is_set(_BOT_KEY):
        return base_config.config.review.bot_username
    for known in get_args(ForgeName):
        if forge_name == known:
            return default_bot_username(known)
    _log.warning("base_config.unknown_forge", forge=forge_name)
    return ""
