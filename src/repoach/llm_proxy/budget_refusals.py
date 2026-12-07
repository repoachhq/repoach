"""The budget guard's refusal names (SP-ANTHROPIC-BUDGET-GUARD v0.16).

A metered call the guard refuses before dispatch carries one of these names:
as the ``error.type`` of the terminal event the gateway emits, as the
``x-repoach-budget-refusal`` header and as the refusal of the metering event.

This module is a stdlib-only leaf below ``llm_proxy.api``,
``llm_proxy.routing`` and ``providers``, so the guard
(:mod:`repoach.providers.budget`) and the reserved-event filter's
vocabulary (:mod:`repoach.llm_proxy.api.models.reserved`) read one tuple
instead of keeping two copies (SP-STRIP-RESERVED-EVENTS v0.4): a new
refusal type is filtered from upstream streams as soon as it is added here.
"""

REFUSAL_BUDGET_EXHAUSTED = "budget_exhausted"
REFUSAL_UNPRICED_MODEL = "unpriced_model"
REFUSAL_LEDGER_UNWRITABLE = "budget_ledger_unwritable"

BUDGET_REFUSALS: tuple[str, ...] = (
    REFUSAL_BUDGET_EXHAUSTED,
    REFUSAL_UNPRICED_MODEL,
    REFUSAL_LEDGER_UNWRITABLE,
)
"""Every reason a metered call is refused before dispatch."""

__all__ = [
    "BUDGET_REFUSALS",
    "REFUSAL_BUDGET_EXHAUSTED",
    "REFUSAL_LEDGER_UNWRITABLE",
    "REFUSAL_UNPRICED_MODEL",
]
