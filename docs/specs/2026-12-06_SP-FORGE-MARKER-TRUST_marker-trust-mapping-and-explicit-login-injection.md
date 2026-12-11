---
id: SP-FORGE-MARKER-TRUST
title: Forge marker trust mapping and explicit login injection
version: 0.2
status: approved
author: coder
created: 2026-12-06
updated: 2026-12-07
owns:
  code: []                            # src/repoach/forge/ remains owned by SP-UNIVERSAL-FORGE
  resources: []
depends_on: [SP-UNIVERSAL-FORGE, SP-RELEASE-PR-CI-RUNS-FOR-THE-BOT-ACTOR, SP-EVIDENCE-SENTINEL-AUTHOR]
provides_to: []
constraints: {}
---

# SP-FORGE-MARKER-TRUST: Forge marker trust mapping and explicit login injection

## Amendment (0.2, 2026-12-07)

Review of PR #386.

- D1: Behavior 4 is the rule. ``marker_trust_logins`` returns the empty
  set when the bot login is empty, before reading any role login. This
  narrows SP-RELEASE-PR-CI-RUNS-FOR-THE-BOT-ACTOR D9 in that one case: a
  merge identity is no longer trusted without a bot login.
- D2: the environment / settings merge identity is injected into GitHub
  only. GitLab receives one only through an explicit ``merge_username``
  override, and a configured value dropped for it is logged. The GitLab
  adapter accepts the parameter, which replaces D9's "the GitLab forge is
  unchanged". A per-forge GitLab setting is tracked in issue #397.
- D3: ``GitLabForge._is_marker_author`` is the adapter's one marker trust
  call site, like GitHub's.
- D4: ``MARKER_TRUST_ROLES`` is a read-only mapping.
- D5: the constructors keep their empty defaults; a test holds that
  production code builds forges only through ``select_forge``.
- D6: an empty ``merge_username`` override disables
  ``REPOACH_MERGE_ACTOR``, held by a test.

## Intent

Move the hard-coded trust rule for the merge-attempts marker from the
GitHub adapter into a protocol-level mapping, and make both the review-bot
login and the merge identity login explicit constructor arguments that the
factory injects, so neither adapter's constructor reads global settings.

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
resolves the merge identity, under the per-forge rule of G2.

## Goals

- G1: The marker→extra-trust-role mapping lives in the protocol
  (:data:`~repoach.forge.protocol.MARKER_TRUST_ROLES`) and names only the
  merge-attempts marker mapping to the ``merge`` role.
- G2: Both forges take the merge identity as an explicit constructor
  parameter (``merge_login`` / ``merge_username``) and build a per-role
  login map at construction time. The environment / settings merge
  identity is injected into GitHub only; GitLab receives one only through
  an explicit override. A per-forge GitLab setting is tracked in issue
  #397.
- G3: Neither adapter calls :func:`~repoach.core.config.get_settings` in
  its constructor; trust decisions are driven solely by the injected
  logins (fail-closed: an empty bot login admits nobody, an empty role
  login adds nobody).
- G4: The factory injects the bot login into both forges, and beside it
  the merge identity G2 allows: a caller override on either forge,
  otherwise ``REPOACH_MERGE_ACTOR`` on GitHub and nothing on GitLab.

## Non-Goals

