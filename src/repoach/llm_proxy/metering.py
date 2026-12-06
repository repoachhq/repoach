"""Wire-level metering constants for the capability gateway (SP-METERING-EVENT-HOME).

This module sits below both ``llm_proxy.api`` and ``llm_proxy.routing``:
the routing budget guard emits the event on a stream and the api
dispatcher reads it back, so neither layer imports the other to reach
the constant (#344).
"""

METERING_EVENT = "repoach_metering"
"""The SSE event the gateway's budget guard adds to a stream; :class:`Metering` (``api.models.agent_v1``) is its payload."""

__all__ = ["METERING_EVENT"]
