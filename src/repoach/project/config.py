"""The ``repoach.toml`` file model and its loader (SP-UNIVERSAL-PROJECT-CONFIG G1).

One committed, secret-free file at the host repository root carries
every project-specific fact repoach needs.  Every key is optional and
every default equals repoach's own behaviour on 2026-10-18, so a
repository without the file behaves exactly as repoach did before the
file existed (the golden test in ``tests/unit/test_project_config.py``
pins each default against the literal it replaces).

Validation is strict: an unknown key, a value of the wrong type, a key
whose name looks like a secret (``*_key``, ``*_token``, ``*_secret``), a
path that leaves the repository, or a ``schema`` newer than this
repoach raises :class:`ConfigError`, whose message names the file, the
dotted key and, when it can be found, the line.

This module reads the file only.  The environment layer and the origin
remote are applied by :mod:`repoach.project.resolve`; the
:class:`~repoach.core.config.Settings` singleton reads the file through
:func:`settings_file_values` as a source placed below the environment.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Mapping
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

from .always_reviewed import always_reviewed
from .globs import GLOB_SPECIALS

CONFIG_FILE_NAME = "repoach.toml"
"""File name of the project configuration, at the git toplevel."""

SCHEMA_VERSION = 1
"""Highest ``[repoach].schema`` this repoach understands."""

DEFAULT_SPECS_DIR = "docs/specs"
"""Spec directory before the file existed (``review/spec.py`` ``SPECS_DIR``)."""

DEFAULT_PLANS_DIR = "docs/plans"
"""Plan directory before the file existed (``review/plan.py`` ``plan_relpath``)."""

DEFAULT_LINT_COMMAND = "ruff check src tests && ruff format --check src tests"
"""The Coder's lint gate before the file existed (``coder_loop.run_ruff_gate``)."""

DEFAULT_TEST_COMMAND = "pytest -q tests/unit"
"""The Coder's test gate before the file existed (``coder_loop.run_pytest``)."""

DEFAULT_TIMEOUT_S = 900
"""Seconds a project command may run (``coder_loop`` ran pytest with this budget)."""

DEFAULT_REFUTER_MAX_JUDGED = 10
"""Findings the refuter judges per PR when ``[gates].refuter_max_judged`` is unset."""

TRANSPORT_RETRY_WINDOW_S = 300
"""Seconds one model call retries a transport error when ``[provider].transport_retry_window_s`` is unset.

SP-REVIEW-SURVIVES-TRANSPORT-FAILURES D1: on 2026-11-04 a network drop of
about 100 s on the runner host (``Runner connect error: The HTTP request
timed out after 00:01:40``) left the review of #288 incomplete. A window
three times that outage absorbs it."""

TRANSPORT_RETRY_WINDOW_MAX_S = 1800
"""The largest ``[provider].transport_retry_window_s`` accepted: half an hour per call."""

SUBSCRIPTION_HOLD_DEFAULT_S = 1800
"""Seconds ``claude_code`` is held when its usage-limit answer names no usable reset time.

SP-SUBSCRIPTION-LIMIT-IS-NAMED D2 (owner decision Q1, 2026-11-15);
``[provider].subscription_hold_s`` replaces it."""

SUBSCRIPTION_HOLD_MAX_S = 18_000
"""The longest subscription hold, and the largest ``[provider].subscription_hold_s``: the five-hour window."""

REFUTER_CONTEXT_TOKENS_FLOOR = 40_000
"""The refuter's context size when ``[gates].refuter_context_tokens`` is unset, and its floor.

The refuter's own ``context_tokens`` of SP-AGENT-CONTEXT-LOOP D1 (owner
2026-10-25): the window must be large enough for the refuter to do its
job, so a smaller value is refused."""

REFUTER_CONTEXT_CEILING_DEFAULT = 200_000
"""The most tokens the refuter's context may grow to when ``[gates].refuter_context_ceiling`` is unset.

``refuter_context_tokens`` is the floor; the context of one finding
grows to what its cited file, its identifiers' hits and its diff need,
up to this ceiling (SP-REFUTER-VETO-NAMES-REAL-IDENTIFIERS G5)."""

DEFAULT_PROMPTS_DIR = "prompts/review"
"""Where the reviewer personas live; always forbidden to the Coder."""

REPOACH_DOCSTRING_EXEMPT: tuple[str, ...] = ("tests/", "scripts/", "src/repoach/llm_proxy/")
"""Paths repoach's own pyproject exempts from docstring rules (its host default)."""

SECRET_SUFFIXES: tuple[str, ...] = ("_key", "_token", "_secret")
"""Key-name suffixes refused anywhere in the file (NG1: no secrets, ever)."""

SpecSource = Literal["flag", "description", "branch"]
"""Where a pull request's spec id may come from, in resolution order."""

DEFAULT_SPEC_SOURCES: tuple[SpecSource, ...] = ("flag", "description", "branch")
"""Default spec resolution order (G4)."""

ForgeName = Literal["github", "gitlab"]
MergeMethodName = Literal["squash", "merge", "rebase"]
ProviderKind = Literal[
    "",
    "anthropic",
    "claude_code",
    "antigravity",
    "openai_compatible",
    "gemini",
    "gateway",
    "openai",
    "ollama",
    "openrouter",
    "groq",
    "deepseek",
    "mistral",
]
"""A provider kind, or a preset naming an ``openai_compatible`` endpoint (SP-UNIVERSAL-PROVIDERS)."""

GENERATED_ENTRIES_MAX = 32
"""Most ``[[review.generated]]`` entries a file may declare (SP-GENERATED-FILES-ARE-VERIFIED-NOT-READ)."""

