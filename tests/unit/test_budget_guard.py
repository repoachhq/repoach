"""Every metered call is priced before dispatch and refused by name past the budget (SP-ANTHROPIC-BUDGET-GUARD G1, G2, G7).

The direct ``anthropic`` provider talks to a loopback Messages API
(:class:`tests.provider_fakes.FakeAnthropicServer`) whose host is priced
like ``api.anthropic.com``; no real key, no real spend.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Coroutine
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from structlog.testing import capture_logs

from repoach.agent_engine.agent_loop import AgentLoop
from repoach.core import config as core_config
from repoach.llm.capability import CapabilityTier
from repoach.llm_proxy.api.models.anthropic import Message as AnthropicMessage
from repoach.llm_proxy.api.models.anthropic import MessagesRequest
from repoach.llm_proxy.api.models.anthropic import Tool as AnthropicTool
from repoach.llm_proxy.core.anthropic.tokens import ENCODER, get_token_count
from repoach.llm_proxy.routing.budget_gate import (
    DEFAULT_HOST,
    SpendMeter,
    candidate_host,
    is_metered,
    record_metered,
    resolved_host,
)
from repoach.llm_proxy.routing.refs import ModelRef
from repoach.providers import budget as budget_module
from repoach.providers import direct as direct_module
from repoach.providers import prices as prices_module
from repoach.providers import usage as usage_module
from repoach.providers.budget import (
    ESTIMATOR_NAME,
    UPPER_BOUND_NOTE,
    BudgetConfig,
    BudgetExhaustedError,
    BudgetLedgerUnwritableError,
    BudgetState,
    SpendRow,
    admit,
    budget_state,
    estimate_prompt_tokens,
    failed_call_is_billed,
    is_metered_provider,
    load_budget_config,
    recent_spend,
    record_spend,
    record_upper_bound,
    render_budget_line,
    request_max_tokens,
    request_prompt_tokens,
    reserve,
    reset_budget_process_state,
)
from repoach.providers.direct import DirectProvider
from repoach.providers.errors import (
    GatewayError,
    GatewayTransportError,
    ProviderAuthError,
    ProviderRequestError,
)
from repoach.providers.prices import ANTHROPIC_HOST, PRICES_READ_ON, price_row
from repoach.providers.usage import record_call, run_budget_json, usage_run
from tests.provider_fakes import FakeAnthropicServer, messages_stream
from tests.unit.test_provider_select import PROVIDER_ENV
from tests.unit.test_universal_install import _repo

MODEL = "claude-sonnet-5-5"
SINCE = date(2026, 11, 15)
REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def clone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg_config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    for name in PROVIDER_ENV:
        monkeypatch.delenv(name, raising=False)
    for name in (
        "REPOACH_BUDGET_USD",
        "REPOACH_BUDGET_SINCE",
        "REPOACH_BUDGET_WARN_RATIO",
        "REPOACH_BUDGET_ON_EXHAUSTED",
        "REPOACH_BUDGET_DB_PATH",
        "REPOACH_ANTHROPIC_WORKSPACE_ID",
        "REPOACH_LLM_PROXY_BASE_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("REPOACH_DB_PATH", str(tmp_path / "review.db"))
    monkeypatch.setenv("REPOACH_PROVIDER", "anthropic")
    monkeypatch.setenv("REPOACH_ANTHROPIC_API_KEY", "sk-ant-api03-fixture-key")
    monkeypatch.setenv("REPOACH_MODEL_SONNET", MODEL)
    monkeypatch.setenv("REPOACH_BUDGET_SINCE", SINCE.isoformat())
    row = price_row(ANTHROPIC_HOST, MODEL, on=PRICES_READ_ON)
    assert row is not None
    monkeypatch.setitem(
        prices_module._BY_KEY, ("127.0.0.1", MODEL), row.model_copy(update={"host": "127.0.0.1"})
    )
    repo = _repo(tmp_path / "clone")
    monkeypatch.chdir(repo)
    monkeypatch.setattr(core_config, "_settings", None)
    reset_budget_process_state()
    yield repo
    reset_budget_process_state()


def _config(tmp_path: Path, budget: str, **fields: object) -> BudgetConfig:
    return BudgetConfig(
        budget_usd=Decimal(budget), since=SINCE, db_path=tmp_path / "spend.db", **fields
    )


def _spend(config: BudgetConfig, usd: str) -> None:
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
            day=datetime.now(UTC).date(),
        ),
    )


def test_call_over_budget_is_refused_before_dispatch_with_the_figures(
    clone: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REPOACH_BUDGET_USD", "1")
    config = load_budget_config(clone, tmp_path / "review.db")
    _spend(config, "0.99")
    with FakeAnthropicServer(text="never") as server:
        monkeypatch.setenv("REPOACH_ANTHROPIC_BASE_URL", server.base_url)
        with pytest.raises(BudgetExhaustedError) as caught:
            AgentLoop(capability=CapabilityTier.SONNET, max_tokens=2000).run_oneshot("x")
    assert server.requests == []
    message = str(caught.value)
    assert message.startswith(f"budget exhausted: 0.99 of 1.00 USD since {SINCE.isoformat()}")
    assert message.endswith("next hop not taken")
    assert caught.value.retryable is False


def test_admit_refuses_one_cent_past_the_budget_and_admits_exactly_at_it(tmp_path: Path) -> None:
    on = datetime.now(UTC).date()
    row = price_row(ANTHROPIC_HOST, MODEL, on=on)
    assert row is not None
    output_tokens = 1000
    estimate = Decimal(output_tokens) * row.output_per_mtok / Decimal(1_000_000)
    exact = _config(tmp_path, str(estimate))
    admit(exact, host=ANTHROPIC_HOST, model=MODEL, prompt_tokens=0, max_tokens=output_tokens, on=on)
    short = _config(tmp_path, str(estimate - Decimal("0.01")))
    with pytest.raises(BudgetExhaustedError):
        admit(
            short,
            host=ANTHROPIC_HOST,
            model=MODEL,
            prompt_tokens=0,
            max_tokens=output_tokens,
            on=on,
        )


FIXTURE_PROMPTS: tuple[Path, ...] = (
    REPO_ROOT / "src/repoach/providers/budget.py",
    REPO_ROOT / "src/repoach/llm_proxy/api/services.py",
    REPO_ROOT / "tests/provider_fakes.py",
    REPO_ROOT / "chains.env",
    REPO_ROOT / "prompts/review/architect_0.5.1.md",
)
"""Five prompts of the shapes a review sends: Python source, tests, configuration, prose.

