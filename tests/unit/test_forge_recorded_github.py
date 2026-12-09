"""GitHub reports whether a pull request comes from a fork (SP-FORK-GATE-HEAD-REF).

The recorded ``gh pr view`` / ``gh pr list`` fixtures are replayed byte
for byte, so the argv must ask for ``isCrossRepository``; a scripted
``gh`` answer then shows a fork maps to ``is_cross_repository=True``.
The pull head ref ``head_ref_spec`` names is the one ``fetch_head``
fetches.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from repoach.forge.github import GitHubForge
from repoach.forge.recording import Exchange, ReplaySpawn, load_fixture, serialize_result
from tests.forge_fakes import gh_ok, pr_view_stdout, scripted_github

_FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "forge" / "github"


def _replay(case: str, tmp_path: Path) -> Any:
    """Replay one recorded GitHub fixture; every recorded call is consumed."""
    fixture: dict[str, Any] = load_fixture(_FIXTURES / f"{case}.json")
    binary = tmp_path / "gh"
    binary.write_text("")
    forge = GitHubForge(cwd=tmp_path, gh_path=str(binary), bot_login=fixture["bot_username"])
    spawn = ReplaySpawn([Exchange.from_json(c) for c in fixture["calls"]])
    forge._spawn = spawn
    result = getattr(forge, fixture["method"])(*fixture["args"], **fixture["kwargs"])
    assert spawn.exchanges == []
    assert serialize_result(result) == fixture["result"]
    return result


def _json_fields(gh: GitHubForge) -> list[str]:
    return [c.args[0][c.args[0].index("--json") + 1] for c in gh._run.call_args_list]


def test_pull_request_maps_is_cross_repository(tmp_path: Path) -> None:
    """``gh pr view`` asks for ``isCrossRepository``; a fork reads True, a same-repo PR False."""
    recorded = _replay("pull_request", tmp_path)
    assert recorded.is_cross_repository is False

    fork = scripted_github(run=lambda a: gh_ok(pr_view_stdout(7, is_cross_repository=True)))
    same = scripted_github(run=lambda a: gh_ok(pr_view_stdout(8)))

    assert fork.pull_request(7).is_cross_repository is True
    assert same.pull_request(8).is_cross_repository is False
    assert "isCrossRepository" in _json_fields(fork)[0].split(",")


def test_open_pull_requests_asks_for_is_cross_repository(tmp_path: Path) -> None:
    """``gh pr list`` asks for ``isCrossRepository`` and maps each row."""
    recorded = _replay("open_pull_requests", tmp_path)
    assert [pr.is_cross_repository for pr in recorded] == [False, False]

    rows = [
        json.loads(pr_view_stdout(3, is_cross_repository=True)),
        json.loads(pr_view_stdout(4)),
    ]
    gh = scripted_github(run=lambda a: gh_ok(json.dumps(rows)))

    assert [(pr.number, pr.is_cross_repository) for pr in gh.open_pull_requests()] == [
        (3, True),
        (4, False),
    ]
    assert "isCrossRepository" in _json_fields(gh)[0].split(",")


def test_head_ref_spec_is_the_pull_head_ref() -> None:
    """``head_ref_spec`` is ``refs/pull/<N>/head``, the ref ``fetch_head`` fetches."""
    gh = scripted_github()

    assert gh.head_ref_spec(42) == "refs/pull/42/head"
    assert gh.fetch_head(42) == gh.head_ref_spec(42)
    gh._run_git.assert_called_once_with(["fetch", "--quiet", "origin", "refs/pull/42/head"])
