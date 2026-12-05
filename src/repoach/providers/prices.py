"""List prices per provider and model, read from the vendors' pages on a stated day (SP-USAGE-LEDGER G2).

Every row names the page it was read from and the day it was read
(:data:`PRICES_READ_ON`); nothing is fetched at runtime (NG3).  A row
whose vendor announced an end date carries ``valid_until``: after it the
row prices nothing and the call counts as unpriced, never at a guessed
new price.

Token semantics are the Messages API's, which every route reports
(:class:`~repoach.llm_proxy.api.models.agent_v1.Usage`): ``input`` is the
uncached prompt, ``cache_read`` and ``cache_write`` are apart.

* ``claude_code`` bills a subscription: :data:`SUBSCRIPTION_PROVIDERS`,
  cost always None, shown as ``subscription (tokens only)`` (NG2).
* ``ollama`` runs on the user's machine: :data:`SELF_HOSTED_PROVIDERS`,
  cost 0 whatever the model.
* the gateway and any (host, model) absent here: cost None, shown
  as unpriced.

A row is keyed on the **host** the call reached, not on the provider
name: a list price is the vendor's own endpoint's.  An
``openai_compatible`` route at another host, an Anthropic proxy
(``REPOACH_ANTHROPIC_BASE_URL``), or a preset with no row is unpriced
("cannot say"), never billed at a vendor's list price it did not pay.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from pydantic import BaseModel, ConfigDict

PRICES_READ_ON = date(2026, 11, 15)
"""The day the newest rows below were read from their vendor page; older rows keep their own ``read_on``."""

PREVIOUS_READ_ON = date(2026, 10, 21)
"""The day the rows written before the current Anthropic generation were read."""

STALE_AFTER_DAYS = 90
"""A table read longer ago than this is printed with ``may be stale``."""

ANTHROPIC_HOST = "api.anthropic.com"
OPENAI_HOST = "api.openai.com"
GEMINI_HOST = "generativelanguage.googleapis.com"

ANTHROPIC_PRICING_URL = "https://platform.claude.com/docs/en/about-claude/pricing"
OPENAI_PRICING_URL = "https://developers.openai.com/api/docs/pricing"
GEMINI_PRICING_URL = "https://ai.google.dev/gemini-api/docs/pricing"

SUBSCRIPTION_PROVIDERS: frozenset[str] = frozenset({"claude_code", "antigravity"})
"""Providers billed by a subscription: tokens are recorded, a cost never is."""

SELF_HOSTED_PROVIDERS: frozenset[str] = frozenset({"ollama"})
"""Providers that run on the user's own machine: cost 0 for every model."""

_MILLION = Decimal(1_000_000)


class PriceRow(BaseModel):
    """List price of one model, USD per million tokens.

    Attributes:
        provider: The vendor, for display (``anthropic``, ``openai``, ``gemini``).
        host: The API host the price applies to; the lookup key with ``model``.
        model: The model id exactly as sent.
        input_per_mtok: Uncached prompt tokens.
        output_per_mtok: Completion tokens.
        cache_write_per_mtok: Prompt-cache writes; None when the vendor
            lists none (counted at the input price).
        cache_read_per_mtok: Prompt-cache hits; None when the vendor lists
            none (counted at the input price).
        source_url: The page the row was read from.
        read_on: The day it was read.
        valid_until: Last day of a price the vendor announced as temporary.
    """

    model_config = ConfigDict(frozen=True)

    provider: str
    host: str
    model: str
    input_per_mtok: Decimal
    output_per_mtok: Decimal
    cache_write_per_mtok: Decimal | None = None
    cache_read_per_mtok: Decimal | None = None
    source_url: str
    read_on: date
    valid_until: date | None = None

    @property
    def source(self) -> str:
        """``provider/model read <date>``: what a usage row cites as its price."""
        return f"{self.provider}/{self.model} read {self.read_on.isoformat()}"


def _anthropic(
    model: str, inp: str, cw: str, cr: str, out: str, *, read_on: date = PREVIOUS_READ_ON
) -> PriceRow:
    return PriceRow(
        provider="anthropic",
        host=ANTHROPIC_HOST,
        model=model,
        input_per_mtok=Decimal(inp),
        output_per_mtok=Decimal(out),
        cache_write_per_mtok=Decimal(cw),
        cache_read_per_mtok=Decimal(cr),
        source_url=ANTHROPIC_PRICING_URL,
        read_on=read_on,
    )


def _openai(model: str, inp: str, cr: str, out: str) -> PriceRow:
    return PriceRow(
        provider="openai",
        host=OPENAI_HOST,
        model=model,
        input_per_mtok=Decimal(inp),
        output_per_mtok=Decimal(out),
        cache_read_per_mtok=Decimal(cr),
        source_url=OPENAI_PRICING_URL,
        read_on=PREVIOUS_READ_ON,
    )


def _gemini(model: str, inp: str, cr: str, out: str, until: date | None = None) -> PriceRow:
    return PriceRow(
        provider="gemini",
        host=GEMINI_HOST,
        model=model,
        input_per_mtok=Decimal(inp),
        output_per_mtok=Decimal(out),
        cache_read_per_mtok=Decimal(cr),
        source_url=GEMINI_PRICING_URL,
        read_on=PREVIOUS_READ_ON,
        valid_until=until,
    )


