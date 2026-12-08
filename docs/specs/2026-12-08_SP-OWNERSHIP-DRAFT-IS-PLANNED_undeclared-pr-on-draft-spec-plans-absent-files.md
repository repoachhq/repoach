---
id: SP-OWNERSHIP-DRAFT-IS-PLANNED
title: An undeclared PR resolved by ownership against a draft spec keeps absent-file selectors planned
version: 0.1
status: approved
author: agent
created: 2026-12-08
updated: 2026-12-08

owns:
  code: []
  resources: []

depends_on: [SP-PLAN-SELECTOR-AUDIT-WIRE, SP-APPROVED-SPEC-WITHOUT-PLAN-GRADES-ITS-ACS]
provides_to: []

constraints: {}
---

# An undeclared PR resolved by ownership against a draft spec keeps absent-file selectors planned

## Intent

When an undeclared pull request touches a file owned by a `draft` or
`proposed` spec, ownership resolution grades it against that spec so
existing acceptance tests cannot regress silently, without blocking the
PR on future-slice test files that do not exist yet. Losing the draft
exemption for touching code outside `docs/` belongs to a PR that
declares the draft spec, not to an unrelated PR pulled in by ownership.

## Context

Measured 2026-12-08 at `48c262d` (`origin/develop`). Trigger: PR #427,
an undeclared PR touching code owned by `SP-UNIVERSAL-CI-ENTRY`
(`status: draft`), whose open slice 2 (`docs/tech_debt.md` row 41)
names `tests/unit/test_merge_race.py` in AC2; that file does not exist
yet, so the merge gate refused PR #427.

| # | Fact (at `48c262d`) | Where |
|---|---|---|
| F1 | When `spec_id is None`, `coverage_rows_at_head` resolves every governed spec owning a changed path at base and calls `coverage_at_head(repo_root, spec_id=owner, base_ref=ref, changed_files=changed_files)` without distinguishing ownership resolution from a declared spec | `src/repoach/review/spec_grading.py:270-328` (`:322-327`) |
| F2 | `draft_scope` withholds the draft exemption whenever the diff touches any path outside `docs/` other than the spec file itself (`{head_status} spec PR touches code outside docs (...): its acceptance selectors must be present`) | `src/repoach/review/spec_gate.py:801-855` (`:837-843`) |
| F3 | `coverage_of_selectors` sets `allow_planned = draft is not None and draft.allows_planned`; once F2 adds a refusal, `allow_planned` becomes `False` and an absent-file selector such as `SP-UNIVERSAL-CI-ENTRY` AC2 (`tests/unit/test_merge_race.py`) becomes `missing` instead of `planned`, refusing the merge | `src/repoach/review/spec_gate.py:726-774` (`:754-764`); `docs/specs/2026-10-18_SP-UNIVERSAL-CI-ENTRY_review-anywhere-and-the-merge-race.md:152` |
| F4 | Out of 295 governed specs, 71 are `draft` or `proposed` with non-empty `owns.code`; 33 of those 71 have at least one AC selector not present at head (32 naming an absent test file, `SP-UNIVERSAL-CI-ENTRY` among them) | `docs/specs/*.md`, measured at `48c262d` |
| F5 | `SPEC_COVERAGE_RULE_VERSION = 2`; `refresh_stale_coverage` recomputes any stored batch whose `rule_version < SPEC_COVERAGE_RULE_VERSION`, so bumping `2 -> 3` re-grades stored ownership rows at head | `src/repoach/review/spec_gate.py:63`; `src/repoach/review/spec_grading.py:383-450` (`:422`) |
| F6 | `ReviewTeamOrchestrator._draft_scope` is the only caller of `draft_scope_at_head` outside `spec_gate.py`; it accepts a non-optional `spec_id: str` (declared spec), so defaulting `declared: bool = True` keeps it coherent | `src/repoach/review/orchestrator.py:1495-1501` |

## Goals

- G1: For an undeclared PR resolved by ownership (`declared=False`),
  `draft_scope` does not withhold the draft exemption for touching code
  outside `docs/`: selectors of a `draft`/`proposed` spec whose test
  file does not exist at head are graded as `planned` (reported,
  non-blocking).