GENERATED_CHECK_TIMEOUT_S = 120
"""Seconds one generated-artefact check may run when its entry names none."""

GENERATED_PLACEHOLDERS: tuple[str, ...] = ("{head}", "{base}")
"""The only placeholders a check argument may carry, replaced by the SHAs."""

_CHECK_ARG_RE = re.compile(r"^[A-Za-z0-9._/=:@,+-]+$")
"""What a check argument after the script may contain once its placeholders are removed."""

_LITERAL_EXTENSION_RE = re.compile(r"\.[A-Za-z0-9_-]+$")
"""A ``path`` glob's last segment must end like this: a dot, then no wildcard."""

_KEY_LINE_RE = re.compile(r"^\s*(?P<key>[A-Za-z0-9_-]+)\s*=")
_SECTION_LINE_RE = re.compile(r"^\s*\[\s*(?P<name>[A-Za-z0-9_.-]+)\s*\]\s*$")
_ARRAY_TABLE_LINE_RE = re.compile(r"^\s*\[\[\s*(?P<name>[A-Za-z0-9_.-]+)\s*\]\]\s*$")

_DECODE_POSITION_RE = re.compile(r"\(at line (?P<line>\d+), column \d+\)")
"""Position suffix ``tomllib`` puts in its messages on every supported Python."""


def _decode_error_line(exc: ValueError) -> int | None:
    """Return the 1-based line of a TOML parse error, when ``tomllib`` says it.

    Python 3.14 exposes ``lineno``; 3.11 to 3.13 only write the position
    into the message (``Invalid value (at line 2, column 9)``).

    Args:
        exc: The parse error (a ``tomllib.TOMLDecodeError``).

    Returns:
        The line, or None when neither the attribute nor the message
        carries one (an error at end of document, for instance).
    """
    lineno = getattr(exc, "lineno", None)
    if isinstance(lineno, int):
        return lineno
    match = _DECODE_POSITION_RE.search(str(exc))
    return int(match.group("line")) if match is not None else None


class ConfigError(ValueError):
    """``repoach.toml`` is unreadable or invalid.

    Attributes:
        path: The file that was read.
        key: Dotted key the problem is about (``repoach.merge_method``),
            empty for a whole-file problem.
        line: 1-based line of the key or of the parse error, when known.
        reason: The problem, without the location prefix.
    """

    def __init__(self, path: Path, reason: str, *, key: str = "", line: int | None = None) -> None:
        self.path = path
        self.key = key
        self.line = line
        self.reason = reason
        where = f"{path}:{line}" if line is not None else str(path)
        subject = f" key {key!r}:" if key else ""
        super().__init__(f"{where}:{subject} {reason}")


class _Section(BaseModel):
    """Base of every section: frozen, unknown keys refused."""

    model_config = ConfigDict(frozen=True, extra="forbid")


def _relative_inside(value: str) -> str:
    """Refuse a path that is absolute, home-relative or climbs out of the repository.

    A leading ``~`` is refused like an absolute path: the shell, and
    ``Path.expanduser`` downstream, would turn it into one.

    Args:
        value: A repository-relative path as written in the file.

    Returns:
        The value unchanged.

    Raises:
        ValueError: The path is absolute, starts with ``~`` or has a
            ``..`` segment.
    """
    if not value:
        return value
    posix = PurePosixPath(value.replace("\\", "/"))
    if (
        posix.is_absolute()
        or Path(value).is_absolute()
        or value.startswith("~")
        or ".." in posix.parts
    ):
        raise ValueError(
            f"{value!r} must be a path relative to the repository root, without '~' or '..'"
        )
    return value


class RepoachSection(_Section):
    """``[repoach]``: forge, branches, merge method, spec and plan directories."""

    schema_: int = Field(default=SCHEMA_VERSION, alias="schema", ge=1)
    forge: ForgeName | None = None
    integration_branch: str = Field(default="develop", min_length=1)
    release_branch: str = Field(default="main", min_length=1)
    merge_method: MergeMethodName = "squash"
    remove_source_branch: bool = True
    specs_dir: str = Field(default=DEFAULT_SPECS_DIR, min_length=1)
    plans_dir: str = Field(default=DEFAULT_PLANS_DIR, min_length=1)

    @field_validator("specs_dir", "plans_dir")
    @classmethod
    def _check_dirs(cls, value: str) -> str:
        """Keep the spec and plan directories inside the repository."""
        return _relative_inside(value)


class ProjectSection(_Section):
    """``[project]``: measured languages and layout (consumed from M4/M5 on)."""

    languages: list[str] = Field(default_factory=lambda: ["python"])
    src_roots: list[str] = Field(default_factory=lambda: ["src"])
    test_roots: list[str] = Field(default_factory=lambda: ["tests"])
    prompts_dir: str = Field(default=DEFAULT_PROMPTS_DIR, min_length=1)

    @field_validator("prompts_dir")
    @classmethod
    def _check_prompts_dir(cls, value: str) -> str:
        """Keep the prompts directory inside the repository."""
        return _relative_inside(value)


