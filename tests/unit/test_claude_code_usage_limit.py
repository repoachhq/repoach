"""A Claude Code usage limit is ``subscription_exhausted``, held until it resets, and named (SP-SUBSCRIPTION-LIMIT-IS-NAMED).

On 2026-11-15 a Claude Max five-hour window ran out: the ``claude`` CLI
answered every request with its usage-limit result, the gateway read it
as ``provider_error``, struck each ``claude_code`` ref three times and
quarantined them for six hours, and ``review:gate`` stayed red long after
the window had reset.

The answers replayed here are real: ``tests/fixtures/claude_code/usage_limit.json``
holds a five-hour and a weekly answer taken from the CLI's own
transcripts of the gateway's runs, redacted (ids, paths, timestamps,
account fields dropped; the reset replaced by a synthetic epoch in UTC,
see the spec's redaction rule). No test reads the clock: the breaker's
wall clock is pinned to a moment before each answer's synthetic reset,
so every test runs the same on any machine, account and day. The
negative wordings come from the CLI 2.1.321 binary's own strings. The
boundary faked is the ``claude`` subprocess; the proxy app, its
failover, breaker and gateway dispatcher, the ``ProxyGatewayClient``,
the agent loop, the reviewer, ``/health`` and ``chain-status`` run
unchanged.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from repoach.agent_engine.agent_loop import AgentLoop
from repoach.agent_engine.transport_window import configured_transport_window_s
from repoach.cli.chain_status import _build_breaker_lines
from repoach.llm.capability import CapabilityTier
from repoach.llm_proxy.api.services import ClaudeProxyService, _classify_failover_reason
from repoach.llm_proxy.config import settings as settings_module
from repoach.llm_proxy.config.settings import Settings
from repoach.llm_proxy.providers.base import ProviderConfig
from repoach.llm_proxy.providers.claude_code.client import ClaudeCodeProvider, cli_result_error
from repoach.llm_proxy.providers.claude_code.usage_limit import (
    DEFAULT_HOLD_S,
    MAX_HOLD_S,
    RESET_SKEW_S,
    USAGE_LIMIT_API_ERROR,
    configured_default_hold_s,
    hold_sentence,
    is_usage_limit,
    parse_usage_limit,
)
from repoach.llm_proxy.providers.exceptions import ProviderError, SubscriptionLimitError
from repoach.llm_proxy.routing import get_breaker, reset_breaker, status_line
from repoach.llm_proxy.routing.breaker import SUBSCRIPTION_EXHAUSTED, wall_clock
from repoach.llm_proxy.routing.refs import ModelRef
from repoach.project.config import (
    SUBSCRIPTION_HOLD_DEFAULT_S,
    SUBSCRIPTION_HOLD_MAX_S,
    ConfigError,
    parse_project_config,
)
from repoach.providers.errors import GatewayTransportError, SubscriptionExhaustedError
from repoach.review.review_retry import incomplete_cause
from repoach.review.reviewer import ReviewVerdict, Sentinel
from tests.unit.test_proxy_output_cap_is_not_transport import _ask, _gateway

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURE = REPO_ROOT / "tests" / "fixtures" / "claude_code" / "usage_limit.json"
FIVE_HOUR_NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
"""Pinned wall clock of the five-hour answer, 1 h 50 min before its synthetic reset (13:50 UTC)."""
WEEKLY_NOW = datetime(2026, 10, 20, 12, 0, tzinfo=UTC)
"""Pinned wall clock of the weekly answer, five days before its synthetic reset (Oct 25, 05:00 UTC)."""


@pytest.fixture(autouse=True)
def _fresh_breaker() -> Any:
    reset_breaker()
    yield
    reset_breaker()


@pytest.fixture(autouse=True)
def _pinned_wall_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("repoach.llm_proxy.routing.breaker.wall_now", lambda: FIVE_HOUR_NOW)


def _recorded(answer_id: str) -> dict[str, Any]:
    """One recorded answer of the fixture, under the CLI's SDK wire names."""
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    return next(a for a in fixture["answers"] if a["id"] == answer_id)