- G2: Every other coverage and draft refusal stays unchanged:
  - a selector whose test file exists at head while the named test is
    absent or trivial stays `missing` and refuses the merge;
  - a spec whose base status is past draft (`approved`, `delivered`,
    `reviewed`, etc.) still withholds the exemption;
  - a diff touching an `owns.code` path under `docs/` still withholds
    the exemption;
  - an unreadable base ref still refuses (fail closed);
  - a declared PR (`declared=True`, default) keeps the current
    "touches code outside `docs`" refusal;
  - a non-pre-implementation (`approved`) spec never has `planned`
    selectors.
- G3: `SPEC_COVERAGE_RULE_VERSION` moves from `2` to `3`, so
  `refresh_stale_coverage` re-grades stored `rule_version == 2` rows at
  head.
- G4: `SP-APPROVED-SPEC-WITHOUT-PLAN-GRADES-ITS-ACS` G7 is amended
  (0.7) to restrict the "touches code outside `docs`" refusal to
  declared PRs, and `docs/merge_gate.md` records the rule in one line.

## Non-Goals

- NG1: Building slice 2 of `SP-UNIVERSAL-CI-ENTRY` or adding its open
  test file (already tracked in `docs/tech_debt.md` row 41).
- NG2: Relaxing the draft exemption on declared PRs (`declared=True`)
  or permitting `planned` selectors on `approved` specs.
- NG3: Changing the zero-selector contract outcome
  (`SP-APPROVED-SPEC-WITHOUT-PLAN-GRADES-ITS-ACS` G3).
- NG4: Adding columns, tables, or enum values to `pr_spec_coverage` or
  bumping `LEDGER_FORMAT`.

## Assumptions

- A1: `coverage_rows_at_head` is the single entry point that splits
  declared grading (`spec_id is not None`) from ownership grading
  (`spec_id is None`).
- A2: `refresh_stale_coverage` re-runs `coverage_rows_at_head` with
  `spec_id=None` for batches whose resolution is `ownership` or
  `ownership-unresolved`, so bumping `SPEC_COVERAGE_RULE_VERSION`
  recomputes those batches with `declared=False`.

## Interface

`src/repoach/review/spec_gate.py`:

- `SPEC_COVERAGE_RULE_VERSION = 3`
- `draft_scope(*, head_status: str, base_status: str | None, owns_code: tuple[str, ...], changed_files: list[str], spec_path: str | None, declared: bool = True) -> DraftScope | None`
- `draft_scope_at_head(repo_root: Path, spec_id: str, *, base_ref: str | None, changed_files: list[str], declared: bool = True) -> tuple[DraftScope | None, str]`
- `coverage_at_head(repo_root: Path, *, spec_id: str, base_ref: str | None, changed_files: list[str], fetch_base: Callable[[str], None] | None = None, declared: bool = True) -> tuple[SpecCoverage, ContractResolution]`
- `_grade(repo_root: Path, *, spec_id: str, base_ref: str | None, changed_files: list[str], resolution: ContractResolution, declared: bool = True) -> SpecCoverage`

`src/repoach/review/spec_grading.py`:

- `coverage_rows_at_head` calls `coverage_at_head(..., declared=False)`
  for each owner resolved by `ownership_at_base`, and keeps
  `declared=True` (default) when `spec_id is not None`.

Inputs:
- `declared`: `bool` (keyword-only, default `True`) — `True` when the
  PR explicitly declared the spec, `False` when resolved by ownership.

Outputs:
- `DraftScope | None`: unchanged type; when `declared=False`, the
  `outside_docs` refusal is omitted while every other refusal rule
  remains active.

Errors:
- Unchanged; unreadable base refs still fail closed.

## Behavior

### Nominal

An undeclared PR touches `src/repoach/ci_entry/...` owned by a `draft`
spec whose AC lists present tests and an absent-file selector for an
open slice. `coverage_rows_at_head` resolves the spec by ownership and
calls `coverage_at_head(..., declared=False)`. `draft_scope` skips only
the "touches code outside `docs`" refusal, so `allows_planned` stays
`True`. Present tests count toward `n_present`, absent-file selectors
are recorded in `planned` (non-blocking), `missing` is empty, and
`covered` is `True`.

### Edge cases

- Undeclared PR on a `draft` spec where a selector's test file EXISTS
  at head but the named test function is missing (or trivial) ->
  `missing` (not `planned`), `covered=False`, merge refused.
- Undeclared PR on a spec that is `approved` at base and `draft` at
  head -> `draft_scope` refuses on base status, `allows_planned=False`,
  merge refused.