class CommandsSection(_Section):
    """``[commands]``: the project's own lint, test and gate commands.

    An undeclared ``lint`` / ``test`` (None) means repoach's built-in
    ruff / pytest command only in repoach's own checkout; on a foreign
    repository it stays None and the gate skips it, saying why
    (:meth:`ProjectConfig.with_host_defaults`).  An empty string is a
    declared "no command".

    Besides ``lint``, ``test``, ``gate`` and ``timeout_s``, any other key
    is a named command (``e2e = "npm run e2e"``) that a gate selector
    ``cmd:<name>`` may run; each must be a non-empty string.  A gate
    needing an environment variable spells it with ``env``:
    ``gate = "env YOOB_CI_WAIT=1 ./ci/run-local-ci.sh --affected"``.
    """

    model_config = ConfigDict(frozen=True, extra="allow")

    lint: str | None = None
    test: str | None = None
    gate: str = ""
    timeout_s: StrictInt = Field(default=DEFAULT_TIMEOUT_S, gt=0)

    @model_validator(mode="after")
    def _check_named_commands(self) -> CommandsSection:
        """Refuse a named command that is not a non-empty string.

        Raises:
            ValueError: An extra key holds a non-string or a blank string.
        """
        for name, value in (self.model_extra or {}).items():
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"commands.{name} must be a non-empty command string")
        return self

    def named(self) -> dict[str, str]:
        """Return the named commands (every extra key), in file order."""
        return {name: str(value) for name, value in (self.model_extra or {}).items()}


class CoderSection(_Section):
    """``[coder]``: paths added to the Coder's built-in jail (M5)."""

    forbidden_prefixes: list[str] = Field(default_factory=list)
    forbidden_paths: list[str] = Field(default_factory=list)


class ProviderSection(_Section):
    """``[provider]``: the provider *name* and model ids, never a credential (M4).

    ``cli_path`` is the executable of the file's own CLI ``kind``: ``claude``
    for ``claude_code`` (empty means ``claude`` on ``PATH``,
    SP-UNIVERSAL-PROVIDERS), ``agy`` for ``antigravity`` (empty means ``agy``
    on ``PATH``, SP-DIRECT-ANTIGRAVITY-ROUTE).
    ``base_url`` is the endpoint root of a bare ``openai_compatible``
    (required there); a preset or ``gemini`` fixes its host and refuses it.
    ``transport_retry_window_s`` is how long one model call keeps retrying
    a transport error, 0 to :data:`TRANSPORT_RETRY_WINDOW_MAX_S` seconds;
    ``REPOACH_TRANSPORT_RETRY_WINDOW_S`` outranks it and 0 retries nothing
    (SP-REVIEW-SURVIVES-TRANSPORT-FAILURES).
    ``subscription_hold_s`` is how long the ``claude_code`` provider is
    held when its usage-limit answer names no usable reset time, 1 to
    :data:`SUBSCRIPTION_HOLD_MAX_S` seconds (SP-SUBSCRIPTION-LIMIT-IS-NAMED).
    """

    kind: ProviderKind = ""
    opus: str = ""
    sonnet: str = ""
    haiku: str = ""
    cli_path: str = ""
    base_url: str = ""
    transport_retry_window_s: int = Field(
        default=TRANSPORT_RETRY_WINDOW_S, ge=0, le=TRANSPORT_RETRY_WINDOW_MAX_S
    )
    subscription_hold_s: int = Field(
        default=SUBSCRIPTION_HOLD_DEFAULT_S, ge=1, le=SUBSCRIPTION_HOLD_MAX_S
    )

    @field_validator("transport_retry_window_s", "subscription_hold_s", mode="before")
    @classmethod
    def _no_bool_window(cls, value: object, info: ValidationInfo) -> object:
        """Refuse ``true`` / ``false`` for a number of seconds (not a switch).

        Raises:
            ValueError: The value is a boolean.
        """
        if isinstance(value, bool):
            raise ValueError(f"{info.field_name} must be a number of seconds, not a boolean")
        return value


BudgetOnExhausted = Literal["next_hop", "refuse"]
"""What a chain does when its metered hop is refused (SP-ANTHROPIC-BUDGET-GUARD D3)."""

BudgetPeriod = Literal["monthly", "since"]
"""The spend window: the calendar month (UTC), or every day from ``since`` (SP-ANTHROPIC-BUDGET-GUARD D9)."""

BUDGET_USD_VAR = "REPOACH_BUDGET_USD"
BUDGET_PERIOD_VAR = "REPOACH_BUDGET_PERIOD"
BUDGET_SINCE_VAR = "REPOACH_BUDGET_SINCE"

BUDGET_ENV_ONLY_VAR = "REPOACH_BUDGET_ENV_ONLY"
"""``1``: the budget comes from the environment alone, ``repoach.toml`` unread (SP-ANTHROPIC-BUDGET-GUARD D10).

``repoach ci review`` sets it in every process it starts: in CI the
checked-out tree is the pull request under review, whose ``[budget]``
must not raise the cap of the job's key.  It only narrows what is read."""


def budget_period_problem(period: str | None, since: str | None) -> str | None:
    """Name a window setting the guard refuses, None when the pair resolves (D9).

    ``monthly`` starts on the 1st of each month, so an explicit first day
    beside it is ambiguous; ``since`` has no window without its first
    day.  Neither is resolved by picking one: the caller refuses with the
    sentence.

    Args:
        period: ``[budget].period`` as resolved (env first), None when unset.
        since: ``[budget].since`` as resolved (env first), None when unset.

    Returns:
        The refusal sentence, or None.
    """
    if period == "monthly" and since is not None:
        return (
            f"budget period conflict: {BUDGET_PERIOD_VAR}=monthly with "
            f"{BUDGET_SINCE_VAR}={since} -- the monthly window starts on the 1st of each "
            f"month; unset {BUDGET_SINCE_VAR} ([budget].since) or set {BUDGET_PERIOD_VAR}=since"
        )
    if period == "since" and since is None:
        return (
            f"budget period since needs a first day: set {BUDGET_SINCE_VAR} "
            f"([budget].since, YYYY-MM-DD) or {BUDGET_PERIOD_VAR}=monthly"
        )
    return None


