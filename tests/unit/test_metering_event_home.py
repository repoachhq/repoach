"""METERING_EVENT has one neutral home below both api and routing (SP-METERING-EVENT-HOME, #344).

The routing budget guard emits the event and the api dispatcher reads
it back; both import the constant from ``llm_proxy.metering`` so no
layer imports upward to reach it.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

from repoach.llm_proxy import metering
from repoach.llm_proxy.api import agent_dispatcher
from repoach.llm_proxy.api.models import agent_v1
from repoach.llm_proxy.routing import budget_gate

SRC = Path(__file__).resolve().parents[2] / "src" / "repoach" / "llm_proxy"


def test_the_event_name_lives_in_the_metering_module() -> None:
    assert metering.METERING_EVENT == "repoach_metering"
    assert metering.__all__ == ["METERING_EVENT"]


def test_both_layers_import_the_same_constant_from_the_metering_module() -> None:
    assert budget_gate.METERING_EVENT is metering.METERING_EVENT
    assert agent_dispatcher.METERING_EVENT is metering.METERING_EVENT


def test_the_api_wire_models_no_longer_define_the_event() -> None:
    assert not hasattr(agent_v1, "METERING_EVENT")


def test_routing_does_not_import_the_api_layer_at_module_level() -> None:
    tree = ast.parse((SRC / "routing" / "budget_gate.py").read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            imported.add(node.module)
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
    api_imports = sorted(m for m in imported if m.startswith("repoach.llm_proxy.api"))
    assert api_imports == []


def test_the_sse_framing_still_uses_the_shared_constant() -> None:
    event = budget_gate.metering_event(cost_usd="0.02", served_by="anthropic", note=None)
    head, _, data = event.partition("\n")
    assert head == f"event: {metering.METERING_EVENT}"
    payload = json.loads(data.removeprefix("data: "))
    assert payload == {"type": "repoach_metering", "cost_usd": "0.02", "served_by": "anthropic"}