def _result_object(answer: dict[str, Any]) -> dict[str, Any]:
    """The ``--output-format json`` result the gateway reads for ``answer``.

    The CLI 2.1.321 result carries ``api_error`` and ``api_error_status``
    of the API error that ended the turn and its text as ``result``; it
    has no ``api_error_params`` field.
    """
    return {
        "type": "result",
        "subtype": "success",
        "is_error": True,
        "result": answer["text"],
        "api_error": answer["api_error"],
        "api_error_status": answer["api_error_status"],
    }


OPUS = ModelRef.parse("claude_code/opus")
SONNET = ModelRef.parse("claude_code/sonnet")
HAIKU = ModelRef.parse("claude_code/haiku")


def _strikes(ref: ModelRef, now: float) -> int:
    return next(e.consecutive_failures for e in get_breaker().snapshot(now) if e.ref == ref)


def test_a_hold_counts_no_strike_and_never_shortens() -> None:
    breaker = get_breaker()
    breaker.trip(OPUS, now=0.0, ttl_s=0.0, reason="provider_error")
    breaker.trip(OPUS, now=0.0, ttl_s=0.0, reason="provider_error")

    breaker.hold(OPUS, now=1.0, ttl_s=600.0, reason=SUBSCRIPTION_EXHAUSTED)
    breaker.hold(OPUS, now=2.0, ttl_s=60.0, reason=SUBSCRIPTION_EXHAUSTED)

    assert _strikes(OPUS, 3.0) == 2
    assert breaker.reason_of(OPUS, 600.0) == SUBSCRIPTION_EXHAUSTED
    assert breaker.reason_of(OPUS, 601.5) is None


def test_a_hold_keeps_the_reason_of_a_longer_trip() -> None:
    breaker = get_breaker()
    breaker.trip(OPUS, now=0.0, ttl_s=21_600.0, reason="provider_error")

    breaker.hold(OPUS, now=10.0, ttl_s=6_600.0, reason=SUBSCRIPTION_EXHAUSTED)

    assert breaker.reason_of(OPUS, 7_000.0) == "provider_error"
    assert breaker.reason_of(OPUS, 21_599.0) == "provider_error"
    breaker.trip(SONNET, now=0.0, ttl_s=60.0, reason="provider_error")
    breaker.hold(SONNET, now=10.0, ttl_s=6_600.0, reason=SUBSCRIPTION_EXHAUSTED)
    assert breaker.reason_of(SONNET, 6_000.0) == SUBSCRIPTION_EXHAUSTED


def test_the_wall_clock_names_the_minute_in_the_moment_s_own_zone() -> None:
    assert wall_clock(datetime(2026, 1, 1, 13, 49, 45, tzinfo=UTC)) == "13:50 UTC"
    assert wall_clock(datetime(2026, 1, 1, 13, 50, 10, tzinfo=UTC)) == "13:50 UTC"


@pytest.mark.parametrize(
    ("line", "expected"),
    [("", SUBSCRIPTION_HOLD_DEFAULT_S), ("subscription_hold_s = 600", 600)],
    ids=["unset", "set"],
)
def test_the_default_hold_is_a_repoach_toml_key(line: str, expected: int, tmp_path: Path) -> None:
    config = parse_project_config(f"[provider]\n{line}\n", tmp_path / "repoach.toml")
    assert config.provider.subscription_hold_s == expected
    assert SUBSCRIPTION_HOLD_DEFAULT_S == 1800
    assert SUBSCRIPTION_HOLD_MAX_S == 18_000


@pytest.mark.parametrize("value", ["0", "18001", "true"], ids=["zero", "past-the-cap", "bool"])
def test_a_default_hold_outside_one_second_to_five_hours_is_refused(
    value: str, tmp_path: Path
) -> None:
    with pytest.raises(ConfigError, match="subscription_hold_s"):
        parse_project_config(
            f"[provider]\nsubscription_hold_s = {value}\n", tmp_path / "repoach.toml"
        )