def resolve_budget_period(period: str | None, since: str | None) -> BudgetPeriod:
    """Return the window period: the one set, else ``since`` when a first day is set, else ``monthly`` (D9).

    Args:
        period: ``[budget].period`` as resolved (env first), None when unset.
        since: ``[budget].since`` as resolved (env first), None when unset.

    Returns:
        ``monthly`` or ``since``.

    Raises:
        ValueError: :func:`budget_period_problem` names the pair.
    """
    problem = budget_period_problem(period, since)
    if problem is not None:
        raise ValueError(problem)
    if period == "monthly" or period == "since":
        return period
    return "since" if since is not None else "monthly"


class BudgetSection(_Section):
    """``[budget]``: the metered Anthropic spend the guard admits (SP-ANTHROPIC-BUDGET-GUARD D4).

    Every value is kept as the text a TOML literal or an environment
    variable gives, normalised, so ``repoach doctor`` prints it as
    written; :func:`repoach.providers.budget.load_budget_config` turns it
    into numbers and a date.  ``usd`` is the budget in USD (``0``, the
    default, refuses every metered call); ``period`` the spend window,
    ``monthly`` (the calendar month, UTC) or ``since`` (unset: ``since``
    when ``since`` is set, else ``monthly``; D9); ``since`` the first day
    counted under ``since`` (ISO date; refused beside ``monthly``);
    ``warn_ratio`` the share of the budget past which every budget line
    is prefixed ``WARN``; ``on_exhausted`` whether a refused metered hop
    falls to the next hop of its chain (``next_hop``, the owner's
    default of 2026-11-15) or ends the chain (``refuse``).
    """

    usd: str = "0"
    period: BudgetPeriod | None = None
    since: str | None = None
    warn_ratio: str = "0.8"
    on_exhausted: BudgetOnExhausted = "next_hop"

    @field_validator("period", mode="before")
    @classmethod
    def _period_is_a_name(cls, value: object) -> object:
        """Read an empty value as unset and a name case-insensitively."""
        if value is None:
            return None
        if isinstance(value, str):
            name = value.strip().lower()
            return name or None
        return value

    @field_validator("usd", mode="before")
    @classmethod
    def _usd_is_a_non_negative_amount(cls, value: object) -> str:
        """Accept an integer, a float or a decimal string of zero or more.

        Raises:
            ValueError: The value is a boolean, not a number, or negative.
        """
        if isinstance(value, bool):
            raise ValueError("usd must be an amount in USD, not a boolean")
        try:
            amount = Decimal(str(value).strip())
        except InvalidOperation as exc:
            raise ValueError(f"usd must be an amount in USD, got {value!r}") from exc
        if not amount.is_finite() or amount < 0:
            raise ValueError(f"usd must be zero or more, got {value!r}")
        return str(amount)

    @field_validator("since", mode="before")
    @classmethod
    def _since_is_an_iso_date(cls, value: object) -> str | None:
        """Accept a TOML date or an ISO ``YYYY-MM-DD`` string.

        Raises:
            ValueError: The value is not a date.
        """
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        if isinstance(value, date):
            return value.isoformat()
        try:
            return date.fromisoformat(str(value).strip()).isoformat()
        except ValueError as exc:
            raise ValueError(f"since must be a date (YYYY-MM-DD), got {value!r}") from exc

    @field_validator("warn_ratio", mode="before")
    @classmethod
    def _warn_ratio_is_a_share(cls, value: object) -> str:
        """Accept a number in ``(0, 1]``.

        Raises:
            ValueError: The value is a boolean, not a number, or outside ``(0, 1]``.
        """
        if isinstance(value, bool):
            raise ValueError("warn_ratio must be a number, not a boolean")
        try:
            ratio = Decimal(str(value).strip())
        except InvalidOperation as exc:
            raise ValueError(f"warn_ratio must be a number, got {value!r}") from exc
        if not ratio.is_finite() or ratio <= 0 or ratio > 1:
            raise ValueError(f"warn_ratio must be above 0 and at most 1, got {value!r}")
        return str(ratio)


BUDGET_ENV_NAMES: dict[str, str] = {
    "usd": BUDGET_USD_VAR,
    "period": BUDGET_PERIOD_VAR,
    "since": BUDGET_SINCE_VAR,
    "warn_ratio": "REPOACH_BUDGET_WARN_RATIO",
    "on_exhausted": "REPOACH_BUDGET_ON_EXHAUSTED",
}
"""The environment variable that outranks each ``[budget]`` key (SP-ANTHROPIC-BUDGET-GUARD D4)."""


def resolve_budget_section(
    env: Mapping[str, str], section: BudgetSection | None = None
) -> BudgetSection:
    """Lay the ``REPOACH_BUDGET_*`` values of ``env`` over ``section``: the one budget resolver.

    :func:`repoach.providers.budget.load_budget_config` (the guard) and
    ``repoach ci review``'s preflight both resolve the budget here, so
    they cannot drift.  A variable set to an empty or blank value counts
    as unset.  In CI no section is passed: the checkout's ``[budget]`` is
    written by the pull request under review (D10).

    Args:
        env: The environment layer, read for :data:`BUDGET_ENV_NAMES` only.
        section: ``[budget]`` from a trusted ``repoach.toml``; None for
            the defaults alone.

    Returns:
        The validated section; its ``period`` may still be unset
        (:func:`resolve_budget_period` resolves it).

    Raises:
        ValueError: A value is invalid; the message names the variable
            or the ``[budget]`` key it came from.
    """
    values: dict[str, object] = section.model_dump() if section is not None else {}
    origin: dict[str, str] = {}
    for key, name in BUDGET_ENV_NAMES.items():
        raw = env.get(name)
        if raw is not None and raw.strip():
            values[key] = raw.strip()
            origin[key] = name
    try:
        return BudgetSection.model_validate(values)
    except ValidationError as exc:
        first = exc.errors()[0]
        key = ".".join(str(part) for part in first["loc"])
        where = origin.get(key, f"[budget].{key}")
        raise ValueError(f"{where}: {first['msg']}") from exc


