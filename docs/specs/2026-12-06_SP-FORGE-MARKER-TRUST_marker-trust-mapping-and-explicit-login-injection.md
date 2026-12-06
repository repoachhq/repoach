---
id: SP-FORGE-MARKER-TRUST
title: Forge marker trust mapping and explicit login injection
version: 0.1
status: draft
author: coder
created: 2026-12-06
updated: 2026-12-06
owns:
  code: []                            # src/repoach/forge/ remains owned by SP-UNIVERSAL-FORGE
  resources: []
depends_on: [SP-UNIVERSAL-FORGE, SP-RELEASE-PR-CI-RUNS-FOR-THE-BOT-ACTOR, SP-EVIDENCE-SENTINEL-AUTHOR]
provides_to: []
constraints: {}
---

# SP-FORGE-MARKER-TRUST: Forge marker trust mapping and explicit login injection

## Intent

Move the hard-coded trust rule for the merge-attempts marker from the
GitHub adapter into a protocol-level mapping, and make both the review-bot
login and the merge identity login explicit constructor arguments that the
factory injects, so neither adapter reads global settings directly.

## Context

:mod:`repoach.forge.github.GitHubForge` hard-coded that only
:data:`~repoach.forge.protocol.MERGE_ATTEMPTS_MARKER` admitted the
merge identity (:attr:`~repoach.core.config.Settings.merge_actor`), while
the review bot (:attr:`~repoach.core.config.Settings.review_bot_login`)
was trusted for every marker. Both logins were read from the global
:func:`~repoach.core.config.get_settings` singleton inside the
constructor.  :mod:`repoach.forge.gitlab.GitLabForge` trusted only the
bot identity and had no concept of a merge identity.

The factory :func:`~repoach.forge.select.select_forge` already resolves
the bot identity from environment / file / forge default.  It now also
resolves the merge identity and injects both.

## Goals

- G1: The marker→extra-trust-role mapping lives in the protocol
  (:data:`~repoach.forge.protocol.MARKER_TRUST_ROLES`) and names only the
  merge-attempts marker mapping to the ``merge`` role.
- G2: Both forges receive the merge identity as an explicit
  constructor parameter (``merge_login`` / ``merge_username``) and
  build a per-role login map at construction time.
- G3: Neither adapter calls :func:`~repoach.core.config.get_settings` in
  its constructor; trust decisions are driven solely by the injected
  logins (fail-closed: an empty login admits nobody).
- G4: The factory resolves ``REPOACH_MERGE_ACTOR`` (or a caller override)
  and injects it alongside the bot login into both forges.

## Non-Goals

- NG1: Changing the branch-default settings reads in
  :meth:`GitHubForge.open_pull_requests` (line 899, uses
  :attr:`~repoach.core.config.Settings.release_branch`) or
  :meth:`GitHubForge.ci_status` (line 1754, uses
  :attr:`~repoach.core.config.Settings.integration_branch`). Those are
  separate concerns.
- NG2: Modifying the CI workflow gate for the App token mint step
  (`.github/workflows/auto-review.yml` ~1360) — tracked separately.
- NG3: Factoring the release-head identity clause across workflow jobs
  — tracked separately.

## Assumptions

- A1: The factory is the single constructor callers use (SP-UNIVERSAL-FORGE G4).
- A2: The merge identity, when set, is a valid forge login; an empty
  string means "trust nobody new" (fail-closed).
- A3: The marker set is closed: only ``MERGE_ATTEMPTS_MARKER`` admits
  an extra role today; adding another marker requires a new spec.

## Interface

### Protocol additions (:mod:`repoach.forge.protocol`)

