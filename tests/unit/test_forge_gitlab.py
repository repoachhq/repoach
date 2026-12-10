"""GitLab reports whether a merge request comes from a fork (SP-FORK-GATE-HEAD-REF).

A merge request is cross-repository when its source and target project
ids are both integers and differ; any missing or non-integer id reads as
same-repository. The merge request head ref ``head_ref_spec`` names is
the one ``fetch_head`` fetches, and the local bench forge names the
commit its ``fetch_head`` returns.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from repoach.bench.local_forge import LocalDiffForge
from repoach.forge.gitlab import GitLabForge, pull_request_from_gitlab
from repoach.forge.recording import Exchange, ReplaySpawn, load_fixture

_FETCH_HEAD = Path(__file__).resolve().parent.parent / "fixtures" / "forge" / "gitlab"


def _mr(**ids: object) -> dict[str, object]:
    return {"iid": 5, "title": "t", "state": "opened", "source_branch": "feat/x", **ids}


@pytest.mark.parametrize(
    ("ids", "expected"),
    [
        ({"source_project_id": 11, "target_project_id": 22}, True),
        ({"source_project_id": 22, "target_project_id": 22}, False),
        ({"source_project_id": 11}, False),
        ({"target_project_id": 22}, False),
        ({"source_project_id": "11", "target_project_id": 22}, False),
        ({"source_project_id": None, "target_project_id": 22}, False),
        ({"source_project_id": True, "target_project_id": 22}, False),
        ({}, False),
    ],
)
def test_cross_repository_needs_two_differing_int_project_ids(
    ids: dict[str, object], expected: bool
) -> None:
    """Only two integer project ids that differ make a merge request cross-repository."""
    assert pull_request_from_gitlab(_mr(**ids)).is_cross_repository is expected


def test_head_ref_spec_is_the_merge_request_head_ref(tmp_path: Path) -> None:
    """``head_ref_spec`` is ``refs/merge-requests/<iid>/head``, the ref ``fetch_head`` fetches."""
    fixture: dict[str, Any] = load_fixture(_FETCH_HEAD / "fetch_head.json")
    gitlab = GitLabForge(cwd=tmp_path, glab_path=str(tmp_path / "glab"), bot_username="bot")
    gitlab._spawn = ReplaySpawn([Exchange.from_json(c) for c in fixture["calls"]])

    assert gitlab.head_ref_spec(7) == "refs/merge-requests/7/head"
    assert gitlab.fetch_head(7) == gitlab.head_ref_spec(7)


def test_local_bench_head_ref_spec_is_the_commit_fetch_head_returns(tmp_path: Path) -> None:
    """The bench forge has no remote: its head ref is the head commit ``fetch_head`` returns."""
    bench = LocalDiffForge(tmp_path, number=3, base_sha="b" * 40, head_sha="a" * 40, title="t")

    assert bench.head_ref_spec(3) == "a" * 40
    assert bench.head_ref_spec(3) == bench.fetch_head(3)