def _relative_glob(value: str) -> str:
    """Refuse a glob that is empty, absolute or climbs out of the repository."""
    if not value.strip():
        raise ValueError("must be a non-empty repository-relative glob")
    if value.startswith("/"):
        raise ValueError(f"{value!r} must not start with '/'")
    return _relative_inside(value)


class GeneratedSection(_Section):
    """One ``[[review.generated]]`` entry: a derived file and the command proving it.

    ``check`` is an argv list, never a shell string: ``check[0]`` is a
    repository script, every later element is a plain token
    (``^[A-Za-z0-9._/=:@,+-]+$``) where only ``{head}`` and ``{base}`` may
    appear as placeholders (SP-GENERATED-FILES-ARE-VERIFIED-NOT-READ G1).
    """

    path: str
    check: Annotated[list[str], Field(min_length=1)]
    sources: Annotated[list[str], Field(min_length=1)]
    producer_inputs: list[str] = Field(default_factory=list)
    check_timeout_s: StrictInt = Field(default=GENERATED_CHECK_TIMEOUT_S, gt=0)

    @field_validator("path")
    @classmethod
    def _check_path(cls, value: str) -> str:
        """Keep the artefact glob relative, inside the repository, off the files always read.

        Only ``*`` and ``**`` may appear, and the last segment ends in a
        literal extension (``data/*.npy``): a ``?`` or a ``[...]`` class
        could stand for the very characters that make a file code
        (``**/*.[p]y``, ``*.?y``), which no probe can rule out.

        Raises:
            ValueError: The glob leaves the repository, uses ``?`` or a
                class, ends without a literal extension, or can reach a
                file :func:`~repoach.project.always_reviewed.always_reviewed`
                names (CI definitions and scripts, hooks, ``repoach.toml``,
                dependency manifests).
        """
        _relative_glob(value)
        if "?" in value or "[" in value or "]" in value:
            raise ValueError(f"{value!r} may use only * and ** as wildcards in a generated path")
        if not _LITERAL_EXTENSION_RE.search(value.rsplit("/", 1)[-1]):
            raise ValueError(
                f"{value!r} must end in a literal extension (data/*.npy, not data/x.*)"
            )
        reached = always_reviewed(value)
        if reached is not None:
            raise ValueError(
                f"{value!r} can match {reached}, which is always reviewed, never declared generated"
            )
        return value

    @field_validator("sources", "producer_inputs")
    @classmethod
    def _check_globs(cls, value: list[str]) -> list[str]:
        """Keep every source and producer-input glob inside the repository."""
        return [_relative_glob(item) for item in value]

    @field_validator("check")
    @classmethod
    def _check_argv(cls, value: list[str]) -> list[str]:
        """Refuse a script path leaving the repository and any shell-shaped argument.

        Raises:
            ValueError: ``check[0]`` is not a relative path, or a later
                element holds a character outside the plain-token class
                (a space, ``;``, ``|``, ``&``, a quote, ...).
        """
        script = value[0]
        if (
            not _CHECK_ARG_RE.match(script)
            or script.startswith("-")
            or any(char in script for char in GLOB_SPECIALS)
        ):
            raise ValueError(
                f"check[0] {script!r} must name a repository script: plain characters, "
                "no leading '-' (an interpreter would read it as an option)"
            )
        _relative_glob(script)
        for position, argument in enumerate(value[1:], start=1):
            bare = argument
            for placeholder in GENERATED_PLACEHOLDERS:
                bare = bare.replace(placeholder, "x")
            if not _CHECK_ARG_RE.match(bare):
                raise ValueError(
                    f"check[{position}] {argument!r} is not a plain argument "
                    "(letters, digits and . _ / = : @ , + - only; no shell)"
                )
        return value


DEFAULT_MAX_ROUNDS = 4
"""Fix rounds a pull request gets when ``[review].max_rounds`` is not set (SP-REVIEW-ROUND-BUDGET)."""

MAX_ROUNDS_CEILING = 100
"""The largest ``[review].max_rounds``: the archive keeps one more reviewed head than this."""


class ReviewSection(_Section):
    """``[review]``: the bot identity, the spec resolution order, the generated artefacts, the round budget.

    ``max_rounds`` is how many fix rounds (pushes a review then reviewed)
    a pull request gets before the Coder stops pushing and the review
    escalates (SP-REVIEW-ROUND-BUDGET D2): a strict integer from 1 to
    :data:`MAX_ROUNDS_CEILING`, so ``0``, a negative number, a number
    above the ceiling, a boolean, a float or a string is refused when the
    file is parsed. The review and the Coder read it at the pull
    request's base, never from its checkout (D2b).
    """

    bot_username: str = ""
    spec_sources: list[SpecSource] = Field(default_factory=lambda: list(DEFAULT_SPEC_SOURCES))
    generated: Annotated[list[GeneratedSection], Field(max_length=GENERATED_ENTRIES_MAX)] = Field(
        default_factory=list
    )
    max_rounds: StrictInt = Field(default=DEFAULT_MAX_ROUNDS, ge=1, le=MAX_ROUNDS_CEILING)


