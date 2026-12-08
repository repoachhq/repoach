"""A review that outruns the budget finishes on the subscription and says so (SP-ANTHROPIC-BUDGET-GUARD AC3, C1, C5).

End to end on fakes: the real ``review pr`` CLI, orchestrator and
reviewers, each reviewer's real ``AgentLoop`` speaking ``repoach/v1`` to
the real gateway app through :class:`ProxyGatewayClient`; the gateway
walks ``anthropic/claude-opus-5-5`` then ``claude_code/opus``, two fake
providers that count their requests.  No network, no key, no spend.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import AsyncIterator, Iterator
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from typer.testing import CliRunner

from repoach.agent_engine import adapters
from repoach.agent_engine.adapters import ProxyGatewayClient
from repoach.agent_engine.agent_loop import AgentLoop
from repoach.cli.review_cmds import EXIT_REVIEW_ERROR, review_app
from repoach.core import config as core_config
from repoach.llm.capability import CapabilityTier
from repoach.llm_proxy.api.app import create_app
from repoach.llm_proxy.config.settings import get_settings
from repoach.llm_proxy.routing import reset_breaker
from repoach.providers.budget import anthropic_spend, reset_budget_process_state
from repoach.review import reviewer as reviewer_module
from repoach.review.orchestrator import ReviewTeamOrchestrator, TeamOutcome
from repoach.review.reviewer import Architect, Scribe, Sentinel
from tests.unit.test_budget_gate_dispatch import CountingProvider, FakeRegistry
from tests.unit.test_review_team import _StubGitHubForge
from tests.unit.test_universal_install import _repo

pytestmark = pytest.mark.usefixtures("base_resolves")
"""These tests run on a fake clone; ``base_resolves`` (``tests/conftest.py``) lets the base resolve."""

APPROVE = json.dumps({"verdict": "APPROVE", "summary": "looks right", "comments": []})
SINCE = date(2026, 11, 15)
FALLBACK_LINE = re.compile(
    r"^budget exhausted: \d+\.\d\d of \d+\.\d\d USD since \d{4}-\d{2}-\d{2}; "
    r"reviewed on the subscription",
    re.MULTILINE,
)
STDERR_FALLBACK_LINE = re.compile(
    r"^repoach: budget exhausted: \d+\.\d\d of \d+\.\d\d USD since \d{4}-\d{2}-\d{2}; "
    r"reviewed on the subscription \(claude_code/opus\)$",
    re.MULTILINE,
)
ROLES = (
    ("Architect", Architect),
    ("Sentinel", Sentinel),
    ("Tester", reviewer_module.Tester),
    ("Scribe", Scribe),
)


SCHEDULES = ("in_flight", "one_at_a_time")
"""How the four reviewers reach the metered upstream.

``in_flight``: every reviewer's call reaches an upstream before any
answers (:class:`GatedProvider`), so every admission sees held
estimates only.  ``one_at_a_time``: one reviewer runs at a time
(``ReviewTeamOrchestrator(max_workers=1)``), so every admission after the
first sees a recorded row.
"""

GATE_TIMEOUT_S = 20.0

BUDGET = "0.10"
"""The budget of both next-hop tests, chosen to refuse under every schedule.