PRICES: tuple[PriceRow, ...] = (
    _anthropic("claude-opus-5-5", "4", "5.00", "0.20", "20", read_on=PRICES_READ_ON),
    _anthropic("claude-sonnet-5-5", "2", "2.50", "0.20", "10", read_on=PRICES_READ_ON),
    _anthropic("claude-fable-5-1", "10", "12.50", "0.25", "50", read_on=PRICES_READ_ON),
    _anthropic("claude-opus-5", "5", "6.25", "0.50", "25"),
    _anthropic("claude-sonnet-5", "2", "2.50", "0.20", "10"),
    _anthropic("claude-haiku-4-5", "1", "1.25", "0.10", "5"),
    _openai("gpt-6-astra", "10.00", "1.00", "50.00"),
    _openai("gpt-6.1-sol", "2.00", "0.10", "10.00"),
    _openai("gpt-6-luna", "0.10", "0.01", "0.50"),
    _gemini("gemini-3.8-flash", "0.75", "0.075", "3.75", until=date(2026, 12, 31)),
    _gemini("gemini-2.5-pro", "1.25", "0.125", "10.00"),
    _gemini("gemini-2.5-flash", "0.30", "0.03", "2.50"),
    _gemini("gemini-2.5-flash-lite", "0.10", "0.01", "0.40"),
)
"""Standard-tier list prices.  Anthropic: base input, 5-minute cache write,
cache hit, output; ``claude-opus-5-5``, ``claude-sonnet-5-5`` and
``claude-fable-5-1`` read on 2026-11-15 from :data:`ANTHROPIC_PRICING_URL`
(SP-ANTHROPIC-BUDGET-GUARD D5); ``claude-haiku-5-5`` has no row, since the
page lists no cache prices for it and the budget guard refuses an unpriced
model rather than guess one.  OpenAI: input, cached input, output.  Gemini: paid
tier, prompts up to 200k tokens, text input, context caching, output;
``gemini-3.8-flash`` is listed at this price through 2026-12-31."""

_BY_KEY: dict[tuple[str, str], PriceRow] = {(row.host, row.model): row for row in PRICES}


def price_row(host: str, model: str, *, on: date) -> PriceRow | None:
    """Return the row pricing ``model`` at API host ``host`` on day ``on``, else None."""
    row = _BY_KEY.get((host, model))
    if row is None or (row.valid_until is not None and on > row.valid_until):
        return None
    return row


class CallCost(BaseModel):
    """The cost estimate of one call.

    Attributes:
        cost_usd: USD, None when the call is unpriced or on a subscription.
        price_source: The row used (:attr:`PriceRow.source`), ``self-hosted``,
            or None.
        subscription: True when the provider bills a subscription.
    """

    model_config = ConfigDict(frozen=True)

    cost_usd: Decimal | None
    price_source: str | None
    subscription: bool = False


def price_call(
    provider: str,
    model: str,
    *,
    host: str,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int,
    on: date,
) -> CallCost:
    """Estimate one call's cost from :data:`PRICES`.

    Args:
        provider: The route label (decides subscription and self-hosted).
        model: The model id as sent.
        host: The API host the call reached (the price lookup key).
        input_tokens: Uncached prompt tokens.
        output_tokens: Completion tokens.
        cache_read_tokens: Prompt-cache hits.
        cache_write_tokens: Prompt-cache writes.
        on: The day of the call (a temporary price ends with ``valid_until``).

    Returns:
        The estimate; ``cost_usd`` is None on a subscription and for a
        model with no row.
    """
    if provider in SUBSCRIPTION_PROVIDERS:
        return CallCost(cost_usd=None, price_source=None, subscription=True)
    if provider in SELF_HOSTED_PROVIDERS:
        return CallCost(cost_usd=Decimal(0), price_source="self-hosted")
    row = price_row(host, model, on=on)
    if row is None:
        return CallCost(cost_usd=None, price_source=None)
    cache_read = (
        row.cache_read_per_mtok if row.cache_read_per_mtok is not None else row.input_per_mtok
    )
    cache_write = (
        row.cache_write_per_mtok if row.cache_write_per_mtok is not None else row.input_per_mtok
    )
    total = (
        Decimal(input_tokens) * row.input_per_mtok
        + Decimal(output_tokens) * row.output_per_mtok
        + Decimal(cache_read_tokens) * cache_read
        + Decimal(cache_write_tokens) * cache_write
    ) / _MILLION
    return CallCost(cost_usd=total, price_source=row.source)


def prices_stale(today: date) -> bool:
    """True when :data:`PRICES_READ_ON` is more than :data:`STALE_AFTER_DAYS` before ``today``."""
    return (today - PRICES_READ_ON).days > STALE_AFTER_DAYS


__all__ = [
    "ANTHROPIC_HOST",
    "GEMINI_HOST",
    "PREVIOUS_READ_ON",
    "PRICES",
    "PRICES_READ_ON",
    "SELF_HOSTED_PROVIDERS",
    "STALE_AFTER_DAYS",
    "SUBSCRIPTION_PROVIDERS",
    "CallCost",
    "PriceRow",
    "price_call",
    "price_row",
    "prices_stale",
]