class GatesSection(_Section):
    """``[gates]``: verifier knobs (SP-UNIVERSAL-GATES).

    ``docstring_exempt`` None means the host default
    (:meth:`ProjectConfig.with_host_defaults`). ``refuter_max_judged``
    caps the findings the refuter sends to its judge per PR; the rest
    are reported deferred, each one named (SP-REFUTER-JUDGES-WHAT-IT-CAN);
    ``REPOACH_REFUTER_MAX_JUDGED`` outranks it, so the value is coerced
    from the environment's string but never from a boolean.
    ``refuter_context_tokens`` is the refuter's context floor, never
    below :data:`REFUTER_CONTEXT_TOKENS_FLOOR`;
    ``REPOACH_REFUTER_CONTEXT_TOKENS`` outranks it.
    ``refuter_context_ceiling`` is the most the context of one finding
    may grow to (:data:`REFUTER_CONTEXT_CEILING_DEFAULT`);
    ``REPOACH_REFUTER_CONTEXT_CEILING`` outranks it.
    ``verifier_timeout_s`` caps one per-file verifier run in seconds and
    ``verifier_timeout_project_scoped_s`` the project-scoped ones
    (SP-PROJECT-SCOPED-TIMEOUT); both None (undeclared) let
    :class:`repoach.gates.config.GatesConfig` apply its defaults, and an
    absent ``verifier_timeout_project_scoped_s`` falls back to
    ``verifier_timeout_s`` there.
    """

    docstring_exempt: list[str] | None = None
    advisory_verifiers: list[str] = Field(default_factory=list)
    disabled_verifiers: list[str] = Field(default_factory=list)
    verifier_commands: dict[str, str] = Field(default_factory=dict)
    verifier_timeout_s: int | None = Field(default=None, gt=0)
    verifier_timeout_project_scoped_s: int | None = Field(default=None, gt=0)
    refuter_max_judged: int = Field(default=DEFAULT_REFUTER_MAX_JUDGED, gt=0)
    refuter_context_tokens: int = Field(
        default=REFUTER_CONTEXT_TOKENS_FLOOR, ge=REFUTER_CONTEXT_TOKENS_FLOOR
    )
    refuter_context_ceiling: int = Field(
        default=REFUTER_CONTEXT_CEILING_DEFAULT, ge=REFUTER_CONTEXT_TOKENS_FLOOR
    )

    @field_validator(
        "refuter_max_judged",
        "refuter_context_tokens",
        "refuter_context_ceiling",
        "verifier_timeout_s",
        "verifier_timeout_project_scoped_s",
        mode="before",
    )
    @classmethod
    def _no_bool_cap(cls, value: object) -> object:
        """Refuse ``true`` / ``false`` for a gates size (an int, not a switch).

        Raises:
            ValueError: The value is a boolean.
        """
        if isinstance(value, bool):
            raise ValueError("gates sizes must be positive integers, not booleans")
        return value


class ArchSection(_Section):
    """``[arch]``: edge-honesty settings (moved from ``[tool.repoach.arch]``, G6).

    ``require_frontmatter`` None means the host default: required in
    repoach's own checkout, not on a foreign repository.
    """

    frontier_suppress: list[str] = Field(default_factory=list)
    require_frontmatter: StrictBool | None = None


class StateSection(_Section):
    """``[state]``: where the ledger and the diagnostic dumps go.

    Empty means the per-user default
    (``$XDG_DATA_HOME/repoach/<slug>/...``).  A committed file may only
    name a path inside the repository: a clone must never be able to
    point repoach's writes at an arbitrary location.
    """

    db_path: str = ""
    logs_dir: str = ""

    @field_validator("db_path", "logs_dir")
    @classmethod
    def _check_paths(cls, value: str) -> str:
        """Keep the ledger and the dumps inside the repository."""
        return _relative_inside(value)


class ConventionsSection(_Section):
    """``[conventions]``: read and type-checked only; enforced by SP-CONVENTIONS-GATE."""

    types: list[str] = Field(
        default_factory=lambda: [
            "feat",
            "fix",
            "perf",
            "refactor",
            "docs",
            "test",
            "build",
            "ci",
            "chore",
            "style",
            "revert",
        ]
    )
    scopes: str = r"[a-z0-9._/-]+"
    branch_pattern: str = "<type>/<slug>"
    exempt_branches: list[str] = Field(default_factory=lambda: ["main", "develop"])
    pr_title: bool = True
    breaking: bool = True
    english: bool = True
    header_max_chars: int = 72


class AutoMergeSection(_Section):
    """``[auto_merge]``: what the bot merge waits on (SP-AUTO-MERGE-WAITS-FOR-CHECKS-NOT-ITSELF).

    ``required_checks`` None means the job names of the ``CI`` workflow,
    matrix expanded (:func:`repoach.review.merge_wait.required_checks`);
    an empty list is refused, since it would merge on no check at all.
    Every name must be produced by a workflow of ``rearm_workflows``,
    whose completion re-runs the merge; ``coalesce_s`` is the window an
    owner-event burst is folded into before a review run starts.
    """

    required_checks: Annotated[list[str], Field(min_length=1)] | None = None
    rearm_workflows: list[str] = Field(default_factory=lambda: ["CI", "Auto Review (review bots)"])
    coalesce_s: int = Field(default=60, ge=0)


