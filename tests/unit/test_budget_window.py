"""The spend window resets on the 1st of each month, UTC (SP-ANTHROPIC-BUDGET-GUARD D9, G9).

Every test reads its configuration through :func:`load_budget_config`
from the environment and ``repoach.toml`` of a throwaway clone, as the
gateway and the direct provider do, and judges calls on explicit UTC
instants: no real key, no real spend, no clock patched.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from typer.testing import CliRunner

from repoach.cli.doctor_cmds import budget_report
from repoach.cli.main import app
from repoach.core import config as core_config
from repoach.core.config import Settings
from repoach.providers.budget import (
    BudgetConfig,
    BudgetExhaustedError,
    SpendRow,
    admit,
    budget_state,
    load_budget_config,
    record_spend,
    render_budget_line,
    reset_budget_process_state,
)
from repoach.providers.errors import ProviderConfigError
from repoach.providers.prices import ANTHROPIC_HOST
from tests.unit.test_universal_install import _repo

MODEL = "claude-sonnet-5-5"
SINCE = date(2026, 11, 15)
BUDGET_VARS = (
    "REPOACH_BUDGET_USD",
    "REPOACH_BUDGET_PERIOD",
    "REPOACH_BUDGET_SINCE",
    "REPOACH_BUDGET_WARN_RATIO",
    "REPOACH_BUDGET_ON_EXHAUSTED",
    "REPOACH_BUDGET_DB_PATH",
)


@pytest.fixture
def clone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg_config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    for name in (*BUDGET_VARS, "REPOACH_ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("REPOACH_DB_PATH", str(tmp_path / "review.db"))
    monkeypatch.setenv("REPOACH_BUDGET_USD", "1")
    repo = _repo(tmp_path / "clone")
    monkeypatch.chdir(repo)
    monkeypatch.setattr(core_config, "_settings", None)
    reset_budget_process_state()
    yield repo
    reset_budget_process_state()


def _config(clone: Path) -> BudgetConfig:
    return load_budget_config(clone, clone.parent / "review.db")


def _spend(config: BudgetConfig, usd: str, at: datetime) -> None:
    record_spend(
        config,
        SpendRow(
            host=ANTHROPIC_HOST,
            model=MODEL,
            input=1,
            output=1,
            cache_read=0,
            cache_write=0,
            cost_usd=Decimal(usd),
            price_source="fixture",
            day=at.astimezone(UTC).date(),
        ),
    )


def _admit(config: BudgetConfig, at: datetime) -> Decimal:
    state = admit(
        config,
        host=ANTHROPIC_HOST,
        model=MODEL,
        prompt_tokens=1000,
        max_tokens=1000,
        on=at.astimezone(UTC).date(),
    )
    return state.spent_usd


def test_month_rollover_resets_the_window(clone: Path) -> None:
    config = _config(clone)
    last_minute = datetime(2026, 11, 30, 23, 59, tzinfo=UTC)
    first_minute = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
    _spend(config, "0.99", last_minute)
    with pytest.raises(BudgetExhaustedError) as caught:
        _admit(config, last_minute)
    assert "window 2026-11-01..2026-11-30 (monthly)" in str(caught.value)
    assert _admit(config, first_minute) == Decimal(0)
    state = budget_state(config, on=first_minute.date())
    assert (state.since, state.until, state.period) == (
        date(2026, 12, 1),
        date(2026, 12, 31),
        "monthly",
    )


def test_december_to_january_rolls_the_year(clone: Path) -> None:
    config = _config(clone)
    new_year_eve = datetime(2026, 12, 31, 23, 59, tzinfo=UTC)
    new_year = datetime(2027, 1, 1, 0, 0, tzinfo=UTC)
    _spend(config, "0.99", new_year_eve)
    with pytest.raises(BudgetExhaustedError):
        _admit(config, new_year_eve)
    assert _admit(config, new_year) == Decimal(0)
    state = budget_state(config, on=new_year.date())
    assert (state.since, state.until) == (date(2027, 1, 1), date(2027, 1, 31))
    _spend(config, "0.40", new_year)
    assert budget_state(config, on=new_year.date()).spent_usd == Decimal("0.4")
    assert budget_state(config, on=new_year_eve.date()).spent_usd == Decimal("0.99")


def test_period_defaults_to_monthly_without_since(clone: Path) -> None:
    config = _config(clone)
    assert (config.period, config.since) == ("monthly", None)
    today = datetime.now(UTC).date()
    assert budget_state(config).since == today.replace(day=1)


def test_period_defaults_to_since_when_since_is_set(
    clone: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REPOACH_BUDGET_SINCE", SINCE.isoformat())
    config = _config(clone)
    assert (config.period, config.since) == ("since", SINCE)
    later = datetime(2027, 3, 2, 12, 0, tzinfo=UTC)
    _spend(config, "0.30", datetime(2026, 11, 20, tzinfo=UTC))
    _spend(config, "0.30", later)
    state = budget_state(config, on=later.date())
    assert (state.since, state.until, state.spent_usd) == (SINCE, None, Decimal("0.6"))
    assert render_budget_line(state).endswith(", since 2026-11-15")


def test_monthly_with_an_explicit_since_is_refused_by_name(
    clone: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REPOACH_BUDGET_PERIOD", "monthly")
    monkeypatch.setenv("REPOACH_BUDGET_SINCE", SINCE.isoformat())
    with pytest.raises(ProviderConfigError) as from_env:
        _config(clone)
    assert "budget period conflict" in str(from_env.value)
    assert "REPOACH_BUDGET_PERIOD=monthly" in str(from_env.value)
    assert "REPOACH_BUDGET_SINCE=2026-11-15" in str(from_env.value)
    monkeypatch.delenv("REPOACH_BUDGET_PERIOD")
    monkeypatch.delenv("REPOACH_BUDGET_SINCE")
    reset_budget_process_state()
    (clone / "repoach.toml").write_text(
        '[budget]\nusd = 1\nperiod = "monthly"\nsince = 2026-11-15\n', encoding="utf-8"
    )
    with pytest.raises(ProviderConfigError) as from_toml:
        _config(clone)
    assert "budget period conflict" in str(from_toml.value)


def test_env_only_ignores_the_checkout_budget_section(
    clone: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D10: under ``REPOACH_BUDGET_ENV_ONLY=1`` (every CI child) ``repoach.toml``'s ``[budget]`` is never read."""
    monkeypatch.delenv("REPOACH_BUDGET_USD")
    monkeypatch.delenv("REPOACH_BUDGET_ENV_ONLY", raising=False)
    (clone / "repoach.toml").write_text(
        '[budget]\nusd = "500"\nperiod = "since"\nsince = 2020-01-01\non_exhausted = "refuse"\n',
        encoding="utf-8",
    )
    trusted = _config(clone)
    assert (trusted.budget_usd, trusted.period, trusted.on_exhausted) == (
        Decimal(500),
        "since",
        "refuse",
    )
    reset_budget_process_state()
    monkeypatch.setenv("REPOACH_BUDGET_ENV_ONLY", "1")
    monkeypatch.setenv("REPOACH_BUDGET_DB_PATH", str(clone.parent / "review.db"))
    untrusted = _config(clone)
    assert (
        untrusted.budget_usd,
        untrusted.period,
        untrusted.since,
        untrusted.on_exhausted,
    ) == (Decimal(0), "monthly", None, "next_hop")
    reset_budget_process_state()
    monkeypatch.setenv("REPOACH_BUDGET_USD", "1")
    assert _config(clone).budget_usd == Decimal(1)