Every estimate is at least 0.03 USD (1500 output tokens at 20 USD/Mtok),
so four held estimates pass 0.10 and the guard refuses at least one call
whatever the prompt length.  One recorded call (30 000 input tokens at
4 USD/Mtok plus 100 output tokens, 0.122 USD) already passes 0.10, so one
reviewer at a time gets one metered call and three on the tail.  The
first call is admitted while its estimate stays under 0.10, which holds
for prompts up to about 56 000 characters.
"""


class GatedProvider(CountingProvider):
    """A slow metered upstream: it answers once every reviewer's call has reached an upstream.

    A call the guard refused goes straight to ``tail``, so the gate opens
    once the calls waiting here plus the tail's requests make one per role.
    """

    def __init__(self, text: str, *, input_tokens: int, output_tokens: int) -> None:
        super().__init__(text, input_tokens=input_tokens, output_tokens=output_tokens)
        self.arrived = 0
        self.tail: CountingProvider | None = None

    async def stream_response(
        self, request: Any, input_tokens: int = 0, *, request_id: str | None = None
    ) -> AsyncIterator[str]:
        self.arrived += 1
        deadline = time.monotonic() + GATE_TIMEOUT_S
        while self.arrived + (self.tail.requests if self.tail else 0) < len(ROLES):
            if time.monotonic() > deadline:
                raise AssertionError("gate never opened")
            await asyncio.sleep(0.005)
        async for chunk in super().stream_response(request, input_tokens, request_id=request_id):
            yield chunk


class _Shim:
    """Stands for ``httpx.Client(...)`` in the adapter: the open gateway test client."""

    def __init__(self, client: TestClient) -> None:
        self._client = client

    def __enter__(self) -> TestClient:
        return self._client

    def __exit__(self, *_exc: object) -> None:
        return None


@pytest.fixture(params=SCHEDULES)
def gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> Iterator[dict[str, Any]]:
    reset_breaker()
    reset_budget_process_state()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg_config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    for name in ("REPOACH_BUDGET_DB_PATH", "REPOACH_BUDGET_WARN_RATIO", "REPOACH_BUDGET_USD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("REPOACH_BUDGET_SINCE", SINCE.isoformat())
    monkeypatch.setenv("REPOACH_ANTHROPIC_AUTH_TOKEN", "test-token")
    monkeypatch.setenv("MODEL_OPUS", "anthropic/claude-opus-5-5,claude_code/opus")
    monkeypatch.setenv("REPOACH_TRANSPORT_RETRY_WINDOW_S", "0")
    repo = _repo(tmp_path / "clone")
    monkeypatch.chdir(repo)
    monkeypatch.setattr(core_config, "_settings", None)
    get_settings.cache_clear()
    request.addfinalizer(get_settings.cache_clear)
    request.addfinalizer(reset_budget_process_state)
    state_db = tmp_path / "gateway-state.db"
    monkeypatch.setattr(get_settings(), "anthropic_auth_token", "test-token")
    monkeypatch.setattr(get_settings(), "breaker_probe_seed_db", str(state_db))
    monkeypatch.setattr(get_settings(), "breaker_state_persist_enabled", False)
    monkeypatch.setattr("time.sleep", lambda *_a, **_kw: None)
    schedule = request.param
    tail = CountingProvider(APPROVE, input_tokens=1000, output_tokens=100)
    metered: CountingProvider
    if schedule == "in_flight":
        gated = GatedProvider(APPROVE, input_tokens=30_000, output_tokens=100)
        gated.tail = tail
        metered = gated
    else:
        metered = CountingProvider(APPROVE, input_tokens=30_000, output_tokens=100)
    app = create_app()
    with TestClient(app) as client:
        app.state.provider_registry = FakeRegistry({"anthropic": metered, "claude_code": tail})
        monkeypatch.setattr(adapters.httpx, "Client", lambda **_kw: _Shim(client))

        def build(cls: type) -> Any:
            loop = AgentLoop(capability=CapabilityTier.OPUS)
            loop._client = ProxyGatewayClient(
                base_url="http://testserver", api_key="test-token", timeout_s=30.0
            )
            return cls(loop=loop)

        for name, cls in ROLES:
            monkeypatch.setattr(
                f"repoach.review.orchestrator.{name}", lambda _cls=cls, **_kw: build(_cls)
            )
        yield {
            "repo": repo,
            "state_db": state_db,
            "metered": metered,
            "tail": tail,
            "schedule": schedule,
            "max_workers": len(ROLES) if schedule == "in_flight" else 1,
        }


def _review(tmp_path: Path, forge: _StubGitHubForge, gateway: dict[str, Any]):
    def review(pr_number: int, **kwargs: Any) -> TeamOutcome:
        return ReviewTeamOrchestrator(
            forge=forge,
            db_path=tmp_path / "review.db",
            post_to_github=kwargs["post"],
            repo_root=tmp_path,
            max_workers=gateway["max_workers"],
        ).review_pr(pr_number)

    return review


def _spend_rows(state_db: Path) -> int:
    engine = create_engine(f"sqlite:///{state_db}")
    with engine.connect() as conn:
        return int(conn.execute(select(func.count()).select_from(anthropic_spend)).scalar() or 0)


@pytest.mark.usefixtures("base_resolves")
def test_review_pr_completes_on_the_subscription_and_names_it_in_json_and_comment(
    tmp_path: Path, gateway: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REPOACH_BUDGET_USD", BUDGET)
    forge = _StubGitHubForge()
    forge.base_ref_name = "develop"
    with patch("repoach.cli.review_cmds.run_review", _review(tmp_path, forge, gateway)):
        result = CliRunner().invoke(review_app, ["pr", "288"])

    payload = json.loads(result.stdout)
    assert payload["final_verdict"] == "APPROVE", result.output
    metered, tail = gateway["metered"].requests, gateway["tail"].requests
    assert metered >= 1 and tail >= 1 and metered + tail == len(ROLES)
    if gateway["schedule"] == "one_at_a_time":
        assert (metered, tail) == (1, 3)
    assert metered == _spend_rows(gateway["state_db"])
    assert payload["provider"]["refusal"] == "budget_exhausted"
    assert payload["provider"]["served_by"] == "claude_code/opus"
    assert len(payload["provider"]["served_by_reviewer"]) == tail
    assert any(FALLBACK_LINE.match(note) for note in payload["provider"]["notes"])
    assert payload["cost"]["review_usd"] is not None
    assert payload["cost"]["budget"]["budget_usd"] == BUDGET
    assert STDERR_FALLBACK_LINE.search(result.stderr)
    assert re.search(r"^repoach: cost: \d+\.\d\d USD \(budget ", result.stderr, re.MULTILINE)
    (archive,) = forge.archive_calls
    assert FALLBACK_LINE.search(archive["body"])


def test_review_pr_dry_run_counts_the_metered_calls_and_the_tail(
    tmp_path: Path, gateway: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REPOACH_BUDGET_USD", BUDGET)
    forge = _StubGitHubForge()
    with patch("repoach.cli.review_cmds.run_review", _review(tmp_path, forge, gateway)):
        result = CliRunner().invoke(review_app, ["pr", "288", "--dry-run"])

    payload = json.loads(result.stdout)
    metered, tail = gateway["metered"].requests, gateway["tail"].requests
    assert metered >= 1 and tail >= 1 and metered + tail == len(ROLES)
    if gateway["schedule"] == "one_at_a_time":
        assert (metered, tail) == (1, 3)
    assert metered == _spend_rows(gateway["state_db"])
    assert payload["provider"]["refusal"] == "budget_exhausted"
    assert len(payload["provider"]["served_by_reviewer"]) == tail
    assert STDERR_FALLBACK_LINE.search(result.stderr)
    assert forge.archive_calls == []


def test_review_pr_ends_error_under_refuse(
    tmp_path: Path, gateway: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REPOACH_BUDGET_USD", "0.001")
    monkeypatch.setenv("REPOACH_BUDGET_ON_EXHAUSTED", "refuse")
    forge = _StubGitHubForge()
    with patch("repoach.cli.review_cmds.run_review", _review(tmp_path, forge, gateway)):
        result = CliRunner().invoke(review_app, ["pr", "288"])

    assert result.exit_code == EXIT_REVIEW_ERROR, result.output
    payload = json.loads(result.stdout)
    assert payload["final_verdict"] == "ERROR"
    assert gateway["metered"].requests == 0
    assert gateway["tail"].requests == 0
    assert payload["provider"]["refusal"] == "budget_exhausted"
    assert payload["provider"]["served_by"] is None
    notes = payload["provider"]["notes"]
    assert notes and all(
        note.startswith(f"budget exhausted: 0.00 of 0.00 USD since {SINCE.isoformat()}")
        and "next hop not taken" in note
        for note in notes
    )
    assert "next hop not taken" in result.stderr
    assert forge.posted_reviews == []