Every path sits under a prefix of the ``test`` job's row in
``.github/affected-jobs.toml``, so a change to one of them runs this
suite (``tests/unit/test_affected_tree_judges.py``).
"""


def test_estimate_is_an_upper_bound_on_the_fixture_prompts() -> None:
    for path in FIXTURE_PROMPTS:
        text = path.read_text(encoding="utf-8")
        counted = len(ENCODER.encode(text))
        assert estimate_prompt_tokens(len(text)) >= counted, path.name


CALIBRATION_MARGIN = 107
"""Percent of the ``cl100k_base`` count the estimate must reach on every fixture (0.14).

Calibrated 2026-12-06: the densest of the five fixtures (``chains.env``,
7 352 chars, 2 224 tokens, 3.306 chars/token) leaves the shipped rule a
10.2 % margin at 3.0 chars/token, so 107 % pins that margin without
touching the densest shapes of the corpus.
"""


def test_estimate_keeps_the_calibrated_margin_over_the_vendor_count_on_the_fixture_prompts() -> (
    None
):
    """0.14: the calibrated rule stays an upper bound with a measured margin, not bare parity."""
    for path in FIXTURE_PROMPTS:
        text = path.read_text(encoding="utf-8")
        counted = len(ENCODER.encode(text))
        floor = -(-counted * CALIBRATION_MARGIN // 100)
        assert estimate_prompt_tokens(len(text)) >= floor, path.name


def _fixture_request(**fields: Any) -> MessagesRequest:
    text = (REPO_ROOT / "chains.env").read_text(encoding="utf-8")
    return MessagesRequest(
        model=MODEL,
        messages=[AnthropicMessage(role="user", content=text)],
        **fields,
    )


def test_request_prompt_tokens_counts_system_messages_and_tools() -> None:
    """Every part a request sends raises the estimate, which stays above the gateway's own count."""
    bare = _fixture_request()
    system = _fixture_request(system="You review the diff of a pull request.")
    tools = _fixture_request(
        tools=[AnthropicTool(name="read_file", description="Read one file", input_schema={})]
    )
    more = _fixture_request()
    more.messages.append(AnthropicMessage(role="assistant", content="one more turn"))
    base = request_prompt_tokens(bare)
    assert request_prompt_tokens(system) > base
    assert request_prompt_tokens(tools) > base
    assert request_prompt_tokens(more) > base
    full = _fixture_request(
        system="You review the diff of a pull request.",
        tools=[AnthropicTool(name="read_file", description="Read one file", input_schema={})],
    )
    assert request_prompt_tokens(full) >= get_token_count(full.messages, full.system, full.tools)


