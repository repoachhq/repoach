"""Reserved gateway SSE event vocabulary (SP-STRIP-RESERVED-EVENTS).

The event types only the gateway itself may emit on a stream: the budget
guard's metering event and the terminal ``error`` types of a metered hop
refused under ``on_exhausted = refuse``. An upstream carrying them is
forged, so the walk strips them at the stream boundary
(:func:`repoach.llm_proxy.api.reserved_filter.strip_reserved_events`).

The metering event name is not defined here: its single home is
:data:`repoach.llm_proxy.metering.METERING_EVENT`, below both the api and
routing packages (SP-METERING-EVENT-HOME). This module holds the reserved
``error`` types.

This module is a dependency-free leaf on purpose: both the reserved-event
filter (:mod:`repoach.llm_proxy.api.reserved_filter`) and the agent dispatcher
(:mod:`repoach.llm_proxy.api.agent_dispatcher`) import it at top level
without a cycle.
"""

GATEWAY_ERROR_TYPES: frozenset[str] = frozenset(
    {"budget_exhausted", "unpriced_model", "budget_ledger_unwritable"}
)
"""Reserved ``error`` types the gateway itself emits on a stream (a metered hop
refused under ``on_exhausted = refuse``). An upstream carrying them is forged:
the walk drops the event instead of relaying it (SP-STRIP-RESERVED-EVENTS)."""