FIVE_HOUR_RESET = datetime(2026, 1, 1, 13, 50, tzinfo=UTC)
WEEKLY_RESET = datetime(2026, 10, 25, 5, 0, tzinfo=UTC)
FORBIDDEN_KEYS = {
    "session_id",
    "sessionId",
    "uuid",
    "parentUuid",
    "cwd",
    "gitBranch",
    "requestId",
    "timestamp",
    "quotaLimits",
    "message",
    "overageDisabledReason",
}


def _text_only(text: str, **fields: Any) -> dict[str, Any]:
    """An error result carrying ``text``, with no ``api_error`` unless ``fields`` sets one."""
    return {"type": "result", "subtype": "success", "is_error": True, "result": text, **fields}


def _keys(value: Any) -> set[str]:
    if isinstance(value, dict):
        return set(value) | {k for v in value.values() for k in _keys(v)}
    if isinstance(value, list):
        return {k for v in value for k in _keys(v)}
    return set()


def test_the_fixture_is_redacted_and_tagged_with_the_cli_version() -> None:
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert not _keys(fixture) & FORBIDDEN_KEYS
    assert [a["id"] for a in fixture["answers"]] == ["five_hour", "seven_day"]
    for answer in fixture["answers"]:
        assert answer["cli_version"].startswith("2.1.")
        assert answer["error"] == "rate_limit"
        assert answer["api_error"] == USAGE_LIMIT_API_ERROR
        assert answer["api_error_status"] == 429
        assert answer["text"].endswith("(UTC)")
    assert "Europe/" not in FIXTURE.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("answer_id", "form", "now", "resets_at", "ttl_s"),
    [
        ("five_hour", "result", FIVE_HOUR_NOW, FIVE_HOUR_RESET, 6_600.0),
        ("five_hour", "assistant", FIVE_HOUR_NOW, FIVE_HOUR_RESET, 6_600.0),
        ("seven_day", "result", WEEKLY_NOW, WEEKLY_RESET, MAX_HOLD_S),
        ("seven_day", "assistant", WEEKLY_NOW, WEEKLY_RESET, MAX_HOLD_S),
    ],
)
def test_fixture_answer_is_subscription_exhausted_with_the_parsed_reset(
    answer_id: str, form: str, now: datetime, resets_at: datetime, ttl_s: float
) -> None:
    answer = _recorded(answer_id)
    payload = _result_object(answer) if form == "result" else answer
    error = cli_result_error(payload, "req_1", prefix="claude CLI exited 1: ", now=now)

    assert isinstance(error, SubscriptionLimitError)
    assert error.resets_at == resets_at
    assert error.ttl_s == ttl_s
    assert error.limit.capped is (ttl_s == MAX_HOLD_S)
    assert not error.limit.defaulted


def test_the_reset_comes_from_resets_at_when_the_answer_carries_it() -> None:
    answer = {**_recorded("five_hour"), "text": "You've hit your 5-hour limit"}
    limit = parse_usage_limit(answer, now=FIVE_HOUR_NOW, default_hold_s=DEFAULT_HOLD_S)
    assert limit is not None
    assert limit.resets_at == FIVE_HOUR_RESET
    assert not limit.defaulted