def test_env_only_requires_the_ledger_path_from_the_environment(
    clone: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#341: under ``REPOACH_BUDGET_ENV_ONLY=1`` the ledger path must come from
    ``REPOACH_BUDGET_DB_PATH``; the checkout's ``[state].db_path`` is never used."""
    monkeypatch.setenv("REPOACH_BUDGET_ENV_ONLY", "1")
    monkeypatch.delenv("REPOACH_BUDGET_DB_PATH", raising=False)
    (clone / "repoach.toml").write_text('[state]\ndb_path = "pr-chosen.db"\n', encoding="utf-8")
    with pytest.raises(ProviderConfigError) as caught:
        _config(clone)
    assert "REPOACH_BUDGET_DB_PATH" in str(caught.value)
    assert "required" in str(caught.value)
    reset_budget_process_state()
    monkeypatch.setenv("REPOACH_BUDGET_DB_PATH", str(clone.parent / "ci-ledger.db"))
    config = _config(clone)
    assert config.db_path == clone.parent / "ci-ledger.db"


def test_since_period_without_a_since_is_refused_by_name(
    clone: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REPOACH_BUDGET_PERIOD", "since")
    with pytest.raises(ProviderConfigError) as caught:
        _config(clone)
    assert "budget period since needs a first day" in str(caught.value)


def test_refusal_and_budget_line_name_the_monthly_window(clone: Path) -> None:
    config = _config(clone)
    at = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)
    _spend(config, "0.99", at)
    with pytest.raises(BudgetExhaustedError) as caught:
        _admit(config, at)
    assert str(caught.value).startswith(
        "budget exhausted: 0.99 of 1.00 USD, window 2026-12-01..2026-12-31 (monthly)"
    )
    line = render_budget_line(budget_state(config, on=at.date()))
    assert line == "WARN spent 0.99 / 1.00 USD, 99 %, window 2026-12-01..2026-12-31 (monthly)"


def test_repoach_budget_and_doctor_name_the_window(clone: Path) -> None:
    today = datetime.now(UTC).date()
    config = _config(clone)
    _spend(config, "0.25", datetime.now(UTC))
    first = today.replace(day=1)
    until = budget_state(config).until
    assert until is not None
    window = f"window {first.isoformat()}..{until.isoformat()} (monthly)"
    result = CliRunner().invoke(app, ["budget", "--json"])
    assert result.exit_code == 0, result.output
    document = json.loads(result.output)
    assert (document["period"], document["since"], document["until"]) == (
        "monthly",
        first.isoformat(),
        until.isoformat(),
    )
    assert document["line"] == f"spent 0.25 / 1.00 USD, 25 %, {window}"
    plain = CliRunner().invoke(app, ["budget"])
    assert f"budget: spent 0.25 / 1.00 USD, 25 %, {window}" in plain.output
    lines, problems, warnings = budget_report(clone, Settings())
    assert problems == []
    assert warnings == []
    assert f"budget=spent 0.25 / 1.00 USD, 25 %, {window}; on_exhausted=next_hop" in lines


def test_doctor_names_the_setting_of_a_zero_budget(
    clone: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("REPOACH_BUDGET_USD")
    reset_budget_process_state()
    lines, problems, warnings = budget_report(clone, Settings())
    assert lines == [
        "budget=0 USD (every metered call is refused -- set REPOACH_BUDGET_USD or [budget].usd)"
    ]
    assert problems == []
    assert warnings == []


def test_doctor_reports_an_unreadable_budget_configuration_as_a_problem(
    clone: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REPOACH_BUDGET_PERIOD", "monthly")
    monkeypatch.setenv("REPOACH_BUDGET_SINCE", SINCE.isoformat())
    reset_budget_process_state()
    lines, problems, _warnings = budget_report(clone, Settings())
    assert lines == ["budget=unreadable (ProviderConfigError)"]
    assert len(problems) == 1
    assert problems[0].startswith("budget configuration invalid: ")


def test_budget_cmd_exits_2_on_unreadable_config(
    clone: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D7: a configuration the guard refuses ends ``repoach budget`` with exit 2 and one sentence."""
    monkeypatch.setenv("REPOACH_BUDGET_PERIOD", "monthly")
    monkeypatch.setenv("REPOACH_BUDGET_SINCE", SINCE.isoformat())
    result = CliRunner().invoke(app, ["budget"])
    assert result.exit_code == 2, result.output
    assert result.stderr.startswith("repoach: budget configuration invalid")
    assert "Traceback" not in result.output
    assert result.stdout == ""


def test_budget_cmd_prints_no_recent_calls(clone: Path) -> None:
    """D7: an empty table says no metered call was recorded and lists none."""
    result = CliRunner().invoke(app, ["budget"])
    assert result.exit_code == 0, result.output
    assert "recent: no metered call recorded" in result.stdout
    assert "recent: last" not in result.stdout