class ProjectConfig(_Section):
    """The whole ``repoach.toml``; ``ProjectConfig()`` is the no-file behaviour."""

    repoach: RepoachSection = Field(default_factory=RepoachSection)
    project: ProjectSection = Field(default_factory=ProjectSection)
    commands: CommandsSection = Field(default_factory=CommandsSection)
    coder: CoderSection = Field(default_factory=CoderSection)
    provider: ProviderSection = Field(default_factory=ProviderSection)
    review: ReviewSection = Field(default_factory=ReviewSection)
    gates: GatesSection = Field(default_factory=GatesSection)
    arch: ArchSection = Field(default_factory=ArchSection)
    state: StateSection = Field(default_factory=StateSection)
    conventions: ConventionsSection = Field(default_factory=ConventionsSection)
    auto_merge: AutoMergeSection = Field(default_factory=AutoMergeSection)
    budget: BudgetSection = Field(default_factory=BudgetSection)

    def is_set(self, dotted: str) -> bool:
        """Return whether the file set ``section.key`` explicitly.

        Args:
            dotted: ``section.key``, e.g. ``repoach.forge``.

        Returns:
            True when the key was present in the file.
        """
        section_name, _, key = dotted.partition(".")
        if section_name not in self.model_fields_set:
            return False
        section = getattr(self, section_name)
        field_name = "schema_" if key == "schema" else key
        return field_name in section.model_fields_set or field_name in (section.model_extra or {})

    def as_mapping(self) -> dict[str, Any]:
        """Return the configuration as a ``repoach.toml``-shaped dict.

        One table per section, keyed as in the file (``schema``, not the
        attribute name); named ``[commands]`` entries pass through; keys
        still None (undeclared, no host default) are left out, exactly
        as if the file omitted them.  Call it on the resolved
        configuration (``resolve_project_config(root).config``) to get
        the effective values: ``GatesConfig.from_mapping(cfg.as_mapping())``
        is the one adapter the gates need. Two values stay as written:
        an empty ``[review].bot_username`` and empty ``[state]`` paths
        mean "the forge / per-user default", expanded only by
        :func:`repoach.project.resolve.effective_rows`.

        Returns:
            A fresh, mutable nested dict of plain values.
        """
        return self.model_dump(by_alias=True, exclude_none=True)

    def with_host_defaults(self, *, repoach_host: bool) -> ProjectConfig:
        """Fill the keys whose default depends on the host repository.

        Args:
            repoach_host: Whether the host is a checkout of repoach itself.

        Returns:
            A copy where ``[gates].docstring_exempt`` and
            ``[arch].require_frontmatter`` hold a value: repoach's own
            exemptions and ``true`` on repoach, the test roots and
            ``false`` on a foreign repository.  An undeclared
            ``[commands].lint`` / ``test`` becomes the built-in ruff /
            pytest command on repoach and stays None (skipped) elsewhere.
        """
        commands = self.commands
        if repoach_host:
            filled = {
                key: default
                for key, default in (("lint", DEFAULT_LINT_COMMAND), ("test", DEFAULT_TEST_COMMAND))
                if getattr(commands, key) is None
            }
            if filled:
                commands = commands.model_copy(update=filled)
        gates = self.gates
        if gates.docstring_exempt is None:
            exempt = (
                list(REPOACH_DOCSTRING_EXEMPT)
                if repoach_host
                else [root.rstrip("/") + "/" for root in self.project.test_roots]
            )
            gates = gates.model_copy(update={"docstring_exempt": exempt})
        arch = self.arch
        if arch.require_frontmatter is None:
            arch = arch.model_copy(update={"require_frontmatter": repoach_host})
        return self.model_copy(update={"commands": commands, "gates": gates, "arch": arch})


def config_path(root: Path) -> Path:
    """Return ``<root>/repoach.toml``.

    Args:
        root: The project root (git toplevel).

    Returns:
        The path, whether or not the file exists.
    """
    return root / CONFIG_FILE_NAME


def _line_of(text: str, section: str, key: str) -> int | None:
    """Return the 1-based line where ``key`` is assigned inside ``[section]``.

    Args:
        text: The file content.
        section: Table name, empty for a top-level key.
        key: Key name.

    Returns:
        The line number, or None when the key is not written literally.
    """
    current = ""
    for number, line in enumerate(text.splitlines(), start=1):
        header = _SECTION_LINE_RE.match(line)
        if header is not None:
            current = header.group("name")
            continue
        match = _KEY_LINE_RE.match(line)
        if match is not None and current == section and match.group("key") == key:
            return number
    return None


def _refuse_secret_keys(path: Path, text: str, data: dict[str, Any], prefix: str = "") -> None:
    """Raise when any key, at any depth, is named like a secret.

    Args:
        path: The file, for the message.
        text: The file content, for the line lookup.
        data: A parsed table.
        prefix: Dotted name of ``data`` inside the file.

    Raises:
        ConfigError: A key ends in one of :data:`SECRET_SUFFIXES`.
    """
    for key, value in data.items():
        dotted = f"{prefix}.{key}" if prefix else key
        if key.lower().endswith(SECRET_SUFFIXES):
            raise ConfigError(
                path,
                "looks like a secret; repoach.toml is committed, put credentials in "
                "the environment or ~/.config/repoach/env",
                key=dotted,
                line=_line_of(text, prefix, key),
            )
        if isinstance(value, dict):
            _refuse_secret_keys(path, text, value, dotted)


def array_table_line(text: str, table: str, index: int, key: str) -> int | None:
    """Return the line of ``key`` inside the ``index``-th ``[[table]]`` block.

    Falls back to the block's header line when the key is not written
    literally, and to None when the block itself is absent.

    Args:
        text: The file content.
        table: The array-of-tables name (``review.generated``).
        index: Which block, from 0.
        key: The key looked for in that block.

    Returns:
        The 1-based line number, or None.
    """
    seen = -1
    inside = False
    header_line: int | None = None
    for number, line in enumerate(text.splitlines(), start=1):
        array = _ARRAY_TABLE_LINE_RE.match(line)
        if array is not None or _SECTION_LINE_RE.match(line) is not None:
            if inside:
                return header_line
            if array is not None and array.group("name") == table:
                seen += 1
                if seen == index:
                    inside, header_line = True, number
            continue
        match = _KEY_LINE_RE.match(line)
        if inside and match is not None and match.group("key") == key:
            return number
    return header_line if inside else None


