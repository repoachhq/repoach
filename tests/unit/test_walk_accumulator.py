"""Unit tests for SP-WALK-ACCUMULATOR.

``ClaudeProxyService._walk_chain`` used to thread ``metering_events``,
``retry_events`` and ``first_refusal`` by hand through its body;
``_WalkAccumulator`` now owns them for one walk. These tests pin the
accumulator's contract — keep ignores ``None``, only the first refusal
is remembered, iteration follows settlement order — and the structural
acceptance of issue #345: the walk keeps no hand-threaded event list.
"""

from __future__ import annotations

import inspect

from repoach.llm_proxy.api import services
from repoach.llm_proxy.api.services import ClaudeProxyService, _WalkAccumulator


class _FakeRefusal:
    """A minimal GuardRefusal stand-in for the first-refusal semantics."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        self.refuse = False

    def stop_message(self) -> str:
        return self.reason

    def fallback_event(self, served_by: str, provider_id: str, *, dispatch_id: str) -> str:
        return f"fallback:{self.reason}:{served_by}"


def test_keep_ignores_none_and_appends_strings() -> None:
    acc = _WalkAccumulator()
    acc.keep(None)
    acc.keep("event-1")
    acc.keep("event-2")
    assert list(acc) == ["event-1", "event-2"]


def test_note_refusal_keeps_only_first() -> None:
    acc = _WalkAccumulator()
    first = _FakeRefusal("budget_exhausted")
    second = _FakeRefusal("unpriced_model")
    acc.note_refusal(first)
    acc.note_refusal(second)
    assert acc.first_refusal is first


def test_iteration_order_matches_settlement_order() -> None:
    acc = _WalkAccumulator()
    acc.keep("primary")
    acc.keep("retry")
    acc.keep("final")
    assert list(acc) == ["primary", "retry", "final"]


def test_walk_chain_keeps_no_hand_threaded_event_list() -> None:
    source = inspect.getsource(ClaudeProxyService._walk_chain)
    assert "metering_events: list[str]" not in source
    assert "first_refusal: GuardRefusal | None = None" not in source
    assert "_keep_event(" not in source
    assert not hasattr(services, "_keep_event")


def test_retry_with_more_budget_takes_accumulator_not_event_list() -> None:
    params = inspect.signature(ClaudeProxyService._retry_with_more_budget).parameters
    assert "metering_events" not in params
    assert "acc" in params