```python
MERGE_IDENTITY_ROLE = "merge"
MARKER_TRUST_ROLES: dict[str, str] = {MERGE_ATTEMPTS_MARKER: MERGE_IDENTITY_ROLE}

def marker_trust_logins(
    bot_username: str, marker: str, role_logins: Mapping[str, str]
) -> frozenset[str]:
    """Every non-empty login admitted for ``marker``."""

def marker_author(
    bot_username: str, author: str, marker: str, role_logins: Mapping[str, str]
) -> bool:
    """Fail-closed: ``author`` matches one of :func:`marker_trust_logins``."""
```

### :class:`~repoach.forge.github.GitHubForge`

```python
def __init__(
    self,
    *,
    cwd: Path | None = None,
    gh_path: str | None = None,
    timeout_s: int = 60,
    bot_login: str = "",
    read_only: bool = False,
    refusal: WriteRefusal = WriteRefusal.POSTING_DISABLED,
    merge_login: str = "",
) -> None:
    ...
```

### :class:`~repoach.forge.gitlab.GitLabForge`

```python
def __init__(
    self,
    *,
    cwd: Path | None = None,
    glab_path: str | None = None,
    timeout_s: int = 120,
    bot_username: str = "",
    merge_username: str = "",
    project: str = PROJECT,
    read_only: bool = False,
    refusal: WriteRefusal = WriteRefusal.POSTING_DISABLED,
) -> None:
    ...
```

### :func:`~repoach.forge.select.select_forge`

```python
def select_forge(
    resolved: ResolvedProjectConfig | None = None,
    *,
    override: str | None = None,
    cwd: Path | None = None,
    bot_username: str | None = None,
    merge_username: str | None = None,
) -> Forge:
    ...
```

## Behavior

### Nominal (marker trust mapping)

1. The bot identity may author a comment carrying *any* marker.
2. The merge identity may author a comment carrying the marker
   :data:`~repoach.forge.protocol.MARKER_TRUST_ROLES` maps to
   :data:`~repoach.forge.protocol.MERGE_IDENTITY_ROLE` (today:
   ``MERGE_ATTEMPTS_MARKER`` only).
3. An unknown marker admits the bot alone.
4. An empty bot login admits nobody for every marker.
5. An empty role login admits nobody extra for the mapped marker.

### Nominal (explicit login injection)

1. The caller (factory or test) supplies ``bot_login`` / ``bot_username``
   and ``merge_login`` / ``merge_username`` at construction.
2. The adapter builds ``self._role_logins = {MERGE_IDENTITY_ROLE:
   merge_login}`` and never reads :func:`~repoach.core.config.get_settings`.
3. :meth:`GitHubForge._is_marker_author` and
   :meth:`GitLabForge._marked_notes` both delegate to
   :func:`~repoach.forge.protocol.marker_author`.

### Edge cases

- Missing author (GitHub payload without ``user`` / GitLab note without
  ``author``) → empty string → never trusted.
- ``merge_login`` provided by the factory when ``REPOACH_MERGE_ACTOR``
  is set; an explicit ``merge_username`` argument overrides it.
- When ``merge_login`` is empty (default or explicit), the merge
  identity is not trusted even if the environment sets
  ``REPOACH_MERGE_ACTOR``.

## Architecture Impact

- Adds dependency: ``SP-FORGE-MARKER-TRUST`` → ``SP-UNIVERSAL-FORGE``
  (the forge package is owned there; this spec amends its behaviour).
- Adds dependency: ``SP-FORGE-MARKER-TRUST`` →
  ``SP-RELEASE-PR-CI-RUNS-FOR-THE-BOT-ACTOR`` (the merge-attempts
  marker semantics).
- Adds dependency: ``SP-FORGE-MARKER-TRUST`` →
  ``SP-EVIDENCE-SENTINEL-AUTHOR`` (the fail-closed bot trust rule).
- New cross-module import: ``repoach.forge.select`` imports
  ``repoach.core.config.get_settings`` (already present in
  ``repoach.forge.github``; no new forbidden edge).

## Acceptance Criteria

- [ ] AC1: ``MARKER_TRUST_ROLES`` maps exactly
  ``MERGE_ATTEMPTS_MARKER`` → ``merge``; ``ARCHIVE_MARKER`` absent.
  → ``tests/unit/test_forge_marker_trust.py::test_only_the_merge_attempts_marker_maps_an_extra_role``
- [ ] AC2: ``marker_trust_logins`` admits the bot for every marker, adds
  the role login only for the mapped marker, and fails closed on empty
  logins. → ``tests/unit/test_forge_marker_trust.py`` (four tests).
- [ ] AC3: ``marker_author`` never matches an empty author or a
  stranger; matches the merge identity only for the mapped marker.
  → ``tests/unit/test_forge_marker_trust.py::test_marker_author_never_matches_an_empty_author``
- [ ] AC4: ``GitHubForge._is_marker_author`` reads only the injected
  logins, never global settings. →
  ``tests/unit/test_forge_github.py::test_constructor_reads_no_global_settings``
- [ ] AC5: An empty injected ``merge_login`` trusts nobody new even if
  ``REPOACH_MERGE_ACTOR`` is set; the injected value is trusted.
  → ``tests/unit/test_forge_github.py::test_merge_login_is_injected_not_read_from_settings``
- [ ] AC6: The factory injects ``REPOACH_MERGE_ACTOR`` into
  ``GitHubForge`` and ``GitLabForge``. →
  ``tests/unit/test_forge_select.py::test_factory_injects_the_merge_actor_into_the_github_forge``,
  ``tests/unit/test_forge_select.py::test_factory_injects_the_merge_actor_into_the_gitlab_forge``
- [ ] AC7: The ``merge_username`` factory argument overrides
  ``REPOACH_MERGE_ACTOR``. →
  ``tests/unit/test_forge_select.py::test_merge_username_override_wins_over_the_environment``
- [ ] AC8: Parity: both forges admit the injected merge identity for the
  merge-attempts marker only; with empty merge login they admit nobody
  new. →
  ``tests/unit/test_forge_marked_comments.py::test_the_merge_attempts_marker_trusts_the_injected_merge_identity``

## Open Questions

None.