NOT_A_USAGE_LIMIT = [
    pytest.param(
        _text_only(
            "API Error: 400 You have reached your specified API usage limits.",
            api_error_status=400,
        ),
        id="api-key-specified-usage-limits",
    ),
    pytest.param(
        _text_only("Your group's usage limit is set to $0", api_error_status=403),
        id="auth-group-usage-limit-zero",
    ),
    pytest.param(
        _text_only(
            "Claude Code can't use your Claude subscription, usually because a payment is "
            "past due · Pay or renew at https://claude.ai/settings/billing",
        ),
        id="auth-subscription-unusable",
    ),
    pytest.param(_text_only("Daily limit reached"), id="daily-limit-reached"),
    pytest.param(
        _text_only(
            "Request rejected (429) · this may be a temporary capacity issue.",
            error="rate_limit",
            api_error_status=429,
        ),
        id="rate-limit-temporary-capacity",
    ),
    pytest.param(
        _text_only(
            "Usage credits required for 1M context",
            error="rate_limit",
            api_error="long_context_credits_required",
            api_error_status=429,
        ),
        id="1m-context-credits",
    ),
    pytest.param(
        _text_only("Usage credits required for 1M context", error="rate_limit"),
        id="1m-context-credits-text-only",
    ),
    pytest.param(
        _text_only("Context limit reached · /compact or /clear to continue"),
        id="context-limit",
    ),
    pytest.param(_text_only("You've hit your monthly spend limit."), id="spend-limit-text"),
    pytest.param(
        _text_only(
            "You've hit your 5-hour limit · resets 1:50pm (UTC)",
            api_error="model_requires_usage_credits",
        ),
        id="another-api-error-wins-over-the-text",
    ),
    pytest.param(
        _text_only("note: You've hit your 5-hour limit · resets 1:50pm (UTC)"),
        id="not-at-the-start",
    ),
]


@pytest.mark.parametrize("payload", NOT_A_USAGE_LIMIT)
def test_another_cli_error_is_not_a_usage_limit(payload: dict[str, Any]) -> None:
    error = cli_result_error(payload, "req_2", now=FIVE_HOUR_NOW)
    assert not is_usage_limit(payload)
    assert not isinstance(error, SubscriptionLimitError)


@pytest.mark.parametrize(
    "text",
    [
        "You've hit your 5-hour limit · resets 1:50pm (UTC)",
        "You've hit your weekly limit · resets Oct 25, 5am (UTC)",
        "You've hit your Opus limit · resets 3pm (UTC)",
        "You've hit your Sonnet limit",
        "You've reached your Fable limit.",
        "You’ve hit your 5-hour limit",
    ],
    ids=["5-hour", "weekly", "opus", "sonnet", "fable", "typographic-apostrophe"],
)
def test_an_answer_without_api_error_falls_back_to_its_first_words(text: str) -> None:
    assert is_usage_limit(_text_only(text))
    assert parse_usage_limit(_text_only(text), now=FIVE_HOUR_NOW, default_hold_s=DEFAULT_HOLD_S)


def test_rate_limit_alone_is_not_the_usage_limit() -> None:
    answer = _recorded("five_hour")
    throttled = {**_result_object(answer), "api_error": None, "error": "rate_limit"}
    throttled["result"] = "Request rejected (429) · this may be a temporary capacity issue."
    assert not is_usage_limit(throttled)
    assert is_usage_limit({**throttled, "api_error": USAGE_LIMIT_API_ERROR})


def test_a_clock_time_just_past_earns_the_default_hold() -> None:
    at_13_02 = datetime(2026, 1, 1, 13, 2, tzinfo=UTC)
    just_past = parse_usage_limit(
        _text_only(
            "You've hit your 5-hour limit · resets 1pm (UTC)", api_error=USAGE_LIMIT_API_ERROR
        ),
        now=at_13_02,
        default_hold_s=DEFAULT_HOLD_S,
    )
    assert just_past is not None
    assert just_past.defaulted and not just_past.capped
    assert just_past.resets_at == datetime(2026, 1, 1, 13, 0, tzinfo=UTC)
    assert just_past.ttl_s == DEFAULT_HOLD_S
    assert hold_sentence(just_past, tail="t") == (
        "subscription exhausted on claude_code until about 13:32 UTC "
        "(default; the CLI named 13:00 UTC, already past); t"
    )

    tomorrow = parse_usage_limit(
        _text_only("You've hit your weekly limit · resets 5am (UTC)"),
        now=datetime(2026, 1, 1, 5, 0, tzinfo=UTC) + timedelta(seconds=RESET_SKEW_S + 1),
        default_hold_s=DEFAULT_HOLD_S,
    )
    assert tomorrow is not None
    assert tomorrow.resets_at == datetime(2026, 1, 2, 5, 0, tzinfo=UTC)
    assert tomorrow.capped and tomorrow.ttl_s == MAX_HOLD_S

    answer = _recorded("five_hour")
    past_epoch = parse_usage_limit(
        answer, now=FIVE_HOUR_RESET + timedelta(minutes=1), default_hold_s=DEFAULT_HOLD_S
    )
    assert past_epoch is not None
    assert past_epoch.defaulted and past_epoch.ttl_s == DEFAULT_HOLD_S


