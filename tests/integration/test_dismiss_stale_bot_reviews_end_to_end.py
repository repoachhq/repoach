"""SP-REVIEW-DISMISS-STALE-BOT-REVIEWS AC5: an approval at a new head dismisses the bot's stale change request.

Issue #393's sequence through ``review pr`` and the real
:class:`~repoach.forge.github.GitHubForge`, with a stubbed ``gh`` that
plays GitHub's reviews in memory: the Tester requests changes at head A,
a maintainer requests changes at A too, the author pushes head B and the
next posting run approves at B. The bot's change request at A is
dismissed with a message naming B and the run; the maintainer's stays
``CHANGES_REQUESTED``.

The finding the Tester raised at A stays open in the ledger (the judge
confirms it again at B), so the team verdict at B is still
``REQUEST_CHANGES`` and the run exits 2: dismissing the forge review
only removes GitHub's stale block, never the evidence gate's.
"""

from __future__ import annotations

import functools
import itertools
import json
import re
from pathlib import Path
from typing import cast

import pytest
import typer

from repoach.cli import review_cmds
from repoach.forge.github import GhResult
from repoach.review import orchestrator
from repoach.review.orchestrator import run_review
from repoach.review.reviewer import BotRole, ReviewComment, ReviewerOutcome, ReviewVerdict
from tests.fixtures.generated_artefacts.harness import Forge, Repo, install

PR = 7
BOT = "bot"
MAINTAINER = "maintainer"
STATES = {"APPROVE": "APPROVED", "REQUEST_CHANGES": "CHANGES_REQUESTED", "COMMENT": "COMMENTED"}


class GitHub(Forge):
    """The harness forge, playing GitHub's ``pulls/<N>/reviews`` and their dismissal in memory.

    ``reviews_listed`` holds the listing as GitHub returns it, two
    reviews per page so the listing the run reads spans several pages. A
    review ``POST`` answers with the created review, ``user.login``
    included, as GitHub does.
    """

    def __init__(self, repo: Repo, head: str) -> None:
        super().__init__(repo, PR, head)
        self.reviews_listed: list[dict[str, object]] = []
        self.dismissals: list[tuple[int, str]] = []
        self._ids = itertools.count(6224734990)

    def add_review(self, login: str, state: str, commit: str, body: str = "") -> dict[str, object]:
        """Append one review to the listing and return it."""
        review: dict[str, object] = {
            "id": next(self._ids),
            "user": {"login": login},
            "state": state,
            "commit_id": commit,
            "body": body,
        }
        self.reviews_listed.append(review)
        return review

    def states(self) -> list[tuple[str, str, str]]:
        """Every review as ``(login, state, commit)``, in listing order."""
        return [
            (str(cast(dict[str, object], r["user"])["login"]), str(r["state"]), str(r["commit_id"]))
            for r in self.reviews_listed
        ]

    def _run(self, args: list[str], *, input_data: str | None = None) -> GhResult:
        endpoint = next((a for a in args[1:] if "/" in a and not a.startswith("-")), "")
        if args[:3] == ["api", "--method", "POST"] and endpoint.endswith(f"/pulls/{PR}/reviews"):
            payload = json.loads(input_data or "{}")
            review = self.add_review(
                BOT, STATES[payload["event"]], payload["commit_id"], str(payload.get("body") or "")
            )
            return GhResult(0, json.dumps(review), "", argv=args)
        if args[:3] == ["api", "--paginate", "--slurp"] and endpoint.endswith(
            f"/pulls/{PR}/reviews"
        ):
            pages = [self.reviews_listed[i : i + 2] for i in range(0, len(self.reviews_listed), 2)]
            return GhResult(0, json.dumps(pages or [[]]), "", argv=args)
        if args[:3] == ["api", "--method", "PUT"] and endpoint.endswith("/dismissals"):
            review_id = int(endpoint.split("/")[-2])
            message = str(json.loads(input_data or "{}")["message"])
            for review in self.reviews_listed:
                if review["id"] == review_id:
                    review["state"] = "DISMISSED"
            self.dismissals.append((review_id, message))
            return GhResult(0, "{}", "", argv=args)
        if endpoint.endswith(f"/issues/{PR}/comments") and "POST" in args:
            return GhResult(0, json.dumps({"id": next(self._ids)}), "", argv=args)
        return super()._run(args, input_data=input_data)


