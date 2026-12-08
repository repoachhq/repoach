---
id: SP-REVIEW-ROUND-BUDGET
title: A pull request gets a bounded number of fix rounds, counted from the ledger, and the review escalates when they run out
version: 0.3
status: approved
author: agent
created: 2026-12-08
updated: 2026-12-08

owns:
  code: [src/repoach/review/round_budget.py]
  resources: []

depends_on: [SP-FINDINGS-INIT-RACE, SP-UNIVERSAL-PROJECT-CONFIG, SP-UNIVERSAL-FORGE, SP-GENERATED-FILES-ARE-VERIFIED-NOT-READ]
provides_to: []

constraints:
  default_max_rounds: 4
  max_rounds_ceiling: 100
  archive_heads_max: 101
---

# A pull request gets a bounded number of fix rounds

## Intent

A review bot can raise a new minor finding on every push, so a pull
request can loop through review and fix rounds without end (seven rounds
on #385, twelve on the umbrella's reference merge request). Issue #398
asks for a per-project, forge-neutral round budget. This spec is its
first slice: count the fix rounds of a pull request from the ledger,
read `[review].max_rounds` (default 4), and when the budget is spent with
blocking findings left, stop the Coder from pushing and escalate once,
by name, through the review's existing dossier path.

## Decomposition of issue #398 (umbrella section)

Each slice is its own spec, pull request and merge; each is safe alone
(a later slice only widens what an earlier one stops).

| Slice | Spec | Delivers | Depends on |
|---|---|---|---|
| S1 | SP-REVIEW-ROUND-BUDGET (this spec) | the round definition and count from `pr_review_runs`; `[review].max_rounds` (default 4, int ≥ 1); the Coder refuses to push once the budget is spent; one `round_budget_exhausted` dossier through the review's routine seam; the budget line in the review JSON, stderr and archive comment | — |
| S2 | SP-REVIEW-ROUND-BUDGET-ANALYSIS | the systemic-analysis dossier (rounds history, findings per round grouped by claim type and file, diff growth per round, per-role findings and refutation rates) handed to a judge whose role and tier are `[review]` settings, never a hard-coded model; its root-cause action is recorded in the ledger | S1 |
| S3 | SP-REVIEW-ROUND-BUDGET-EXTENSION | `[review].extra_rounds_after_analysis` (default 4): once S2 recorded a root-cause action, the budget becomes `max_rounds + extra_rounds_after_analysis`; spent again, the loop stops and requires a human (no second extension) | S1, S2 |
| S4 | SP-REVIEW-SAME-FAMILY-STOP | a thread family (a finding's claim type and file, or `finding_key` once SP-REVIEW-SETTLED-STAYS-SETTLED lands) raised in N consecutive rounds (`[review].same_family_rounds`, default 3) stops the loop at once, whatever the budget | S1 (its round definition) |

S4 does not need S2 or S3 and may land before them. The cut follows the
code: S1 touches only counting, configuration and the stop (no model
call); S2 is the only slice that calls a model; S3 is a pure change of
the threshold S1 computes; S4 needs a family key that does not exist at
`48c262d` (`grep -rn "def finding_key" src/` → nothing).

## Context

Measured on `develop` `48c262d`.

| # | Fact | Where |
|---|---|---|
| F1 | Every completed `review pr` run at a pinned head stores one `pr_review_runs` row (`pr_number`, `head_sha`, `completed_at`, `final_verdict`); an errored run stores none; a forced re-review at the same head stores another row at that head | `src/repoach/review/findings.py:306-316`, `:564-583`; `src/repoach/review/orchestrator.py:1206-1209` |
| F2 | The production review path always pins the head (`run_review` resolves it and passes `head_sha=sha`). **0.3 correction:** `config_root=checkout` is `Path.cwd()`, and in CI the review job runs from the pull request's head checkout (`cd pr_head`), as does the re-review of `auto_fix`: the checkout is the PR's, not a trusted one | `orchestrator.py:3406`, `:3424` (at `2eb496a`); `.github/workflows/auto-review.yml:627-634` |
| F9 (0.3) | Every `auto-review.yml` job writes its ledger under `${{ runner.temp }}` and the ledger artifact lives one workflow run; no job restores an earlier run's ledger (SP-CI-LEDGER-PERSISTS is not implemented). A CI review therefore starts from an empty `pr_review_runs` | `.github/workflows/auto-review.yml:615`, `:667-673`, `:855-860`, `:1240`, `:1315` |
| F10 (0.3) | The bot's sticky archive comment (`ARCHIVE_MARKER`) survives every run on both forges; `find_marked_comment` returns the oldest one whose author the forge trusts for that marker (the bot only: `MARKER_TRUST_ROLES` admits the merge identity for `MERGE_ATTEMPTS_MARKER` alone); its JSON fence carries the `round_budget` object, `reviewed_heads` included, and `archive_json` escapes every backtick so no text closes the fence | `src/repoach/forge/protocol.py:47`, `:61-63`, `:885`; `src/repoach/forge/github.py:1680`; `src/repoach/forge/gitlab.py:963`; `src/repoach/review/report.py:223-244` |
| F11 (0.3) | The Coder resolves the PR's base and discards it (`require_forge_pr_base(repo, base, "HEAD", forge=forge)`); the review resolves `base_tip`; `generated_git.blob_at(root, ref, path)` reads a file at a revision, `parse_project_config(text, path)` validates it | `src/repoach/review/coder_findings.py:525`; `orchestrator.py:857-860`; `src/repoach/review/generated_git.py:22-36`; `src/repoach/project/config.py:1031` |
| F12 (0.3) | `publish` is false whenever a role errored, so an errored run never fired; but the dossier fired before `_store_completed_run`, which is skipped when the ledger write returned nothing and swallows its own failure: a run whose row was not stored fired, and the next run at the same head fired again | `orchestrator.py:1008`, `:1217-1228`, `:1295-1333` (at `2eb496a`) |
| F3 | A run at a head that already has a completed run replays it and returns before any reviewer, refuter or escalation runs | `orchestrator.py:757-759`, `:1316` |
| F4 | The review's escalation seam: `_fire_proposed_escalation_dossier` fires a dossier through `fire_review_routine`, guarded by the routine settings (absent → no-op) and the forge barrier; called only when `publish` is true | `orchestrator.py:1135-1146`, `:2566-2626` |
| F5 | The Coder already has a cap, narrower than a round budget: `MAX_CODER_ROUNDS = 3` counts only the Coder's own pushes (`pr_coder_rounds`), never a push by a person or another agent; at the cap it drives open blocking findings to `stuck` and fires its own dossier; `review fix` exits 3 | `src/repoach/review/stuck.py:48-51`, `:183-218`; `src/repoach/review/coder_findings.py:542-568`, `:739-744`; `src/repoach/cli/review_cmds.py:787-791`, `:838-839` |
| F6 | `[review]` holds `bot_username`, `spec_sources`, `generated`; no round setting. Every key needs a template line (the template test round-trips every default) | `src/repoach/project/config.py:665-672`; `src/repoach/project/repoach.toml.template:93-106`; `tests/unit/test_project_config.py:298-312` |
| F7 | The umbrella SP-REVIEW-CONVERGES 0.9 lists "NG3: no round cap" and F6 "There is no round cap"; its "Easy solution rejected" rejects a cap as the convergence mechanism | `docs/specs/2026-11-15_SP-REVIEW-CONVERGES_umbrella-a-review-converges-in-few-rounds-on-a-budget.md:87`, `:116-122`, `:198` |
| F8 | The archive comment is rendered by `render_ledger_report`, whose optional sections take line lists | `src/repoach/review/report.py:141-215`; `orchestrator.py:2825-2836` |

## Decisions

- D1 (what a round is): a **fix round** is a push that a review then
  reviewed. The count is read from the ledger, never from memory:
  `rounds_used = max(0, distinct reviewed heads − 1)`, where the
  distinct reviewed heads are the `head_sha` values of the pull
  request's `pr_review_runs` rows (F1), plus the head under review when
  the run is fresh. The first reviewed head is the opening review, not a
  fix round. Rationale: the rows survive restarts, hold no forge
  vocabulary (GitHub and GitLab write the same row), and count every push
  whoever wrote it, so the budget spans every thread family and every
  author. A forced re-review or a replay at the same head adds no round;
  a run whose row is not stored (an errored run, a failed ledger write)
  adds none and does not count its head.
- D1b (0.3, the durable source): the ledger alone is not durable in CI
  (F9). The distinct reviewed heads are the **union** of the ledger's
  heads and the `round_budget.reviewed_heads` of the bot's archive
  comment (F10), read through `find_marked_comment` and kept only when
  `forge.is_trusted_author(comment)` holds (the configured bot identity;
  any other author is ignored: forgery guard). Every ```` ```json ````
  fence of that comment is read and their heads united, and a value that
  is not a hexadecimal SHA (7 to 64 characters) is dropped: text quoted
  into the comment can only add heads, which spends the budget sooner,
  never refunds it. Every run, fresh or replayed, writes the union back
  through the archive JSON, so the count survives across CI runs on both
  forges with no new store. The list is bounded: the most recent
  `ARCHIVE_HEADS_MAX = 101` heads are kept (D2 caps `max_rounds` at 100,
  so a truncated list still counts at least `max_rounds`: once spent,
  always spent). A forge failure reading the archive makes the count
  unknown (D7), and that run does not rewrite the archive, so a read
  failure never erases the history.
- D2 (`[review].max_rounds`): an integer from 1 to 100
  (`MAX_ROUNDS_CEILING`, 0.3), default 4; a boolean, 0, a negative
  number, a number above 100 or a non-integer is refused when
  `repoach.toml` is parsed, naming the key (`ConfigError`). With 4, a
  pull request gets its opening review plus four fix rounds; the fifth
  reviewed head is the last.
- D2b (0.3, where the value is read): `max_rounds` is read from
  `repoach.toml` at the pull request's **base** (the resolved base tip:
  `blob_at(root, base_tip, "repoach.toml")` then `parse_project_config`),
  for the review and the Coder alike, never from the PR's checkout (F2):
  a pull request cannot raise its own budget. No base known, no file at
  the base, or a file that does not parse → `DEFAULT_MAX_ROUNDS` (4),
  logged with the reason; never the PR's value.
- D3 (exhausted): the budget is exhausted when `rounds_used ≥
  max_rounds` **and** the review at the head leaves open blocking
  findings (`ledger_facts.open_blocking_ids` non-empty). A head that the
  review approves is never "exhausted", whatever the count.
- D4 (the stop): `review fix` reads the same count before it plans a
  fix; when the budget is `spent` it plans nothing, pushes nothing,
  drives no finding to `stuck` (S1 leaves the ledger states alone), sets
  `round_budget_exhausted` in its JSON and exits 3, the code that
  already means "the push/CI loop stops here for human intervention".
  `MAX_CODER_ROUNDS` stays (F5): the two caps coexist, the first to fire
  stops the Coder.
- D5 (the escalation): the review run that first finds the budget
  exhausted at a fresh head fires one dossier of kind
  `round_budget_exhausted` (`pr_number`, `head_sha`, `max_rounds`,
  `rounds_used`, `reviewed_heads`, `open_blocking_ids`) through the same
  routine seam as `_fire_proposed_escalation_dossier` (F4), factored into
  one helper both use; only when `publish` is true. A replay (F3) never
  fires; each later fresh head that is still blocking fires again, since
  it is a push made after the budget ran out. The Coder fires nothing
  for the budget: the review that preceded it already did.
  0.3 (once per head, F12): the dossier fires only **after** the run's
  row was stored and the archive was published, so the two durable keys
  of "this head was reviewed" (the ledger row, the archive's
  `reviewed_heads`) exist before the fire; a run whose row was not stored
  fires nothing and does not count its head, so its retry is the one
  that fires. Residual: a crash between the store and the fire loses that
  dossier (at most once, never twice).
- D6 (operator-visible): every review run, fresh or replayed, computes
  the budget and carries it in `TeamOutcome.round_budget`: the
  `round_budget` object in the `review pr` JSON and in the archive JSON,
  one stderr line `round budget: <used> of <max> fix rounds used
  ([review].max_rounds)`, and, when exhausted, the line `round budget
  exhausted: <used> of <max> fix rounds used ([review].max_rounds =
  <max>); the Coder will not push again; a human decides the next step`
  on stderr and in a `## Round budget` section of the archive comment.
  The wording names the setting and no workflow, agent, channel or model.
- D7 (failure): a ledger or archive read failure while counting is
  logged with the exception and the run reports `round budget: unknown
  (<reason>)`; the Coder then refuses to push (an unknown count is not a
  free round, no silent fallback) and the review fires no dossier. 0.3:
  the configuration is no longer a failure source (D2b: the base's value
  or the default), so `max_rounds` is always known.
- D8 (0.3, interplay with `MAX_CODER_ROUNDS`): with the defaults the
  Coder's own cap (3 of its own pushes, F5) fires before a budget of 4 on
  a pull request only the Coder pushes to; the budget is what stops a
  pull request where people or other agents push too, and a project that
  sets `max_rounds` below 3 makes it fire first. Folding the two is a
  follow-up (below), not this slice.

## Goals

- G1: the round count of D1 is a pure function over the ledger rows and
  the head, identical on GitHub and GitLab.
- G2: `[review].max_rounds` is validated as D2 and documented in the
  template and `docs/merge_gate.md`.
- G3: an exhausted budget stops the Coder (D4) and escalates once per
  fresh blocking head (D5), visibly (D6).

## Non-Goals

- NG1: no systemic-analysis dossier and no judge (S2).
- NG2: no extra rounds after analysis (S3).
- NG3: no same-family stop (S4).
- NG4: the review itself keeps running on every push; S1 stops only the
  Coder's pushes. No change to `MAX_CODER_ROUNDS`, `stuck` or the merge
  gate.
- NG5: no new table, column or enum value of a gate table; no
  `LEDGER_FORMAT` bump.

## Assumptions

- A1 (0.2, **retracted in 0.3**): "the ledger a run reads is the one
  earlier runs of the same pull request wrote (the cached ledger in CI,
  SP-CI-LEDGER-PERSISTS)". False: that spec is not implemented and every
  CI job starts from an empty ledger (F9), so the budget never passed 1
  in CI. Replaced by D1b: the archive comment is the durable source, the
  ledger adds what it holds.
- A2 (0.3): the archive comment is written by the bot identity the forge
  is configured with; a project whose `bot_username` is empty trusts no
  archive (fail-closed, F10) and counts from the ledger alone.

## Interface

`src/repoach/review/round_budget.py`:

- `DEFAULT_MAX_ROUNDS: int = 4` (defined beside `ReviewSection` in
  `project/config.py`, re-exported; `round_budget.py` imports the config,
  never the reverse)
- `fetch_reviewed_heads(db_path: Path, pr_number: int) -> list[str]` —
  distinct heads of the pull request's completed runs, oldest first.
- `RoundBudget` (Pydantic, frozen): `max_rounds: int | None` (None when
  `repoach.toml` could not be read), `rounds_used: int | None`,
  `reviewed_heads: list[str]`, `head_is_new: bool` (no completed run was
  stored at the head before: the D5 fire condition), `blocking: bool`,
  `error: str`;
  properties `spent` (`rounds_used is None or rounds_used ≥ max_rounds`:
  what the Coder refuses on) and `exhausted` (`rounds_used` known, `≥
  max_rounds`, and `blocking`: what the review escalates on); methods
  `as_json()`, `lines()`, `exhausted_line()` (the sentence of D6, or the
  unknown one of D7).
- `assess_round_budget(reviewed_heads: list[str], *, head_sha: str,
  max_rounds: int, blocking: bool) -> RoundBudget` — pure.
- `read_round_budget(db_path, pr_number, *, head_sha, config_root,
  blocking) -> RoundBudget` — reads `[review].max_rounds` from
  `config_root` and the heads from the ledger; never raises (D7: a
  configuration or ledger failure is an unknown budget).
  **Superseded in 0.3** by the signature below.
- `round_budget_dossier(budget, *, pr_number, head_sha,
  open_blocking_ids) -> dict[str, object]`.

0.3 changes to `src/repoach/review/round_budget.py`:

- `RoundBudget.max_rounds: int` (always known, D2b);
  `RoundBudget.archive_read: bool` (False when the archive could not be
  read: the caller then does not rewrite it, D1b). `reviewed_heads` holds
  at most `ARCHIVE_HEADS_MAX` heads, the most recent; `rounds_used` is
  counted before the cut.
- `ARCHIVE_HEADS_MAX: int = 101`.
- `heads_in_archive(body: str) -> list[str]` — pure: the SHAs of every
  JSON fence's `round_budget.reviewed_heads`, in order, each once.
- `archive_heads(forge, pr_number) -> list[str]` — the heads of the
  archive comment when `forge.is_trusted_author` holds, `[]` when there
  is none or another author wrote it; raises `ForgeError` when the
  comment cannot be read.
- `read_max_rounds(root: Path, base: str | None) -> int` — D2b; never
  raises.
- `read_round_budget(db_path, pr_number, *, head_sha, forge, root, base,
  blocking) -> RoundBudget` — `max_rounds` from `read_max_rounds(root,
  base)`, heads from the archive ∪ the ledger; never raises.

`[review].max_rounds: int = 4` (1 to `MAX_ROUNDS_CEILING = 100`, 0.3) in
`ReviewSection`.
`CoderFindingsResult.round_budget_exhausted: bool`.
`TeamOutcome.round_budget: RoundBudget | None`.
`render_ledger_report(..., round_budget_lines: list[str] | None = None)`.

## Behavior

### Nominal
Review at a fresh head → `read_round_budget` with the ledger's heads,
this head, the configured budget and the run's blocking state → carried
in the outcome (D6) → when exhausted and publishing, one dossier (D5).
`review fix` → after it finds open blocking findings, before the stuck
check and any model call → `read_round_budget(..., blocking=True)` →
spent → JSON `round_budget_exhausted: true`, exit 3, no push.

### Edge cases
- the head under review already has a stored row (a forced re-review)
  → counted once.
- `max_rounds = 1` → the opening review plus one fix round.
- the PR approves at a head past the budget → not exhausted, no dossier.

- (0.3) a CI job with an empty ledger and an archive naming N heads →
  counts the N heads (plus the head under review).
- (0.3) an archive-marked comment authored by anyone but the bot →
  ignored.
- (0.3) the PR's checkout sets `max_rounds = 99`, the base sets 2 → 2.
- (0.3) a run whose row was not stored → no dossier, head not counted;
  the next run at that head fires once.
- (0.3) a dry run (no `publish`) → nothing fires.

### Failure scenarios
- ledger or archive unreadable → D7; an unread archive is not rewritten.
- base unresolvable, no `repoach.toml` at the base, or a base file that
  does not parse → `max_rounds` = 4, logged (D2b).
- routine settings absent → the dossier is a logged no-op, as F4.

## Architecture Impact
- Adds dependency: SP-REVIEW-ROUND-BUDGET -> SP-FINDINGS-INIT-RACE
  (`round_budget.py` reads `pr_review_runs` through `findings.py`).
- Adds dependency (0.2): SP-REVIEW-ROUND-BUDGET -> SP-UNIVERSAL-PROJECT-CONFIG
  (`round_budget.py` reads `[review].max_rounds` through `load_project_config`).
- 0.2: the test file `tests/unit/test_review_round_budget.py` is not owned:
  it drives the orchestrator and the Coder end to end, and owning it would
  declare every module it imports as an edge of this component.
- The orchestrator, the Coder, the report and the project config call
  `round_budget.py`; those files belong to older specs and gain one call
  site each. No table, no cycle.
- Adds dependency (0.3): SP-REVIEW-ROUND-BUDGET -> SP-UNIVERSAL-FORGE
  (`round_budget.py` reads the archive comment through the forge protocol
  and `ARCHIVE_MARKER`).
- Adds dependency (0.3): SP-REVIEW-ROUND-BUDGET ->
  SP-GENERATED-FILES-ARE-VERIFIED-NOT-READ (`round_budget.py` reads the
  base's `repoach.toml` through `generated_git.blob_at`).

## Acceptance Criteria

- [ ] AC1 (D1): `pytest -q tests/unit/test_review_round_budget.py -k "counts_distinct_heads or forced_rereview_adds_no_round or opening_review_is_not_a_round"` → green.
- [ ] AC2 (D2): `pytest -q tests/unit/test_review_round_budget.py -k "max_rounds_default or max_rounds_refuses"` → green; `0`, `-1`, `true` and `"4"` are refused naming `max_rounds`.
- [ ] AC3 (D3, D5, D6): `pytest -q tests/unit/test_review_round_budget.py -k "review_fires_once_when_exhausted or replay_never_fires or approved_head_is_not_exhausted or archive_names_the_budget"` → green, on the review orchestrator with a fake forge and a real SQLite ledger.
- [ ] AC4 (D4, D7): `pytest -q tests/unit/test_review_round_budget.py -k "coder_refuses_when_spent or coder_refuses_when_unknown or cli_exits_3_on_spent_budget"` → green; the fake Coder records no call.
- [ ] AC5: `pytest -q tests/unit/test_project_config.py -k TestTemplate` → green with the new key; `docs/merge_gate.md` has a `## A pull request has a round budget` section.
- [ ] AC6: `repoach arch check --base origin/develop` → `edge-honesty: ok`; SP-REVIEW-CONVERGES 0.10 replaces NG3 and amends F6.
- [ ] AC7 (0.3, D1b): `pytest -q tests/unit/test_review_round_budget.py -k "archive_heads_count_with_an_empty_ledger or archive_by_another_author_is_ignored or archive_heads_are_bounded or unread_archive_is_not_rewritten"` → green.
- [ ] AC8 (0.3, D2, D2b): `pytest -q tests/unit/test_review_round_budget.py -k "max_rounds_is_read_at_the_base or base_without_config_is_the_default or coder_reads_max_rounds_at_the_base or max_rounds_refuses"` → green; `101` is refused naming `max_rounds`.
- [ ] AC9 (0.3, D5): `pytest -q tests/unit/test_review_round_budget.py -k "unstored_run_fires_nothing or new_blocking_head_fires_again or dry_run_fires_nothing"` → green.

## Open Questions

- None blocking. Recorded for the owner: whether `MAX_CODER_ROUNDS`
  (F5) should later be folded into `[review].max_rounds` (recommendation:
  yes, in its own spec, since SP-CI-RED-IS-EVIDENCE AC11 and
  SP-THREAD-REPLY-AGENT pin it at 3 today).

## Follow-ups (0.3)

- FU1: `[review].spec_sources` and `[gates]` are read from the PR's
  checkout in CI too (F2), so a pull request can change how its own spec
  is resolved and which gates run on it. Same defect as D2b, out of this
  slice: an issue reads them at the base the same way.
- FU2: fold `MAX_CODER_ROUNDS` into `[review].max_rounds` (D8), its own
  spec.
- FU3: SP-CI-LEDGER-PERSISTS stays unimplemented; D1b no longer depends
  on it, but every other ledger-backed fact in CI still does.