@pytest.mark.parametrize(
    "reset_text",
    ["resets 25:00", "resets Feb 30, 5am (UTC)", "resets 5am (Mars/Base)"],
)
def test_an_unreadable_reset_time_earns_the_default_hold(reset_text: str) -> None:
    limit = parse_usage_limit(
        _text_only(f"You've hit your 5-hour limit · {reset_text}"),
        now=datetime(2026, 11, 15, 12, 2, tzinfo=UTC),
        default_hold_s=DEFAULT_HOLD_S,
    )
    assert limit is not None
    assert limit.resets_at is None
    assert limit.defaulted and limit.ttl_s == DEFAULT_HOLD_S


@pytest.fixture
def utc_machine_zone(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    """Set the process zone to UTC; the finalizer restores the env first, then re-reads it."""

    def restore() -> None:
        monkeypatch.undo()
        time.tzset()

    request.addfinalizer(restore)
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()


def test_the_usage_limit_error_annotations_resolve_without_the_type_only_import() -> None:
    """Reading the signature must not evaluate ``UsageLimit``, imported for type checking only.

    Python 3.11 and 3.13 evaluate an undeferred annotation at definition
    time, so the module failed to import there with a ``NameError``;
    Python 3.14 evaluates lazily and hid it. ``inspect.get_annotations``
    evaluates on 3.14 too, so this is red on every version.
    """
    annotations = inspect.get_annotations(SubscriptionLimitError.__init__)
    assert annotations["limit"] == "UsageLimit"


@pytest.mark.usefixtures("utc_machine_zone")
def test_a_zone_abbreviation_is_read_not_the_machine_zone() -> None:
    now = datetime(2026, 11, 15, 12, 2, tzinfo=UTC).astimezone()
    limit = parse_usage_limit(
        _text_only("You've hit your 5-hour limit · resets 15:00 CET"),
        now=now,
        default_hold_s=DEFAULT_HOLD_S,
    )
    assert limit is not None
    assert limit.resets_at == datetime(2026, 11, 15, 14, 0, tzinfo=UTC)
    assert limit.ttl_s == 118 * 60.0
    assert wall_clock(limit.resets_at) == "15:00 CET"


def test_default_and_cap() -> None:
    unnamed = parse_usage_limit(
        _text_only("You've hit your 5-hour limit", api_error=USAGE_LIMIT_API_ERROR),
        now=FIVE_HOUR_NOW,
        default_hold_s=DEFAULT_HOLD_S,
    )
    assert unnamed is not None
    assert unnamed.defaulted and not unnamed.capped
    assert unnamed.resets_at is None
    assert unnamed.ttl_s == DEFAULT_HOLD_S == 1800.0
    assert hold_sentence(unnamed, tail="no metered hop configured") == (
        "subscription exhausted on claude_code until about 12:30 UTC "
        "(default; the CLI named no time); no metered hop configured"
    )

    weekly = parse_usage_limit(_recorded("seven_day"), now=WEEKLY_NOW)
    assert weekly is not None
    assert weekly.capped and not weekly.defaulted
    assert weekly.ttl_s == MAX_HOLD_S == 18_000.0
    assert weekly.until == WEEKLY_NOW + timedelta(hours=5)
    assert hold_sentence(weekly, tail="x") == (
        "subscription exhausted on claude_code until 17:00 UTC "
        "(capped at 5 h; the CLI named 2026-10-25 05:00 UTC); x"
    )


def test_the_configured_default_hold_replaces_1800_s(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "repoach.toml").write_text(
        "[provider]\nsubscription_hold_s = 600\n", encoding="utf-8"
    )
    monkeypatch.setattr(
        "repoach.llm_proxy.providers.claude_code.usage_limit.project_root", lambda: tmp_path
    )
    assert configured_default_hold_s() == 600.0
    unnamed = parse_usage_limit(
        _text_only("You've hit your 5-hour limit", api_error=USAGE_LIMIT_API_ERROR),
        now=FIVE_HOUR_NOW,
    )
    assert unnamed is not None
    assert unnamed.ttl_s == 600.0
    assert configured_default_hold_s(tmp_path / "absent") == DEFAULT_HOLD_S


NIM = "nvidia_nim/z-ai/glm-5.2"
FIVE_HOUR_TTL_S = 6_600.0
"""13:50 UTC (the five-hour answer's reset) minus the pinned 12:00 UTC."""
FIVE_HOUR_SENTENCE = "subscription exhausted on claude_code until 13:50 UTC (the CLI's own answer)"


class _CliProcess:
    pid = 424246

    def __init__(self, stdout: str) -> None:
        self.returncode = 1
        self._stdout = stdout

    async def communicate(self, input: bytes | None = None) -> tuple[bytes, bytes]:
        return self._stdout.encode(), b""

    async def wait(self) -> int:
        return self.returncode


class _Spawns:
    """Counts every ``claude`` spawn and answers each with the recorded five-hour result."""

    def __init__(self) -> None:
        self.calls = 0
        self.stdout = json.dumps(_result_object(_recorded("five_hour")))

    async def __call__(self, *args: Any, **kwargs: Any) -> _CliProcess:
        self.calls += 1
        return _CliProcess(self.stdout)


class _DeadNim:
    """A NIM hop that fails at dispatch, ahead of the ``claude_code`` tail."""

    rate_limiter = None

    def __init__(self) -> None:
        self.calls = 0

    async def stream_response(self, *args: Any, **kwargs: Any) -> Any:
        self.calls += 1
        raise ProviderError("NIM function gone")
        yield ""


def _app(
    monkeypatch: pytest.MonkeyPatch, chains: dict[str, str], nim: _DeadNim | None = None
) -> tuple[TestClient, ClaudeProxyService]:
    from repoach.llm_proxy.api.app import create_app
    from repoach.llm_proxy.api.dependencies import get_settings
    from repoach.llm_proxy.api.routes import get_proxy_service

    for name, value in chains.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("REPOACH_BREAKER_ENABLED", "true")
    monkeypatch.setenv("REPOACH_BREAKER_STATE_PERSIST_ENABLED", "false")
    monkeypatch.setattr(settings_module, "_configured_env_files", lambda _cfg: ())
    settings = Settings(_env_file=None)
    claude = ClaudeCodeProvider(ProviderConfig(api_key="unused"), cli_path="claude-stub")
    service = ClaudeProxyService(
        settings=settings,
        provider_getter=lambda provider_id: nim if provider_id == "nvidia_nim" else claude,
        token_counter=lambda *args, **kwargs: 0,
    )
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_proxy_service] = lambda: service
    return TestClient(app), service


