"""``repoach doctor`` and the project-root guard shared by project-scoped commands.

``doctor`` prints, one ``key=value`` line each, the anchors a run
resolves (SP-UNIVERSAL-INSTALL G6): project root, user config and data
directories, the env files read, every ``repoach.toml`` key with its
source (SP-UNIVERSAL-PROJECT-CONFIG), the ledger path, the selected forge
and provider (route and credential name, never a value), one
``provider_option=`` line per provider route naming which of its
credential variables are present, and whether each external binary is
on ``PATH``.  It
builds :class:`~repoach.core.config.Settings` directly (no directory is
created) and never contacts a forge or a model; for ``claude_code`` it
runs ``claude auth status``, which reads the local login.

``doctor --gates`` prints the gate configuration instead
(SP-UNIVERSAL-GATES): the declared languages and commands, then one
row per supported language with each verifier's availability here
(``builtin``, ``found: <path>``, ``missing: <binary>``).
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import typer
from pydantic import ValidationError

from .. import __version__
from ..ci_entry.cli import ci_doctor_lines
from ..core.config import Settings, _anchored_env_files, configured_env_value
from ..core.paths import (
    NotARepositoryError,
    require_project_root,
    user_config_dir,
    user_data_dir,
)
from ..forge import ForgeError, select_forge
from ..gates.config import (
    CONFIG_FILE_NAME,
    GatesConfig,
    load_gates_config,
    resolve_refuter_max_judged,
)
from ..gates.verifiers import (
    availability_table,
    missing_toolchain_install_hints,
    node_install_hint,
)
from ..project.config import ConfigError, config_path, load_project_config
from ..project.resolve import (
    UNDECLARED_COMMAND_NOTE,
    ResolvedProjectConfig,
    effective_rows,
    resolve_project_config,
)
from ..project.toml_write import toml_value
from ..providers.budget import (
    USER_KEY_WARNING,
    WORKSPACE_ID_VAR,
    BudgetRefusedError,
    budget_state,
    key_kind,
    load_budget_config,
    render_budget_line,
)
from ..providers.errors import NO_PROVIDER_MESSAGE, ProviderConfigError
from ..providers.select import (
    ANTHROPIC_CREDENTIAL_NAMES,
    DEFAULT_ANTIGRAVITY_CLI,
    DEFAULT_CLI,
    DIRECT_KINDS,
    GEMINI_DEFAULT_BASE,
    PRESETS,
    SELECTABLE,
    ProviderRoute,
    anthropic_credential,
    antigravity_cli,
    antigravity_version,
    build_direct_provider,
    claude_cli,
    claude_login,
    credential_names,
    credential_required,
    first_credential,
    provider_credential_names,
    provider_needs_key,
    resolve_route,
)
from ..review.merge_wait import (
    rearm_workflows,
    required_checks,
    unrearmed_checks,
    workflow_checks,
)

DOCTOR_BINARIES: tuple[str, ...] = ("git", "gh", "glab", "claude", "agy")
"""External executables whose presence ``doctor`` reports."""

_NONE_NOTES: dict[str, str] = {
    "auto_merge.required_checks": "not declared: the CI workflow's job names",
    "budget.period": "not declared: since when budget.since is set, else monthly",
    "budget.since": "not declared: the window is the calendar month (UTC)",
}
"""What an undeclared key means, when it is not an undeclared command."""

GATEWAY_SECRET_NAME = "REPOACH_ANTHROPIC_AUTH_TOKEN"
GATEWAY_URL_NAME = "REPOACH_LLM_PROXY_BASE_URL"


def _anthropic_credential(root: Path) -> str:
    """Name the Anthropic credential the environment layer holds, never its value.

    Args:
        root: The project root (its env layers are consulted).

    Returns:
        ``<NAME> (present)`` for the first name set, in
        :data:`~repoach.providers.select.ANTHROPIC_CREDENTIAL_NAMES` order,
        else ``none (reads …)``.
    """
    found = anthropic_credential(root)
    if found is not None:
        return f"{found[0]} (present)"
    return f"none (reads {', then '.join(ANTHROPIC_CREDENTIAL_NAMES)})"


def _named_credential(route: ProviderRoute) -> str:
    """Name the key a keyed direct route would use, never its value."""
    names = credential_names(route)
    if not names:
        return "none needed (keyless endpoint)"
    found = first_credential(names, route.root)
    if found is not None:
        return f"{found[0]} (present)"
    optional = "" if credential_required(route) else "; optional"
    return f"none (reads {', then '.join(names)}{optional})"


def _claude_code_credential(route: ProviderRoute) -> tuple[str, str | None]:
    """Say whether the ``claude`` CLI is installed and logged in, never the account.

    Runs ``claude auth status --json``, which reads the local login.

    Returns:
        ``(credential line value, problem or None)``.
    """
    try:
        cli = claude_cli(route)
        login = claude_login(cli)
    except ProviderConfigError as exc:
        return "none (claude CLI unusable)", str(exc)
    if not login.logged_in:
        return (
            f"none ({cli} not logged in)",
            f"provider claude_code: {cli} is not logged in -- run '{cli} auth login'",
        )
    return f"claude login ({login.method}; {cli})", None


def _antigravity_credential(route: ProviderRoute) -> tuple[str, str | None]:
    """Say whether the ``agy`` CLI is installed and runnable, never any secret.

    Runs ``agy --version`` without contacting a model or forge.

    Returns:
        ``(credential line value, problem or None)``.
    """
    try:
        cli = antigravity_cli(route)
        version = antigravity_version(cli)
    except ProviderConfigError as exc:
        return "none (agy CLI unusable)", str(exc)
    return f"agy CLI ({version}; {cli})", None


def _presence(names: tuple[str, ...], root: Path) -> str:
    """``NAME=present|absent`` for each of ``names``, never a value."""
    return ", ".join(
        f"{name}={'present' if first_credential((name,), root) else 'absent'}" for name in names
    )


def provider_option_lines(root: Path, settings: Settings) -> list[str]:
    """One ``provider_option=`` line per provider route, with the credential names present.

    Lists every kind and preset (:data:`~repoach.providers.select.SELECTABLE`)
    so a user sees which one their environment already supports; nothing
    is called and no value is printed.

    Args:
        root: The project root (its env layers are consulted).
        settings: The resolved settings (the gateway URL and secret).

    Returns:
        The lines, in :data:`SELECTABLE` order.
    """
    lines: list[str] = []
    claude = shutil.which(DEFAULT_CLI)
    agy = shutil.which(DEFAULT_ANTIGRAVITY_CLI)
    for name in SELECTABLE:
        if name == "claude_code":
            detail = f"claude CLI {'at ' + claude if claude else 'not on PATH'}; login, no key"
        elif name == "antigravity":
            detail = f"agy CLI {'at ' + agy if agy else 'not on PATH'}; login or GEMINI_API_KEY"
        elif name == "gateway":
            url_state = "present" if settings.llm_proxy_base_url else "absent"
            secret = settings.llm_proxy_auth_token
            secret_state = (
                "present" if secret is not None and secret.get_secret_value() else "absent"
            )
            detail = f"{GATEWAY_URL_NAME}={url_state}, {GATEWAY_SECRET_NAME}={secret_state}"
        else:
            names = provider_credential_names(name)
            if name in PRESETS:
                where = PRESETS[name].base_url
            elif name == "gemini":
                where = GEMINI_DEFAULT_BASE
            elif name == "openai_compatible":
                where = "base_url from [provider].base_url / REPOACH_OPENAI_BASE_URL"
            else:
                where = "Messages API"
            keys = _presence(names, root) if names else "no key"
            if names and not provider_needs_key(name):
                keys += " (optional)"
            detail = f"{where}; {keys}"
        lines.append(f"provider_option={name} ({detail})")
    return lines


def _provider_report(
    resolved: ResolvedProjectConfig, settings: Settings, root: Path
) -> tuple[list[str], list[str], list[str]]:
    """Return the provider lines, the problems and the warnings ``doctor`` prints.

    The selected route first (``provider=``, ``provider_route=``,
    ``provider_credential=``), then :func:`provider_option_lines`.

    Args:
        resolved: The effective project configuration.
        settings: The resolved settings (the gateway URL and secret).
        root: The project root.

    Returns:
        ``(stdout lines, problems, stderr warnings)``.
    """
    route = resolve_route(root)
    url = settings.llm_proxy_base_url
    secret = settings.llm_proxy_auth_token
    lines: list[str] = []
    problems: list[str] = []
    warnings: list[str] = []
    if route.kind in DIRECT_KINDS:
        lines.append(f"provider={route.configured} ({resolved.source('provider.kind')})")
        lines.append(f"provider_route=direct ({route.label})")
        if route.kind == "claude_code":
            credential, problem = _claude_code_credential(route)
            lines.append(f"provider_credential={credential}")
            if problem is not None:
                problems.append(problem)
        elif route.kind == "antigravity":
            credential, problem = _antigravity_credential(route)
            lines.append(f"provider_credential={credential}")
            if problem is not None:
                problems.append(problem)
        else:
            if route.kind == "anthropic":
                lines.append(f"provider_credential={_anthropic_credential(root)}")
            else:
                lines.append(f"provider_credential={_named_credential(route)}")
            try:
                build_direct_provider(route, timeout_s=1.0)
            except ProviderConfigError as exc:
                problems.append(str(exc))
        lines.extend(provider_option_lines(root, settings))
        return lines, problems, warnings
    gateway_secret = (
        f"{GATEWAY_SECRET_NAME} (present)"
        if secret is not None and secret.get_secret_value()
        else f"none (reads {GATEWAY_SECRET_NAME})"
    )
    if url:
        lines.append(f"provider=gateway ({url})")
        lines.append(f"provider_route=gateway ({url})")
        lines.append(f"provider_credential={gateway_secret}")
    else:
        lines.append("provider=none")
        lines.append("provider_route=none")
        if route.configured:
            problems.append(
                f"provider gateway: {GATEWAY_URL_NAME} is not set -- set it in the environment "
                "or ~/.config/repoach/env (never in a project file)"
            )
        else:
            problems.append(NO_PROVIDER_MESSAGE)
    lines.extend(provider_option_lines(root, settings))
    return lines, problems, warnings


def budget_report(root: Path, settings: Settings) -> tuple[list[str], list[str], list[str]]:
    """Return the budget and Anthropic key lines ``doctor`` prints, the problems and the warnings (D4, D6).

    ``budget=`` names the setting (a budget of 0 refuses every metered
    call); ``anthropic_key_kind=`` names the kind of the Anthropic key the
    environment layer holds, never a character of it.  A user-level key
    without ``REPOACH_ANTHROPIC_WORKSPACE_ID`` is a warning, not a problem
    (SP-ANTHROPIC-BUDGET-GUARD amendment 0.11): it is sent without the
    header, which the API accepted on 2026-12-02.

    Args:
        root: The project root.
        settings: The resolved settings (the default table location).

    Returns:
        ``(stdout lines, problems, stderr warnings)``.
    """
    lines: list[str] = []
    problems: list[str] = []
    warnings: list[str] = []
    try:
        config = load_budget_config(root, Path(settings.db_path))
        state = budget_state(config)
    except (BudgetRefusedError, ProviderConfigError) as exc:
        lines.append(f"budget=unreadable ({type(exc).__name__})")
        problems.append(str(exc))
    else:
        if config.budget_usd == 0:
            lines.append(
                "budget=0 USD (every metered call is refused -- set REPOACH_BUDGET_USD "
                "or [budget].usd)"
            )
        else:
            line = render_budget_line(state, warn_ratio=config.warn_ratio)
            lines.append(f"budget={line}; on_exhausted={config.on_exhausted}")
    found = anthropic_credential(root)
    if found is not None:
        kind = key_kind(found[1])
        workspace = configured_env_value((WORKSPACE_ID_VAR,), root)
        note = f"; {WORKSPACE_ID_VAR} present" if workspace else ""
        lines.append(f"anthropic_key_kind={kind} ({found[0]}{note})")
        if kind == "user" and not workspace:
            warnings.append(USER_KEY_WARNING)
    return lines, problems, warnings


EXIT_UNUSABLE = 2
"""Exit code when the project, forge or provider is not usable."""


def project_root_or_exit(start: Path | None = None) -> Path:
    """Return the git toplevel of ``start`` or end the command with rc 2.

    Args:
        start: Directory to resolve from; defaults to the current
            working directory.

    Returns:
        The absolute git toplevel.

    Raises:
        typer.Exit: With code 2 after naming the directory on stderr,
            when it is not inside a git working tree or ``git`` is absent.
    """
    try:
        return require_project_root(start)
    except NotARepositoryError as exc:
        typer.echo(f"repoach: {exc}", err=True)
        raise typer.Exit(code=EXIT_UNUSABLE) from exc


def _binary_line(name: str) -> str:
    """Return the ``doctor`` line for one executable.

    Args:
        name: Executable name looked up on ``PATH``.

    Returns:
        ``<name>=<absolute path>`` or ``<name>=missing``.
    """
    found = shutil.which(name)
    return f"{name}={found if found is not None else 'missing'}"


_FORGE_BINARIES: dict[str, str] = {"github": "gh", "gitlab": "glab"}
"""CLI each forge is driven through."""


def _forge_status(resolved: ResolvedProjectConfig) -> tuple[str, str | None]:
    """Return the selected forge and whether it is usable here.

    Args:
        resolved: The project's resolved configuration.

    Returns:
        The ``forge=`` value (name, source, binary state) and, when the
        forge's CLI is missing, the problem to report.
    """
    name = resolved.forge
    source = resolved.source("repoach.forge")
    binary = _FORGE_BINARIES[name]
    if shutil.which(binary) is None:
        return (
            f"{name} ({source}; {binary} not on PATH)",
            f"{binary} not on PATH -- install it to use the {name} forge",
        )
    return f"{name} ({source}; {binary} found)", None


def auto_merge_report(root: Path, forge_name: str) -> tuple[list[str], list[str]]:
    """Report what the bot merge waits on, and every configuration problem.

    SP-AUTO-MERGE-WAITS-FOR-CHECKS-NOT-ITSELF G1/G2: a required check that
    no workflow of ``[auto_merge].rearm_workflows`` produces would strand
    every PR, and a check the forge enforces that the committed list lacks
    would make GitHub refuse merges the gate allowed. Judged only on a
    GitHub project that declares ``[auto_merge].required_checks`` or has a
    workflow to re-arm from; the forge's protection is read only when
    ``gh`` is on PATH.

    Returns:
        ``(lines, problems)``.
    """
    if forge_name != "github":
        return [], []
    produced = workflow_checks(root)
    declared = load_project_config(root).auto_merge.required_checks is not None
    if not declared and not any(w in produced for w in rearm_workflows(root)):
        return ["auto_merge.required_checks=(no re-arming workflow: not judged)"], []
    names = required_checks(root)
    lines = [f"auto_merge.required_checks={', '.join(names)}"]
    problems = list(unrearmed_checks(root, names))
    if shutil.which("gh") is not None:
        try:
            protection = select_forge(cwd=root).branch_protection(
                resolve_project_config(root).config.repoach.integration_branch
            )
        except ForgeError as exc:
            lines.append(f"auto_merge.forge_required=unreadable ({exc.message[:80]})")
        else:
            unlisted = [n for n in protection.required_checks if n not in names]
            if protection.readable and unlisted:
                problems.append(f"forge requires {unlisted} not in [auto_merge].required_checks")
    return lines, problems


def _command_line(name: str, value: str | None, builtin: str) -> str:
    """Return the ``commands.<name>=`` line of ``doctor --gates``."""
    if value is None:
        return f"commands.{name}=({builtin})"
    return f"commands.{name}={value or '(none: skipped)'}"


def print_gates(root: Path) -> None:
    """Print the gate configuration and the per-language verifier table.

    Args:
        root: The project root.

    Raises:
        typer.Exit: With code 2 when ``repoach.toml`` is malformed.
    """
    try:
        config: GatesConfig = load_gates_config(root)
    except ConfigError as exc:
        typer.echo(f"repoach: {exc}", err=True)
        raise typer.Exit(code=EXIT_UNUSABLE) from exc
    source = root / CONFIG_FILE_NAME
    typer.echo(f"gates_config={source if not config.builtin else 'builtin (no repoach.toml)'}")
    typer.echo(f"languages={','.join(sorted(lang.value for lang in config.languages))}")
    typer.echo(f"src_roots={','.join(config.src_roots) or '(anywhere)'}")
    typer.echo(f"test_roots={','.join(config.test_roots) or '(anywhere)'}")
    typer.echo(_command_line("lint", config.lint_cmd, "built-in ruff check + format"))
    typer.echo(_command_line("test", config.test_cmd, "built-in pytest -q tests/unit"))
    typer.echo(_command_line("gate", config.gate_cmd, "none"))
    typer.echo(f"commands.timeout_s={config.timeout_s}")
    typer.echo(f"arch.require_frontmatter={str(config.require_frontmatter).lower()}")
    max_judged, max_judged_source = resolve_refuter_max_judged(root)
    typer.echo(f"gates.refuter_max_judged={max_judged} ({max_judged_source})")
    header = f"{'language':<11} {'declared':<9} {'extensions':<24} {'selector':<8} verifiers"
    typer.echo(header)
    for row in availability_table(root, config):
        verifiers = "; ".join(f"{name}={state}" for name, state in row.verifiers) or "(none)"
        typer.echo(
            f"{row.language.value:<11} {'yes' if row.declared else 'no':<9} "
            f"{','.join(row.extensions):<24} {row.selector_kind or '-':<8} {verifiers}"
        )
        if row.declared:
            for binary, hint in missing_toolchain_install_hints(row.language):
                typer.echo(f"  {binary}_install=missing: {binary} -- install: {hint}")
    hint = node_install_hint(root)
    if hint is not None:
        typer.echo(f"node_install=node_modules absent -- run: {hint}")


def doctor(
    gates: bool = typer.Option(
        False, "--gates", help="Print the gate configuration and per-language verifier table."
    ),
    ci: bool = typer.Option(
        False,
        "--ci",
        help="Print the CI variables 'repoach ci review' would read and which are present.",
    ),
) -> None:
    """Print the resolved anchors, configuration, forge, provider and binaries.

    Every ``repoach.toml`` key is printed as ``config.<section>.<key>=<value>
    (<source>)``.  Exits 0 when the selected forge and provider are
    usable, 2 otherwise (including outside a git working tree or with an
    invalid ``repoach.toml``). With ``--gates`` prints the gate
    configuration and verifier table instead, exiting 0 unless
    ``repoach.toml`` is invalid. With ``--ci`` prints, by name only, the
    variables ``repoach ci review`` reads and whether each is present,
    then the CI, PR source, posting mode and provider mode it would use;
    it exits 0 and needs no git working tree (SP-UNIVERSAL-CI-ENTRY).

    Args:
        gates: Print the gate table instead of the anchors.
        ci: Print the CI variable table instead of the anchors.

    Raises:
        typer.Exit: With code 2 when anything required is unusable.
    """
    if ci:
        for line in ci_doctor_lines(os.environ):
            typer.echo(line)
        return
    root = project_root_or_exit()
    if gates:
        print_gates(root)
        return
    typer.echo(f"repoach={__version__}")
    typer.echo(f"project_root={root}")
    typer.echo(f"user_config_dir={user_config_dir()}")
    typer.echo(f"user_data_dir={user_data_dir()}")
    for env_file in _anchored_env_files(root):
        state = "present" if env_file.is_file() else "absent"
        typer.echo(f"env_file={env_file} ({state})")
    config_file = config_path(root)
    typer.echo(f"config_file={config_file} ({'present' if config_file.is_file() else 'absent'})")

    try:
        resolved = resolve_project_config(root)
    except ConfigError as exc:
        typer.echo("config=invalid")
        typer.echo(f"repoach: {exc}", err=True)
        raise typer.Exit(code=EXIT_UNUSABLE) from exc
    for dotted, value, source in effective_rows(resolved):
        note = _NONE_NOTES.get(dotted, UNDECLARED_COMMAND_NOTE)
        shown = f"<{note}>" if value is None else toml_value(value)
        typer.echo(f"config.{dotted}={shown} ({source})")

    problems: list[str] = []
    try:
        settings = Settings()
    except ValidationError as exc:
        typer.echo(f"settings=invalid ({exc.error_count()} error(s))")
        typer.echo(f"repoach: settings invalid: {exc}", err=True)
        raise typer.Exit(code=EXIT_UNUSABLE) from exc
    typer.echo(f"db_path={settings.db_path}")

    forge, forge_problem = _forge_status(resolved)
    typer.echo(f"forge={forge}")
    if forge_problem is not None:
        problems.append(forge_problem)
    merge_lines, merge_problems = auto_merge_report(root, resolved.forge)
    for line in merge_lines:
        typer.echo(line)
    problems.extend(merge_problems)

    provider_lines, provider_problems, provider_warnings = _provider_report(
        resolved, settings, root
    )
    for line in provider_lines:
        typer.echo(line)
    for warning in provider_warnings:
        typer.echo(f"repoach: {warning}", err=True)
    problems.extend(provider_problems)

    budget_lines, budget_problems, budget_warnings = budget_report(root, settings)
    for line in budget_lines:
        typer.echo(line)
    for warning in budget_warnings:
        typer.echo(f"repoach: {warning}", err=True)
    problems.extend(budget_problems)

    for name in DOCTOR_BINARIES:
        typer.echo(_binary_line(name))

    for problem in problems:
        typer.echo(f"repoach: {problem}", err=True)
    if problems:
        raise typer.Exit(code=EXIT_UNUSABLE)
