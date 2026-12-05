"""Tests for Gemini spend metering under the budget guard (SP-PROXY-GEMINI-PROVIDER, #353)."""

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from repoach.providers.budget import (
    METERED_PROVIDERS,
    BudgetConfig,
    BudgetExhaustedError,
    SpendRow,
    admit,
    price_spend,
    record_spend,
)
from repoach.providers.prices import GEMINI_HOST, price_row


def test_gemini_is_in_metered_providers() -> None:
    """AC: gemini is recognized as a metered provider under the budget guard."""
    assert "gemini" in METERED_PROVIDERS
    assert "anthropic" in METERED_PROVIDERS


def test_gemini_models_are_priced() -> None:
    """AC: Gemini standard models resolve pricing rows."""
    row = price_row(GEMINI_HOST, "gemini-2.5-pro", on=date.today())
    assert row is not None
    assert row.provider == "gemini"
    assert row.input_per_mtok == Decimal("1.25")
    assert row.output_per_mtok == Decimal("10.00")

    row_flash = price_row(GEMINI_HOST, "gemini-3.8-flash", on=date.today())
    assert row_flash is not None
    assert row_flash.input_per_mtok == Decimal("0.75")


def test_gemini_spend_calculation() -> None:
    """AC: Gemini token usage is accurately priced via price_spend."""
    row = price_spend(
        host=GEMINI_HOST,
        model="gemini-2.5-pro",
        input_tokens=1000,
        output_tokens=500,
        cache_read_tokens=0,
        cache_write_tokens=0,
        on=date.today(),
        run_id=None,
    )
    # 1000 input = 0.00125, 500 output = 0.005 -> 0.00625
    assert row.cost_usd == Decimal("0.00625")
    assert row.host == GEMINI_HOST
    assert row.model == "gemini-2.5-pro"


def test_gemini_call_refused_when_budget_exhausted(tmp_path: Path) -> None:
    """AC: When spend reaches or exceeds the budget, gemini calls are refused."""
    db_path = tmp_path / "spend.db"
    config = BudgetConfig(
        budget_usd=Decimal("0.05"),
        since=date.today(),
        db_path=db_path,
    )
    state = admit(
        config,
        host=GEMINI_HOST,
        model="gemini-2.5-pro",
        prompt_tokens=100,
        max_tokens=100,
        on=date.today(),
    )
    assert state.spent_usd == Decimal("0")

    row = SpendRow(
        day=date.today(),
        host=GEMINI_HOST,
        model="gemini-2.5-pro",
        input=10000,
        output=5000,
        cache_read=0,
        cache_write=0,
        cost_usd=Decimal("0.06"),
        price_source="https://ai.google.dev/gemini-api/docs/pricing",
    )
    record_spend(config, row)

    with pytest.raises(BudgetExhaustedError):
        admit(
            config,
            host=GEMINI_HOST,
            model="gemini-2.5-pro",
            prompt_tokens=100,
            max_tokens=100,
            on=date.today(),
        )