ALL_TIERS = {
    "MODEL": "claude_code/sonnet",
    "MODEL_OPUS": "claude_code/opus",
    "MODEL_SONNET": "claude_code/sonnet",
    "MODEL_HAIKU": "claude_code/haiku",
}


def _ask_tier(gateway: Any, capability: CapabilityTier) -> Any:
    from repoach.llm_proxy.api.models.agent_v1 import Message, TextBlock

    return gateway.call(
        capability=capability,
        system=None,
        messages=[Message(role="user", content=[TextBlock(text="review this diff")])],
        tools=[],
        max_tokens=1024,
        temperature=0.1,
    )


def _held_s(ref: ModelRef) -> float | None:
    return next(
        (
            e.ttl_remaining_s
            for e in get_breaker().snapshot(time.monotonic())
            if e.ref == ref and e.reason == SUBSCRIPTION_EXHAUSTED
        ),
        None,
    )


def _spawning(spawns: _Spawns) -> Any:
    return patch(
        "repoach.llm_proxy.providers.claude_code.client.asyncio.create_subprocess_exec",
        new=spawns,
    )


@pytest.mark.parametrize("answer_id", ["five_hour", "seven_day"])
def test_the_failover_reads_the_answer_as_subscription_exhausted(answer_id: str) -> None:
    error = cli_result_error(_result_object(_recorded(answer_id)), "req_3", now=WEEKLY_NOW)
    assert _classify_failover_reason(error) == SUBSCRIPTION_EXHAUSTED