def _generated_location(loc: tuple[int | str, ...], text: str) -> tuple[str, int | None] | None:
    """Name a ``[[review.generated]]`` error ``review.generated[<i>].<key>`` with its line.

    ``None`` when the location is not inside a generated entry.
    """
    if len(loc) < 3 or loc[0] != "review" or loc[1] != "generated" or not isinstance(loc[2], int):
        return None
    index = loc[2]
    key = str(loc[3]) if len(loc) > 3 and isinstance(loc[3], str) else ""
    dotted = f"review.generated[{index}]" + (f".{key}" if key else "")
    return dotted, array_table_line(text, "review.generated", index, key)


def _dotted_location(loc: tuple[int | str, ...]) -> tuple[str, str, str]:
    """Turn a pydantic error location into ``(dotted, section, key)``.

    Args:
        loc: The error's ``loc`` tuple.

    Returns:
        The dotted key, the table holding it and its own name.
    """
    names = [str(part) for part in loc if isinstance(part, str)]
    names = ["schema" if name == "schema_" else name for name in names]
    if not names:
        return "", "", ""
    if len(names) == 1:
        return names[0], "", names[0]
    return ".".join(names[:2]), names[0], names[1]


def parse_project_config(text: str, path: Path) -> ProjectConfig:
    """Parse and validate the content of a ``repoach.toml``.

    Args:
        text: The file content.
        path: Where it came from, for messages.

    Returns:
        The validated configuration.

    Raises:
        ConfigError: Unparsable TOML, an unknown key, a wrong type, a
            secret-looking key, a path leaving the repository, or a
            ``schema`` newer than :data:`SCHEMA_VERSION`.
    """
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(path, f"not valid TOML: {exc}", line=_decode_error_line(exc)) from exc
    _refuse_secret_keys(path, text, data)
    try:
        config = ProjectConfig.model_validate(data)
    except ValidationError as exc:
        first = exc.errors()[0]
        loc = tuple(first["loc"])
        dotted, section, key = _dotted_location(loc)
        line = _line_of(text, section, key)
        generated = _generated_location(loc, text)
        if generated is not None:
            dotted, line = generated
        reason = first["msg"]
        if first["type"] == "extra_forbidden":
            reason = "unknown key"
        raise ConfigError(path, reason, key=dotted, line=line) from exc
    if config.repoach.schema_ > SCHEMA_VERSION:
        raise ConfigError(
            path,
            f"schema {config.repoach.schema_} is newer than this repoach understands "
            f"({SCHEMA_VERSION}); upgrade repoach",
            key="repoach.schema",
            line=_line_of(text, "repoach", "schema"),
        )
    return config


def load_project_config(root: Path) -> ProjectConfig:
    """Load ``<root>/repoach.toml``; defaults when the file is absent.

    Args:
        root: The project root (git toplevel).

    Returns:
        The validated configuration; ``ProjectConfig()`` without a file.

    Raises:
        ConfigError: The file exists but is unreadable or invalid.
    """
    path = config_path(root)
    if not path.is_file():
        return ProjectConfig()
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(path, f"unreadable: {exc}") from exc
    return parse_project_config(text, path)


SETTINGS_FILE_KEYS: dict[str, str] = {
    "repoach.integration_branch": "REPOACH_INTEGRATION_BRANCH",
    "repoach.release_branch": "REPOACH_RELEASE_BRANCH",
    "state.db_path": "db_path",
    "state.logs_dir": "logs_dir",
}
"""``repoach.toml`` keys :class:`~repoach.core.config.Settings` reads, by init key."""


def settings_file_values(root: Path) -> dict[str, str]:
    """Return the :class:`~repoach.core.config.Settings` init values the file sets.

    Only keys the file sets explicitly are returned; paths are anchored
    to ``root``.  The caller decides precedence against the environment.

    Args:
        root: The project root.

    Returns:
        ``{settings init key: value}``.

    Raises:
        ConfigError: The file is invalid.
    """
    config = load_project_config(root)
    values: dict[str, str] = {}
    for dotted, init_key in SETTINGS_FILE_KEYS.items():
        if not config.is_set(dotted):
            continue
        section, _, key = dotted.partition(".")
        raw = str(getattr(getattr(config, section), key))
        if not raw:
            continue
        values[init_key] = str((root / raw).resolve()) if section == "state" else raw
    return values


def specs_dir(root: Path) -> Path:
    """Return the configured spec directory under ``root``.

    Args:
        root: The repository root.

    Returns:
        ``root / [repoach].specs_dir`` (``docs/specs`` by default).

    Raises:
        ConfigError: ``root/repoach.toml`` is invalid.
    """
    return root / load_project_config(root).repoach.specs_dir


def plans_dir_relative(root: Path | None) -> str:
    """Return the configured plan directory, relative to ``root``.

    Args:
        root: The repository root; None means the built-in default.

    Returns:
        ``[repoach].plans_dir`` (``docs/plans`` by default).

    Raises:
        ConfigError: ``root/repoach.toml`` is invalid.
    """
    if root is None:
        return DEFAULT_PLANS_DIR
    return load_project_config(root).repoach.plans_dir
