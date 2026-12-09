"""Truthful boundary fakes for the ``Forge`` protocol, shared by both suites.

Two shapes, both faking only what crosses the process boundary:

* :func:`scripted_github` — the real :class:`~repoach.forge.github.GitHubForge`
  whose ``gh`` and ``git`` subprocess seams (``_run`` / ``_run_git``)
  are :class:`~unittest.mock.MagicMock` objects driven by a side-effect
  callable. Every protocol method runs its real argv construction and
  payload parsing, so a test pins the exact ``gh`` calls repoach makes.
* :func:`gh_ok` / :func:`pr_view_stdout` — canned results for those seams.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from unittest.mock import MagicMock

from repoach.forge.github import GitHubForge
from repoach.forge.runner import CommandResult
from repoach.review.merge_gate import MergeFacts
from repoach.review.open_threads import OpenThreads

RunSide = Callable[[list[str]], CommandResult]


def gh_ok(stdout: str = "", *, argv: list[str] | None = None) -> CommandResult:
    """A successful ``gh`` / ``git`` result carrying ``stdout``."""
    return CommandResult(returncode=0, stdout=stdout, stderr="", argv=argv or ["gh"])


def gh_fail(stderr: str = "boom", *, returncode: int = 1) -> CommandResult:
    """A failed ``gh`` / ``git`` result carrying ``stderr``."""
    return CommandResult(returncode=returncode, stdout="", stderr=stderr, argv=["gh"])


def pr_view_stdout(
    number: int = 1,
    *,
    head_ref: str = "feat/x",
    base_ref: str = "develop",
    state: str = "OPEN",
    head_sha: str = "",
    title: str = "",
    body: str = "",
    author: str = "dev",
    is_cross_repository: bool = False,
) -> str:
    """The JSON ``gh pr view --json …`` prints for a PR with these fields."""
    return json.dumps(
        {
            "number": number,
            "title": title,
            "body": body,
            "headRefName": head_ref,
            "baseRefName": base_ref,
            "author": {"login": author},
            "state": state,
            "url": f"https://github.com/o/r/pull/{number}",
            "headRefOid": head_sha,
            "isDraft": False,
            "isCrossRepository": is_cross_repository,
        }
    )


def scripted_github(
    run: RunSide | None = None,
    git: RunSide | None = None,
    *,
    bot_login: str = "github-actions[bot]",
    threads: Sequence[Mapping[str, object]] = (),
) -> GitHubForge:
    """A real :class:`GitHubForge` whose subprocess seams are scripted mocks.

    Args:
        run: Answers each ``gh`` argv (without the binary); default: empty success.
        git: Answers each ``git`` argv; default: empty success.
        bot_login: The trusted bot identity.
        threads: The ``reviewThreads`` nodes a GraphQL thread read is
            answered with, before ``run`` is asked; default: none, the
            pull request has no review thread.

    Returns:
        The forge; ``forge._run`` / ``forge._run_git`` are the mocks, so
        ``call_args_list`` lists every argv the code under test sent.
    """
    forge = GitHubForge(gh_path="/nonexistent/gh", bot_login=bot_login)
    answer = run or (lambda a: gh_ok(argv=a))

    def side_effect(args: list[str], input_data: str | None = None) -> CommandResult:
        if args[:2] == ["api", "graphql"] and "reviewThreads" in args[-1]:
            return gh_ok(json.dumps([threads_page(threads)]), argv=args)
        return answer(args)

    forge._run = MagicMock(side_effect=side_effect)
    forge._run_git = MagicMock(side_effect=git or (lambda a: gh_ok(argv=a)))
    return forge


def threads_page(nodes: Sequence[Mapping[str, object]], *, more: bool = False) -> dict[str, object]:
    """One page of the GraphQL ``reviewThreads`` answer carrying ``nodes``."""
    connection = {"pageInfo": {"hasNextPage": more, "endCursor": None}, "nodes": list(nodes)}
    return {"data": {"repository": {"pullRequest": {"reviewThreads": connection}}}}


def thread_node(root_id: int, *, resolved: bool, path: str = "", line: int | None = None) -> dict:
    """One ``reviewThreads`` node as GitHub answers it."""
    return {
        "isResolved": resolved,
        "resolvedBy": {"login": "maintainer"} if resolved else None,
        "path": path,
        "line": line,
        "originalLine": line,
        "comments": {"nodes": [{"databaseId": root_id}]},
    }


NO_OPEN_THREADS = json.dumps([threads_page([])])
"""The ``gh api graphql`` answer of a pull request with no review thread."""


def no_open_threads(facts: MergeFacts) -> MergeFacts:
    """``facts`` as read from a forge that reports no open review thread."""
    return facts.with_threads(OpenThreads(read=True))