@pytest.mark.parametrize("payload", NOT_A_USAGE_LIMIT)
def test_the_failover_never_reads_another_answer_as_subscription_exhausted(
    payload: dict[str, Any],
) -> None:
    error = cli_result_error(payload, "req_4", now=FIVE_HOUR_NOW)
    assert _classify_failover_reason(error) != SUBSCRIPTION_EXHAUSTED


def test_holds_every_claude_code_ref_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    spawns = _Spawns()
    client, _service = _app(monkeypatch, ALL_TIERS)
    with client, _spawning(spawns):
        gateway = _gateway(monkeypatch, client)
        with pytest.raises(SubscriptionExhaustedError) as first:
            _ask(gateway)
        assert spawns.calls == 1
        for ref in (OPUS, SONNET, HAIKU):
            held = _held_s(ref)
            assert held is not None, f"{ref} is not held"
            assert held == pytest.approx(FIVE_HOUR_TTL_S, abs=1.0)
        for capability in (CapabilityTier.SONNET, CapabilityTier.HAIKU):
            with pytest.raises(SubscriptionExhaustedError) as skipped:
                _ask_tier(gateway, capability)
            assert "until 13:50 UTC (held since the CLI's answer)" in str(skipped.value)
        assert spawns.calls == 1

    assert str(first.value).startswith(
        f"{FIVE_HOUR_SENTENCE}; every hop ahead of it in the chain failed or was skipped"
    )
    assert first.value.retryable is False
    assert not isinstance(first.value, GatewayTransportError)


def test_never_escalates_to_the_six_hour_quarantine(monkeypatch: pytest.MonkeyPatch) -> None:
    spawns = _Spawns()
    client, service = _app(monkeypatch, ALL_TIERS)
    get_breaker().trip(OPUS, now=time.monotonic(), ttl_s=0.0, reason="provider_error")
    get_breaker().trip(OPUS, now=time.monotonic(), ttl_s=0.0, reason="provider_error")
    with client, _spawning(spawns):
        gateway = _gateway(monkeypatch, client)
        for answer in range(3):
            if answer:
                get_breaker().down_refs(time.monotonic() + MAX_HOLD_S + 10)
            with pytest.raises(SubscriptionExhaustedError):
                _ask(gateway)
            assert get_breaker().reason_of(OPUS, time.monotonic()) == SUBSCRIPTION_EXHAUSTED
    assert spawns.calls == 3

    assert service._settings.breaker_ttl_quarantine_s == 21_600.0
    for ref in (OPUS, SONNET, HAIKU):
        held = _held_s(ref)
        assert held is not None
        assert held == pytest.approx(FIVE_HOUR_TTL_S, abs=1.0)
    entry = next(e for e in get_breaker().snapshot(time.monotonic()) if e.ref == OPUS)
    assert entry.consecutive_failures == 2


def test_a_chain_whose_held_tail_was_filtered_names_the_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    nim = _DeadNim()
    client, _service = _app(
        monkeypatch, {"MODEL": NIM, "MODEL_OPUS": f"{NIM},claude_code/opus"}, nim
    )
    get_breaker().hold(
        OPUS, now=time.monotonic(), ttl_s=FIVE_HOUR_TTL_S, reason=SUBSCRIPTION_EXHAUSTED
    )
    with client:
        gateway = _gateway(monkeypatch, client)
        with pytest.raises(SubscriptionExhaustedError) as raised:
            _ask(gateway)
    assert nim.calls == 1
    assert str(raised.value).startswith(
        "subscription exhausted on claude_code until 13:50 UTC "
        "(held since the CLI's answer); every hop ahead of it in the chain failed or was skipped"
    )