- Undeclared PR on a `draft` spec touching an owned path under `docs/`
  -> `draft_scope` refuses on `owned_in_docs`, `allows_planned=False`,
  merge refused.
- Declared PR (`Spec: <ID>` or branch match) on a `draft` spec touching
  code outside `docs/` -> `declared=True`, `draft_scope` refuses on
  `outside_docs`, `allows_planned=False`, merge refused.
- Undeclared PR on an `approved` spec -> `draft_scope` returns `None`,
  absent-file selectors are `missing`, merge refused.
- Stored `rule_version == 2` ownership batch at head ->
  `refresh_stale_coverage` recomputes it under rule `3` with
  `declared=False`.

### Failure scenarios

- Base ref unreadable during ownership resolution -> fails closed with
  `OWNERSHIP_UNRESOLVED` (`ownership_unavailable_reason`), unchanged.
- Base ref unreadable inside `draft_scope_at_head(..., declared=False)`
  -> appends the unreadable-base refusal, `allows_planned=False`,
  unchanged.

## Architecture Impact

- Adds dependency: SP-OWNERSHIP-DRAFT-IS-PLANNED -> SP-PLAN-SELECTOR-AUDIT-WIRE (adds `declared: bool = True` to `draft_scope`, `draft_scope_at_head`, `coverage_at_head`, `_grade` and bumps `SPEC_COVERAGE_RULE_VERSION` to `3` in `src/repoach/review/spec_gate.py`).
- Adds dependency: SP-OWNERSHIP-DRAFT-IS-PLANNED -> SP-APPROVED-SPEC-WITHOUT-PLAN-GRADES-ITS-ACS (passes `declared=False` on the ownership branch of `coverage_rows_at_head` in `src/repoach/review/spec_grading.py` and amends G7 in version 0.7).
- New / changed coupling, cycles, or shared state: none; no new imports, tables, columns, or enum values.

## Diagram

```mermaid
flowchart TD
    A["coverage_rows_at_head"] --> B{"spec declared?"}
    B -->|yes| C["coverage_at_head (declared=True)"]
    B -->|no, ownership| D["coverage_at_head (declared=False)"]
    C --> E["draft_scope: refuse code outside docs"]
    D --> F["draft_scope: skip outside-docs refusal"]
    F --> G["absent file -> planned; missing test in existing file -> missing"]
```

## Acceptance Criteria

- [ ] AC1 (G1, G3): an undeclared PR touching code owned by a `draft`
  spec whose AC names an absent test file and a present test merges
  with the absent file recorded in `planned` (and a stale
  `rule_version=2` ownership batch recomputes to rule `3` and merges) —
  `pytest -q tests/unit/test_spec_resolved_by_ownership.py::test_undeclared_pr_on_draft_spec_plans_absent_file_selectors`.
- [ ] AC2 (G2): an undeclared PR touching code owned by a `draft` spec
  whose selector file exists at head without the named test is still
  refused with that selector in `missing` —
  `pytest -q tests/unit/test_spec_resolved_by_ownership.py::test_undeclared_pr_on_draft_spec_still_refuses_missing_test_in_existing_file`.
- [ ] AC3 (G2): a declared PR on a `draft` spec touching code outside
  `docs/` still loses the draft exemption and refuses the merge —
  `pytest -q tests/unit/test_spec_resolved_by_ownership.py::test_declared_pr_on_draft_spec_touching_code_still_refuses`.
- [ ] AC4 (G1, G2): `draft_scope(..., declared=False)` skips only the
  "touches code outside `docs`" refusal while keeping base-approved,
  owned-in-docs, unreadable-base, and non-draft (`approved`) behavior
  unchanged —
  `pytest -q tests/unit/test_spec_gate_draft.py::test_draft_scope_undeclared_skips_only_the_code_outside_docs_refusal`.
- [ ] AC5 (G3): stale-row recomputation tests stay green with
  `SPEC_COVERAGE_RULE_VERSION == 3` —
  `pytest -q tests/unit/test_spec_gate_plan_absent.py::test_stored_plan_absent_row_is_regraded_by_the_new_rule`
  and `pytest -q tests/unit/test_replay_recomputes_spec_coverage.py`.

## Open Questions

(none — decision taken by the orchestrator on 2026-12-08)
