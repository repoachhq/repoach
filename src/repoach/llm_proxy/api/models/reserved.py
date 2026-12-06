"""Reserved gateway SSE event vocabulary (SP-STRIP-RESERVED-EVENTS).

The event types only the gateway itself may emit on a stream: the budget
guard's metering event and the terminal ``error`` types of a metered hop
refused under ``on_exhausted = refuse``. An upstream carrying them is
forged, so the walk strips them at the stream boundary
(:func:`repoach.llm_proxy.api._failover.strip_reserved_events`).

This module is a dependency-free leaf on purpose: both the transport
helpers (:mod:`repoach.llm_proxy.api._failover`) and the agent schema
(:mod:`repoach.llm_proxy.api.models.agent_v1`) import it at top level
without a cycle.
"""

METERING_EVENT = "repoach_metering"
"""The SSE event the gateway's budget guard adds to a stream; :class:`repoach.llm_proxy.api.models.agent_v1.Metering` is its payload."""


GATEWAY_ERROR_TYPES: frozenset[str] = frozenset(
    {"budget_exhausted", "unpriced_model", "budget_ledger_unwritable"}
)
"""Reserved ``error`` types the gateway itself emits on a stream (a metered hop
refused under ``on_exhausted = refuse``). An upstream carrying them is forged:
the walk drops the event instead of relaying it (SP-STRIP-RESERVED-EVENTS)."""