def test_request_max_tokens_falls_back_to_the_default() -> None:
    assert request_max_tokens(_fixture_request(max_tokens=700), default=4096) == 700
    assert request_max_tokens(_fixture_request(max_tokens=None), default=4096) == 4096
    assert request_max_tokens(object(), default=4096) == 4096


def test_estimator_name_states_the_shipped_rule() -> None:
    assert ESTIMATOR_NAME == "ceil(chars / 3.0)"
    assert [estimate_prompt_tokens(n) for n in (0, 32, 33, -5)] == [0, 11, 11, 0]


def test_the_estimator_rule_has_one_home() -> None:
    """G8: the rule's literal lives in ``providers/budget.py`` alone across the package."""
    package = REPO_ROOT / "src/repoach"
    homes = sorted(
        str(path.relative_to(package))
        for path in package.rglob("*.py")
        if "/ 3.0" in path.read_text(encoding="utf-8")
    )
    assert homes == ["providers/budget.py"]


def test_real_usage_is_recorded_not_the_estimate(
    clone: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REPOACH_BUDGET_USD", "5")
    with FakeAnthropicServer(text="ok") as server:
        monkeypatch.setenv("REPOACH_ANTHROPIC_BASE_URL", server.base_url)
        AgentLoop(capability=CapabilityTier.SONNET, max_tokens=4000).run_oneshot("x")
    assert len(server.requests) == 1
    config = load_budget_config(clone, tmp_path / "review.db")
    (row,) = recent_spend(config)
    assert (row.input, row.output, row.cache_read, row.cache_write) == (12, 9, 0, 0)
    assert row.cost_usd == Decimal(12 * 2 + 9 * 10) / Decimal(1_000_000)
    assert budget_state(config).spent_usd == pytest.approx(row.cost_usd)


def test_budget_zero_refuses_every_metered_call(
    clone: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = load_budget_config(clone, tmp_path / "review.db")
    assert config.budget_usd == 0
    with FakeAnthropicServer(text="never") as server:
        monkeypatch.setenv("REPOACH_ANTHROPIC_BASE_URL", server.base_url)
        for capability in (CapabilityTier.SONNET, CapabilityTier.SONNET):
            with pytest.raises(BudgetExhaustedError) as caught:
                AgentLoop(capability=capability, max_tokens=1).run_oneshot("x")
            assert "0.00 of 0.00 USD" in str(caught.value)
    assert server.requests == []


def test_warn_once_at_ratio(tmp_path: Path) -> None:
    reset_budget_process_state()
    config = _config(tmp_path, "1", warn_ratio=0.8)
    with capture_logs() as logs:
        _spend(config, "0.50")
        _spend(config, "0.35")
        _spend(config, "0.05")
    warnings = [entry for entry in logs if entry["event"] == "budget_warn"]
    assert len(warnings) == 1
    assert warnings[0]["line"].startswith("WARN spent 0.85 / 1.00 USD, 85 %")
    assert render_budget_line(budget_state(config), warn_ratio=0.8).startswith("WARN ")
    assert not render_budget_line(budget_state(_config(tmp_path / "other", "100"))).startswith(
        "WARN"
    )


def test_an_unwritable_spend_table_refuses_the_call(tmp_path: Path) -> None:
    reset_budget_process_state()
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x", encoding="utf-8")
    config = BudgetConfig(budget_usd=Decimal(100), since=SINCE, db_path=blocker / "spend.db")
    with pytest.raises(BudgetLedgerUnwritableError) as caught:
        admit(
            config,
            host=ANTHROPIC_HOST,
            model=MODEL,
            prompt_tokens=1,
            max_tokens=1,
            on=datetime.now(UTC).date(),
        )
    assert caught.value.reason == "budget_ledger_unwritable"


def test_a_total_reached_through_the_gateway_refuses_a_direct_call_on_the_same_file(
    clone: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared = tmp_path / "shared-spend.db"
    monkeypatch.setenv("REPOACH_BUDGET_DB_PATH", str(shared))
    monkeypatch.setenv("REPOACH_BUDGET_USD", "0.01")
    gateway = load_budget_config(clone, tmp_path / "gateway-state.db")
    assert gateway.db_path == shared
    meter = SpendMeter()
    stream = (
        messages_stream("x", MODEL).decode().replace('"input_tokens": 12', '"input_tokens": 5000')
    )
    for line in stream.splitlines(keepends=True):
        meter.feed(line)
    event = record_metered(
        gateway, ModelRef.parse(f"anthropic/{MODEL}"), meter, host=ANTHROPIC_HOST, run_id="d1"
    )
    assert event is not None and "repoach_metering" in event
    assert budget_state(gateway).spent_usd == Decimal("0.01009")
    with FakeAnthropicServer(text="never") as server:
        monkeypatch.setenv("REPOACH_ANTHROPIC_BASE_URL", server.base_url)
        with pytest.raises(BudgetExhaustedError):
            AgentLoop(capability=CapabilityTier.SONNET, max_tokens=1).run_oneshot("x")
    assert server.requests == []


def test_a_direct_call_that_fails_after_it_was_sent_is_recorded_at_its_upper_bound(
    clone: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REPOACH_BUDGET_USD", "5")
    monkeypatch.setenv("REPOACH_TRANSPORT_RETRY_WINDOW_S", "0")

    def timed_out(*_args: object, **_kwargs: object) -> None:
        raise GatewayTransportError("anthropic: no answer within 30s")

    monkeypatch.setattr(DirectProvider, "_call", timed_out)
    with FakeAnthropicServer(text="never") as server:
        monkeypatch.setenv("REPOACH_ANTHROPIC_BASE_URL", server.base_url)
        with pytest.raises(GatewayTransportError):
            AgentLoop(capability=CapabilityTier.SONNET, max_tokens=500).run_oneshot("x")
    config = load_budget_config(clone, tmp_path / "review.db")
    (row,) = recent_spend(config)
    assert row.output == 500
    assert row.price_source.endswith("upper bound, call incomplete")
    _assert_no_hold_left(config, max_tokens=500)


def test_record_upper_bound_takes_the_reported_counts_over_the_bound(tmp_path: Path) -> None:
    """D11: the reported prompt replaces the estimate, a reported output past the cap is kept."""
    config = _config(tmp_path, "5")
    on = datetime.now(UTC).date()
    figures = {"host": ANTHROPIC_HOST, "model": MODEL, "on": on, "run_id": "r1"}
    bound, _ = record_upper_bound(config, prompt_tokens=100, max_tokens=500, **figures)
    assert (bound.input, bound.output) == (100, 500)
    reported, state = record_upper_bound(
        config,
        prompt_tokens=100,
        max_tokens=500,
        reported_input=1000,
        reported_output=800,
        cache_read_tokens=7,
        **figures,
    )
    assert (reported.input, reported.output, reported.cache_read) == (1000, 800, 7)
    below, _ = record_upper_bound(
        config, prompt_tokens=100, max_tokens=500, reported_output=20, **figures
    )
    assert below.output == 500
    for row in (bound, reported, below):
        assert row.price_source.endswith(f"; {UPPER_BOUND_NOTE}")
        assert row.run_id == "r1"
    assert UPPER_BOUND_NOTE == "upper bound, call incomplete"
    assert state.spent_usd == bound.cost_usd + reported.cost_usd
    assert len(recent_spend(config)) == 3


@pytest.mark.parametrize(
    ("status", "output_cap_exceeded", "billed"),
    [
        (None, False, True),
        (400, False, False),
        (401, False, False),
        (404, False, False),
        (429, False, False),
        (499, False, False),
        (500, False, True),
        (529, False, True),
        (422, True, True),
    ],
)
def test_failed_call_is_billed_by_status(
    status: int | None, output_cap_exceeded: bool, billed: bool
) -> None:
    """D11: only a 4xx answer books nothing; no answer, a 5xx or a reply past its cap is billed."""
    assert failed_call_is_billed(status, output_cap_exceeded=output_cap_exceeded) is billed


def _assert_no_hold_left(config: BudgetConfig, *, max_tokens: int) -> None:
    """Admit one more call into a budget with room for it alone, so any estimate still held refuses it."""
    on = datetime.now(UTC).date()
    row = price_row(ANTHROPIC_HOST, MODEL, on=on)
    assert row is not None
    room = Decimal(max_tokens) * row.output_per_mtok / Decimal(1_000_000)
    tight = config.model_copy(update={"budget_usd": budget_state(config).spent_usd + room})
    admit(tight, host=ANTHROPIC_HOST, model=MODEL, prompt_tokens=0, max_tokens=max_tokens, on=on)


@pytest.mark.parametrize(
    ("failure", "raised", "billed"),
    [
        (401, ProviderAuthError, False),
        (402, GatewayError, False),
        (500, GatewayTransportError, True),
        (TimeoutError("no answer"), GatewayTransportError, True),
        (KeyboardInterrupt(), KeyboardInterrupt, True),
    ],
    ids=["401", "402", "500", "timeout", "interrupt"],
)
def test_direct_failed_call_billing_by_status(
    clone: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: int | BaseException,
    raised: type[BaseException],
    billed: bool,
) -> None:
    """A refused call books nothing, any other failure books the upper bound; no hold survives.

    A status comes from the loopback Messages API; a timeout and an
    interrupt are raised by the wait on the shared loop, where the caller
    meets them.
    """
    monkeypatch.setenv("REPOACH_BUDGET_USD", "5")
    monkeypatch.setenv("REPOACH_TRANSPORT_RETRY_WINDOW_S", "0")
    if isinstance(failure, BaseException):

        def broken_wait(coro: Coroutine[Any, Any, Any], *, timeout_s: float) -> Any:
            coro.close()
            raise failure

        monkeypatch.setattr(direct_module._LOOP, "run", broken_wait)
    status = failure if isinstance(failure, int) else 200
    with FakeAnthropicServer(status=status) as server:
        monkeypatch.setenv("REPOACH_ANTHROPIC_BASE_URL", server.base_url)
        with pytest.raises(raised):
            AgentLoop(capability=CapabilityTier.SONNET, max_tokens=500).run_oneshot("x")
    config = load_budget_config(clone, tmp_path / "review.db")
    rows = recent_spend(config)
    if billed:
        (row,) = rows
        assert row.output == 500
        assert row.price_source.endswith("upper bound, call incomplete")
    else:
        assert rows == []
    _assert_no_hold_left(config, max_tokens=500)


def test_a_direct_call_the_upstream_refused_is_not_recorded(
    clone: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REPOACH_BUDGET_USD", "5")
    with FakeAnthropicServer(status=400) as server:
        monkeypatch.setenv("REPOACH_ANTHROPIC_BASE_URL", server.base_url)
        with pytest.raises(ProviderRequestError):
            AgentLoop(capability=CapabilityTier.SONNET, max_tokens=500).run_oneshot("x")
    assert len(server.requests) == 1
    config = load_budget_config(clone, tmp_path / "review.db")
    assert recent_spend(config) == []
    _assert_no_hold_left(config, max_tokens=500)


def test_a_call_recorded_and_released_during_a_judgement_is_still_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The total is read under the hold lock, so another call's record-then-release cannot slip between.

    On the threaded direct route a reviewer's call can be recorded and
    its hold released while another reviewer's call is being judged: read
    outside the lock, the judged call saw neither the row nor the hold and
    was admitted past the budget.
    """
    reset_budget_process_state()
    on = datetime.now(UTC).date()
    config = _config(tmp_path, "1")
    in_flight = reserve(
        config, host=ANTHROPIC_HOST, model=MODEL, prompt_tokens=0, max_tokens=60_000, on=on
    )
    real_state = budget_module.budget_state
    judging = threading.get_ident()
    raced = threading.Event()

    def record_and_release() -> None:
        _spend(config, "0.60")
        in_flight.release()

    def state_while_another_call_finishes(
        cfg: BudgetConfig, *, on: date | None = None
    ) -> BudgetState:
        stale = real_state(cfg, on=on)
        if threading.get_ident() == judging and not raced.is_set():
            raced.set()
            other = threading.Thread(target=record_and_release)
            other.start()
            other.join(timeout=0.5)
        return stale

    monkeypatch.setattr(budget_module, "budget_state", state_while_another_call_finishes)
    with pytest.raises(BudgetExhaustedError):
        reserve(config, host=ANTHROPIC_HOST, model=MODEL, prompt_tokens=0, max_tokens=50_000, on=on)
    monkeypatch.setattr(budget_module, "budget_state", real_state)
    deadline = time.monotonic() + 5
    while budget_state(config).spent_usd < Decimal("0.60") and time.monotonic() < deadline:
        time.sleep(0.01)
    assert budget_state(config).spent_usd == Decimal("0.6")


def test_a_refusal_reaches_the_run_even_when_its_ledger_row_cannot_be_built(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unbuildable(*_args: object, **_kwargs: object) -> None:
        raise ValueError("row cannot be built")

    monkeypatch.setattr(usage_module, "_build_row", unbuildable)
    state = budget_state(_config(tmp_path, "1"))
    refusal = BudgetExhaustedError(
        "budget exhausted: 0.00 of 1.00 USD since 2026-11-15", state=state
    )
    with usage_run("review pr", 1) as run:
        assert (
            record_call(object(), CapabilityTier.OPUS, None, duration_s=0.1, error=refusal) is None
        )
    (event,) = run.budget_snapshot()
    assert event.refusal == "budget_exhausted"
    assert run_budget_json(run)["provider"]["refusal"] == "budget_exhausted"
    assert not run.recorded


def test_is_metered_provider_meters_the_anthropic_host_under_any_name() -> None:
    """0.14, #340: the metering predicate follows the resolved host, not the provider name."""
    assert is_metered_provider("openai_compatible", "api.anthropic.com")
    assert is_metered_provider("anthropic", "")
    assert is_metered_provider("gemini", "generativelanguage.googleapis.com")
    assert not is_metered_provider("openai_compatible", "api.example.com")
    assert not is_metered_provider("claude_code", "")
    assert not is_metered_provider("openai_compatible", "")


def test_resolved_host_reads_the_transport_base_url_and_candidate_host_falls_back() -> None:
    """0.14: the gateway resolves the host from the transport, and only the price key falls back."""
    pointed = SimpleNamespace(_base_url="https://api.anthropic.com/v1")
    other = SimpleNamespace(_base_url="https://api.example.com/v1")
    bare = SimpleNamespace()
    assert resolved_host(pointed) == "api.anthropic.com"
    assert resolved_host(other) == "api.example.com"
    assert resolved_host(bare) == ""
    assert candidate_host(pointed) == "api.anthropic.com"
    assert candidate_host(bare) == DEFAULT_HOST == "api.anthropic.com"
    renamed = ModelRef.parse("openai_compatible/claude-opus-5-5")
    assert is_metered(renamed, resolved_host(pointed))
    assert not is_metered(renamed, resolved_host(other))
    assert not is_metered(renamed, resolved_host(bare))
    assert is_metered(ModelRef.parse("anthropic/claude-opus-5-5"), resolved_host(bare))
    assert not is_metered(ModelRef.parse("claude_code/opus"), resolved_host(bare))