class Tester:
    """A Tester that requests changes with one finding while ``requesting`` is set, else approves."""

    requesting = True

    def __init__(self, **_kwargs: object) -> None:
        self.role = BotRole.TESTER

    def review_diff(self, diff: str, **_kwargs: object) -> ReviewerOutcome:
        if not Tester.requesting:
            return ReviewerOutcome(
                role=BotRole.TESTER,
                verdict=ReviewVerdict.APPROVE,
                summary="ok",
                comments=[],
                model_used="fake",
                elapsed_s=0.0,
                tokens_used=0,
                raw_response="{}",
            )
        return ReviewerOutcome(
            role=BotRole.TESTER,
            verdict=ReviewVerdict.REQUEST_CHANGES,
            summary="one finding",
            comments=[
                ReviewComment(
                    file="scripts/job.sh",
                    line=2,
                    severity="major",
                    body="the env file is sourced before the provider is checked",
                )
            ],
            model_used="fake",
            elapsed_s=0.0,
            tokens_used=0,
            raw_response="{}",
        )


def _review(
    repo: Repo, forge: GitHub, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> tuple[dict[str, object], int]:
    """Run a posting ``review pr 7`` from the checkout through ``forge``; return its JSON and exit code."""
    monkeypatch.chdir(repo.checkout)
    monkeypatch.setattr(review_cmds, "run_review", functools.partial(run_review, forge=forge))
    capsys.readouterr()
    exit_code = 0
    try:
        review_cmds.review_pr(
            PR,
            dry_run=False,
            forge_name=None,
            spec=None,
            provider=None,
            keep_tree=False,
            force=False,
            dry_run_reason="dry run",
            generated_evidence=None,
        )
    except typer.Exit as exited:
        exit_code = exited.exit_code
    out, err = capsys.readouterr()
    assert out, err
    payload: dict[str, object] = json.loads(out)
    return payload, exit_code


def test_an_approval_at_a_new_head_dismisses_the_bots_change_request_and_keeps_the_humans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """AC5: bot RC at A, maintainer RC at A, bot APPROVE at B → A's bot review dismissed, human kept."""
    install(monkeypatch, tmp_path)
    monkeypatch.setattr(orchestrator, "Tester", Tester)
    monkeypatch.setattr(Tester, "requesting", True)
    monkeypatch.setattr(orchestrator, "fire_review_routine", lambda *_a, **_k: None)
    repo = Repo(tmp_path / "repo", {"README.md": "base\n"})
    head_a = repo.push_head({"scripts/job.sh": "#!/bin/sh\n. ./.env\ncheck_provider\n"})
    forge = GitHub(repo, head_a)

    first, first_exit = _review(repo, forge, monkeypatch, capsys)

    assert (first["head_sha"], first_exit) == (head_a, 2)
    assert (BOT, "CHANGES_REQUESTED", head_a) in forge.states()
    assert forge.dismissals == []
    [stale] = [r for r in forge.reviews_listed if r["state"] == "CHANGES_REQUESTED"]
    human = forge.add_review(MAINTAINER, "CHANGES_REQUESTED", head_a)
    head_b = repo.push_head({"scripts/job.sh": "#!/bin/sh\nset -a; . ./.env\ncheck_provider\n"})
    forge._head = head_b
    monkeypatch.setattr(Tester, "requesting", False)

    second, second_exit = _review(repo, forge, monkeypatch, capsys)

    assert second["head_sha"] == head_b
    assert {r["verdict"] for r in cast(list[dict[str, object]], second["reviews"])} == {"APPROVE"}
    assert (second["final_verdict"], second_exit) == ("REQUEST_CHANGES", 2)
    assert [review_id for review_id, _ in forge.dismissals] == [stale["id"]]
    assert stale["state"] == "DISMISSED"
    assert human["state"] == "CHANGES_REQUESTED"
    [(_, message)] = forge.dismissals
    assert re.fullmatch(
        rf"Superseded: repoach review posted a non-blocking verdict at {head_b[:7]} "
        r"\(run [0-9a-f]{12}\)\.",
        message,
    )
    assert not [s for s in forge.states() if s[0] == BOT and s[1] == "CHANGES_REQUESTED"]