def test_direct_provider_raises_not_retryable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from repoach.core import config as core_config
    from tests.unit.test_provider_select import PROVIDER_ENV
    from tests.unit.test_universal_install import _repo

    monkeypatch.setenv("REPOACH_DB_PATH", str(tmp_path / "review.db"))
    for name in PROVIDER_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("REPOACH_LLM_PROXY_BASE_URL", raising=False)
    monkeypatch.setenv("REPOACH_PROVIDER", "claude_code")
    monkeypatch.setenv("REPOACH_TRANSPORT_RETRY_WINDOW_S", "300")
    from tests.provider_fakes import write_fake_claude

    cli, _ = write_fake_claude(tmp_path / "bin")
    monkeypatch.setenv("REPOACH_CLAUDE_CODE_CLI_PATH", str(cli))
    monkeypatch.setattr(
        "repoach.agent_engine.agent_loop.configured_transport_window_s",
        configured_transport_window_s,
    )
    monkeypatch.chdir(_repo(tmp_path / "clone"))
    monkeypatch.setattr(core_config, "_settings", None)
    spawns = _Spawns()
    with _spawning(spawns), pytest.raises(SubscriptionExhaustedError) as raised:
        AgentLoop(capability=CapabilityTier.OPUS).run_oneshot("review this diff")

    assert SubscriptionExhaustedError.retryable is False
    assert raised.value.retryable is False
    assert raised.value.resets_at == datetime(2026, 1, 1, 13, 50, tzinfo=UTC)
    assert str(raised.value) == f"{FIVE_HOUR_SENTENCE}; no metered hop configured"
    assert raised.value.status == 429
    assert spawns.calls == 1


class _Health:
    """The ``httpx.AsyncClient`` ``chain-status`` reads ``/health`` with: the app's own answer."""

    def __init__(self, body: dict[str, Any]) -> None:
        self._body = body

    async def get(self, url: str, timeout: float) -> Any:
        return SimpleNamespace(status_code=200, json=lambda: self._body)


def test_review_error_line_and_status_line_name_the_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REPOACH_TRANSPORT_RETRY_WINDOW_S", "300")
    monkeypatch.setattr(
        "repoach.agent_engine.agent_loop.configured_transport_window_s",
        configured_transport_window_s,
    )
    monkeypatch.setattr(
        "repoach.agent_engine.agent_loop.get_settings",
        lambda: SimpleNamespace(
            llm_proxy_base_url="http://testserver", llm_proxy_auth_token=SecretStr("t")
        ),
    )
    monkeypatch.setattr("time.sleep", lambda *_a, **_kw: None)
    spawns = _Spawns()
    client, _service = _app(monkeypatch, ALL_TIERS)
    with client, _spawning(spawns):
        loop = AgentLoop(capability=CapabilityTier.OPUS, max_tokens=4096)
        loop._client = _gateway(monkeypatch, client)
        outcome = Sentinel(loop=loop).review_diff(
            "diff --git a/x.py b/x.py\n+x = 1\n", pr_number=313
        )
        health = client.get("/health").json()

    assert outcome.verdict is ReviewVerdict.ERROR
    assert outcome.summary.startswith(
        "[parse_failed:TRANSPORT] provider refused, not retried — SubscriptionExhaustedError: "
        f"{FIVE_HOUR_SENTENCE}"
    )
    assert "provider_error" not in outcome.summary
    assert spawns.calls == 1
    assert incomplete_cause(ReviewVerdict.ERROR, [outcome], []) == "other"

    expected = "claude_code: subscription_exhausted until 13:50 UTC"
    assert status_line("claude_code", datetime(2026, 1, 1, 13, 50, tzinfo=UTC)) == expected
    assert [(h["provider"], h["reason"], h["line"]) for h in health["holds"]] == [
        ("claude_code", SUBSCRIPTION_EXHAUSTED, expected)
    ]
    lines = asyncio.run(_build_breaker_lines("http://testserver", _Health(health), {}))
    assert f"  {expected}" in lines
    assert not any("quarantined" in line and "subscription_exhausted" in line for line in lines)