- NG1: Changing the branch-default settings reads in
  :meth:`GitHubForge._pr_create` (reached from
  :meth:`GitHubForge.create_pull_request`, uses
  :attr:`~repoach.core.config.Settings.release_branch`) or
  :meth:`GitHubForge._required_check_names` (reached from
  :meth:`GitHubForge.ci_status`, uses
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
MARKER_TRUST_ROLES: Mapping[str, str] = MappingProxyType(
    {MERGE_ATTEMPTS_MARKER: MERGE_IDENTITY_ROLE}
)

def marker_trust_logins(
    bot_username: str, marker: str, role_logins: Mapping[str, str]
) -> frozenset[str]:
    """Logins admitted for ``marker``; empty when ``bot_username`` is."""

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
2. The constructor builds ``self._role_logins = {MERGE_IDENTITY_ROLE:
   merge_login}`` and never reads :func:`~repoach.core.config.get_settings`.
3. :meth:`GitHubForge._is_marker_author` and
   :meth:`GitLabForge._is_marker_author` both delegate to
   :func:`~repoach.forge.protocol.marker_author`.

### Edge cases

- Missing author (GitHub payload without ``user`` / GitLab note without
  ``author``) → empty string → never trusted.
- The factory gives GitHub ``REPOACH_MERGE_ACTOR`` when it is set; an
  explicit ``merge_username`` argument overrides it on either forge.
- GitLab without that argument gets an empty merge identity; if
  ``REPOACH_MERGE_ACTOR`` is set, the factory logs the warning
  ``forge.merge_actor_dropped``.
- When ``merge_login`` is empty (default or explicit), the merge
  identity is not trusted even if the environment sets
  ``REPOACH_MERGE_ACTOR``.

### Operator note

``REPOACH_MERGE_ACTOR`` names a GitHub login. It is not carried over to
GitLab, where whoever holds the same name could write a trusted
merge-attempts note. Until issue #397 adds a GitLab setting, a GitLab
forge built without the override trusts merge-attempts notes from the bot
only.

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
- Only the adapters' constructors stopped reading settings. The factory's
  ``get_settings`` call is the one such read on the construction path;
  the method reads of ``repoach.forge.github`` named in NG1 remain.

## Acceptance Criteria

- [ ] AC1: ``MARKER_TRUST_ROLES`` maps exactly
  ``MERGE_ATTEMPTS_MARKER`` → ``merge``; ``ARCHIVE_MARKER`` absent.
  → ``tests/unit/test_forge_marker_trust.py::test_only_the_merge_attempts_marker_maps_an_extra_role``
- [ ] AC2: ``marker_trust_logins`` admits the bot for every marker, adds
  the role login only for the mapped marker, and admits nobody when the
  bot login is empty, on both forges. →
  ``tests/unit/test_forge_marker_trust.py::test_marker_trust_logins_admits_the_bot_for_every_marker``,
  ``tests/unit/test_forge_marker_trust.py::test_role_login_is_admitted_for_the_mapped_marker_only``,
  ``tests/unit/test_forge_marker_trust.py::test_marker_trust_logins_fails_closed_on_empty_logins``,
  ``tests/unit/test_forge_marked_comments.py::test_an_empty_bot_login_trusts_no_marker_on_either_forge``,
  ``tests/unit/test_forge_github.py::test_merge_attempts_marker_ignores_comments_without_author``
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
  ``GitHubForge``; for ``GitLabForge`` it drops it and logs the drop, and
  logs nothing when it is unset. →
  ``tests/unit/test_forge_select.py::test_factory_injects_the_merge_actor_into_the_github_forge``,
  ``tests/unit/test_forge_select.py::test_factory_drops_the_merge_actor_for_the_gitlab_forge``,
  ``tests/unit/test_forge_select.py::test_gitlab_forge_without_a_merge_actor_logs_no_drop_warning``
- [ ] AC7: The ``merge_username`` factory argument overrides
  ``REPOACH_MERGE_ACTOR``, and is the only way the factory gives GitLab a
  merge identity. →
  ``tests/unit/test_forge_select.py::test_merge_username_override_wins_over_the_environment``,
  ``tests/unit/test_forge_select.py::test_an_explicit_merge_username_override_reaches_the_gitlab_forge``
- [ ] AC8: Parity: both forges admit the injected merge identity for the
  merge-attempts marker only; with empty merge login they admit nobody
  new. →
  ``tests/unit/test_forge_marked_comments.py::test_the_merge_attempts_marker_trusts_the_injected_merge_identity``
- [ ] AC9: A GitLab note without an author is never trusted. →
  ``tests/unit/test_forge_marked_comments.py::test_gitlab_note_without_author_never_trusted``
- [ ] AC10: ``MARKER_TRUST_ROLES`` refuses assignment. →
  ``tests/unit/test_forge_marker_trust.py::test_marker_trust_roles_is_read_only``
- [ ] AC11: Production code builds forges only in
  ``repoach.forge.select``. →
  ``tests/unit/test_forge_select.py::test_production_code_builds_forges_only_through_select_forge``
- [ ] AC12: An empty ``merge_username`` override disables
  ``REPOACH_MERGE_ACTOR``. →
  ``tests/unit/test_forge_select.py::test_an_empty_merge_username_override_disables_the_environment_actor``
- [ ] AC13: The GitLab upsert of the merge-attempts note edits the
  oldest of the bot's and the merge identity's, deletes the other and
  leaves a stranger's. →
  ``tests/unit/test_forge_marked_comments.py::test_gitlab_upsert_attempt_keeps_oldest_when_bot_and_merge_identity_both_commented``

## Open Questions

None.
