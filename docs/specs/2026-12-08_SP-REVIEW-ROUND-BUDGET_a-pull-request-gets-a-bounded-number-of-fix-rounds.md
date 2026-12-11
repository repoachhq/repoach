---
id: SP-REVIEW-ROUND-BUDGET
title: A pull request gets a bounded number of fix rounds, counted from the ledger and the bot's archive comment, and the review escalates when they run out
version: 0.7
status: approved
author: agent
created: 2026-12-08
updated: 2026-12-09

owns:
  code: [src/repoach/review/round_budget.py, src/repoach/review/base_config.py]
  resources: []

depends_on: [SP-FINDINGS-INIT-RACE, SP-UNIVERSAL-PROJECT-CONFIG, SP-UNIVERSAL-FORGE, SP-GENERATED-FILES-ARE-VERIFIED-NOT-READ, SP-DB-PATH-XDG]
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
first slice: count the fix rounds of a pull request from the union of the
`pr_review_runs` ledger and the bot's archive comment (D1b), read
`[review].max_rounds` (default 4), and when the budget is spent with
blocking findings left, stop the Coder from pushing and escalate once,
by name, through the review's existing dossier path.

## Decomposition of issue #398 (umbrella section)

Each slice is its own spec, pull request and merge; each is safe alone
(a later slice only widens what an earlier one stops).

| Slice | Spec | Delivers | Depends on |
|---|---|---|---|
| S1 | SP-REVIEW-ROUND-BUDGET (this spec) | the round definition and count from the union of the `pr_review_runs` ledger and the bot's archive comment (D1b); `[review].max_rounds` (default 4, int ≥ 1); the Coder refuses to push once the budget is spent; one `round_budget_exhausted` dossier through the review's routine seam; the budget line in the review JSON, stderr and archive comment | — |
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
| F13 (0.4) | The forge's bot identity comes from the PR's checkout in CI: the review and the Coder build their forge with `select_forge(cwd=<PR checkout>)`, which takes `[review].bot_username` from that checkout's `repoach.toml` (environment > file > forge default). `find_marked_comment` and `upsert_marked_comment` keep only the comments that identity wrote, so a PR setting `bot_username = "x"` hides the real archive from 0.3's trust check and the count falls back to the job's ledger (≤ 1 in CI) | `src/repoach/review/orchestrator.py:639`; `src/repoach/review/coder_findings.py:504`; `src/repoach/forge/select.py:138`; `src/repoach/project/resolve.py:209-211`; `src/repoach/forge/github.py:1232-1262`, `:1680-1689`; `src/repoach/forge/gitlab.py:948-966` |
| F14 (0.4) | The environment layer of `bot_username` (`REPOACH_REVIEW_BOT_LOGIN`, `REVIEW_BOT_LOGIN`) is not a PR vector: the project env file is refused when git tracks it and does not allow that key | `src/repoach/core/config.py:84-118`, `:120-185`, `:187-221`; `src/repoach/project/resolve.py:48` |
| F15 (0.4) | An archive write failure is logged and swallowed, yet the 0.3 dossier fires after `_publish_all` whatever the write did | `orchestrator.py:2932-2941`, `:1256-1271` (at `4af97d9`) |
| F16 (0.4) | On GitLab the default bot identity is empty (trust no marker), so with no `bot_username` configured no archive is ever trusted and the count is the job's ledger alone, with no line saying so | `src/repoach/project/resolve.py:186-195`; `src/repoach/forge/protocol.py:1052-1062` |
| F17 (0.5) | Measured at `4d3eca1`. The archive write edits, and deletes the extra copies of, the marked comments the *forge's* identity trusts, while the count read only those the base's identity trusts; and with no base (the forge's `pull_request` failed) the base configuration was the defaults, so the default identity could miss the real archive and the write replaced it with fewer heads | `src/repoach/forge/github.py:1692-1730`; `src/repoach/forge/gitlab.py:981-1004`; at `4d3eca1`: `src/repoach/review/round_budget.py:325`, `:431-445`, `src/repoach/review/base_config.py:76-90`, `src/repoach/review/orchestrator.py:799-842` |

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
  **Superseded in part by D1b (0.3):** the ledger is no longer the only
  source. The distinct reviewed heads are the union of the
  `pr_review_runs` ledger and the bot's archive comment (the ledger alone
  when no bot identity is known, D9).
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
  **0.5 (F17, never overwrite an archive the base does not trust):** the
  archive write (`upsert_marked_comment`) edits, and deletes the extra
  copies of, the marked comments the *forge's* identity trusts. When a
  marked comment that the base's identity does not trust is one the
  forge trusts, the write would replace a comment whose heads the count
  never read: `archive_heads` raises `ForeignArchiveError`, the count is
  unknown (D7) and the run does not rewrite the archive. A marked comment
  neither identity trusts (any third party on a public pull request) is
  still ignored and logged: the write never touches it, and blocking on
  it would let anyone freeze the review report.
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
  **0.4 (reformulated, F13):** 0.3 promised "a pull request cannot raise
  its own budget" but read only `max_rounds` at the base: the bot
  identity that decides which archive counts still came from the PR's
  checkout, so a PR could disarm the budget by renaming the bot. 0.4
  states the guarantee as follows. Every value the round budget depends
  on comes from **one trusted seam**, `trusted_base_config(root, base)`
  (`src/repoach/review/base_config.py`): the project configuration
  parsed from `repoach.toml` at the resolved base tip, or the built-in
  defaults when there is no base, no file there or no valid file (with
  the reason). Through it the review and the Coder read (a)
  `[review].max_rounds` and (b) the bot identity the archive trust check
  uses, `trusted_bot_username(base_config, forge_name, root)`: the
  environment layer (F14, operator-set, never the PR's tree) > the base
  file's `[review].bot_username` when set there > the forge default
  (`github-actions[bot]` on GitHub, empty on GitLab). The archive is then
  read from `forge.conversation_comments` and filtered by that identity
  in `round_budget.py`, never through `find_marked_comment`, whose filter
  is the PR-configured identity (F13); the heads of every comment the
  trusted identity wrote and the archive marker opens are united (a PR
  that renamed the bot makes the forge post extra archive copies, and
  the stale oldest one must not hide the newest heads).
  What this PR guarantees: nothing in the PR's own `repoach.toml` can
  raise the budget or stop the archive from being counted, for the review
  and the Coder alike. What it does not cover (FU1): every other consumer
  of `[review].bot_username` and of the PR checkout's configuration still
  reads the PR's file, including the forge's own marker trust for every
  other bot-signed comment and the archive write itself. Nor does it
  cover the code that runs: in repoach's own CI the `auto_fix` job checks
  out and installs the pull request's head
  (`.github/workflows/auto-review.yml:844-886`), so a pull request that
  edits `src/` can neutralise the Coder-side budget; that is outside D2b
  (which covers `repoach.toml`) and belongs to FU1/FU3 (a trusted tool
  install).
  **0.5 (F17, an unknown base is an unknown count):** a base that is
  unknown is no longer the defaults for the budget. When the base
  revision is None (the forge's `pull_request` failed, or a replay could
  not resolve it), does not resolve in the clone, or holds a
  `repoach.toml` that does not parse, neither `max_rounds` nor the
  trusted bot identity is known: `BaseConfig.known` is False, the count
  is unknown exactly like an unreadable archive (D7: `round budget:
  unknown (base: <reason>)` on stderr and in the JSON `error`, the Coder
  refuses to push, no dossier), the archive is not read, and the run
  does not rewrite it (`archive_read` False). Otherwise the forge's
  default identity would fail to recognise the real archive of a base
  that names its own bot, and the write would replace it with the
  ledger's heads: consumed rounds refunded. A base that resolves but has
  no `repoach.toml` stays the defaults (that is the base's own
  configuration).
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
  0.4 (F15): "the archive was published" is now observed, not assumed:
  `_upsert_archive_comment` returns whether the forge accepted the write
  (a refused or skipped write is logged with its error and returns
  False) and `_publish_all` returns that result; the dossier fires only
  when it is True. The once-per-head key is the archive itself when the
  bot identity is known: the dossier is due when the head is **absent
  from the trusted archive's heads** (`RoundBudget.head_archived` False),
  so a run whose archive write failed leaves the fire to the next run at
  that head (a CI retry, or a forced re-review on a persistent ledger),
  and a run after a published archive at that head never fires again.
  With no bot identity (D9) the archive is not read and the key stays the
  ledger's `head_is_new`. A replay still never fires.
- D9 (0.4, unknown bot identity, F16): when `trusted_bot_username`
  returns an empty identity, the budget does not read the archive and
  says so instead of counting the ledger in silence:
  `RoundBudget.bot_username` is empty, its JSON carries `bot_username`
  and `source` (`"archive+ledger"`, or `"ledger"` with no identity),
  `lines()` adds `round budget: counted from the ledger alone: no bot
  identity to trust the archive with (set [review].bot_username in
  repoach.toml on the base branch)`, printed on stderr, and the archive
  comment carries the `## Round budget` section whenever the source is
  `"ledger"`, exhausted or not. `docs/merge_gate.md` tells GitLab
  operators to set `bot_username` on the base branch.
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
  or the default), so `max_rounds` is always known. 0.5: an unknown base
  (D2b 0.5) is a failure source again: the count is unknown.
  0.6 (what the reason may say): the reason is published (review JSON,
  archive JSON, `## Round budget` section), so for a ledger or archive
  failure it carries the exception's type and a fixed sentence
  (`ledger: <Type>: the ledger could not be read`, `archive: <Type>: the
  archive comment could not be counted`), never the exception's message,
  which can hold a runner path or SQL; the full message goes to the log
  only.
- D8 (0.3, interplay with `MAX_CODER_ROUNDS`): with the defaults the
  Coder's own cap (3 of its own pushes, F5) fires before a budget of 4 on
  a pull request only the Coder pushes to; the budget is what stops a
  pull request where people or other agents push too, and a project that
  sets `max_rounds` below 3 makes it fire first. Folding the two is a
  follow-up (below), not this slice.

## Goals

- G1: the round count of D1 is a pure function over the reviewed heads
  (ledger ∪ archive comment, D1b) and the head, identical on GitHub and
  GitLab.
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
  0.4: the identity is the base's (D2b), and an empty one is reported
  (D9). The archive is still written by the identity the forge holds
  (the token's account); on a PR that renames the bot in its own file,
  the forge posts a new archive copy instead of editing the old one, and
  D2b unites every copy the trusted identity wrote.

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
  **Extended in 0.4** by the signature below.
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

0.4, new `src/repoach/review/base_config.py` (the one trusted seam, D2b):

- `BaseConfig` (Pydantic, frozen): `config: ProjectConfig` (the base's,
  or the defaults), `base: str | None`, `from_base: bool` (True when the
  file at the base was parsed), `reason: str` (why the defaults apply;
  empty otherwise).
- `trusted_base_config(root: Path, base: str | None) -> BaseConfig` —
  `blob_at(root, base, "repoach.toml")` then `parse_project_config`;
  never raises, logs the reason the defaults apply.
- `trusted_bot_username(base_config: BaseConfig, *, forge_name: str,
  root: Path) -> str` — environment > base file (when set there) > forge
  default; empty when none names one on GitLab.

0.4 changes to `src/repoach/review/round_budget.py`:

- `read_max_rounds(root, base)` returns
  `trusted_base_config(root, base).config.review.max_rounds`.
- `archive_heads(forge, pr_number, *, bot_username: str) -> list[str]` —
  the heads of every conversation comment `ARCHIVE_MARKER` opens whose
  author is `bot_username` (`forge.protocol.trusted`), oldest first;
  `[]` when `bot_username` is empty; raises `ForgeError` when the
  comments cannot be listed. Replaces the 0.3 `forge.is_trusted_author`
  check.
- `RoundBudget.bot_username: str` (the identity the archive was trusted
  with; empty = not read, D9), `RoundBudget.head_archived: bool` (the
  head was already in the trusted archive), properties `source`
  (`"archive+ledger"` / `"ledger"`) and `escalation_due` (`not
  head_archived` when `bot_username` is set, else `head_is_new`), method
  `section_lines()` (the `## Round budget` lines: `lines()` when
  exhausted or when the source is `"ledger"`, else none). `as_json()`
  adds `bot_username` and `source`.
- `read_round_budget(...)` keeps its 0.3 signature; it reads the base
  once through `trusted_base_config` for both values.
- `assess_round_budget(reviewed_heads: list[str], *, head_sha: str,
  max_rounds: int, blocking: bool, bot_username: str = "",
  archived_heads: list[str] | None = None) -> RoundBudget` — still pure.
  `bot_username` is carried into the budget; `archived_heads` (the heads
  the trusted archive listed) sets `head_archived`, true when `head_sha`
  is one of them, and so decides `escalation_due` when `bot_username` is
  set.

0.5 changes:

- `BaseConfig.known: bool` — False when the base is None, does not
  resolve, or its `repoach.toml` does not parse (D2b 0.5); True when the
  file was parsed or the resolved base has none.
- `round_budget.ForeignArchiveError(Exception)` — raised by
  `archive_heads(forge, pr_number, *, bot_username)` when a marked
  comment the base's identity does not trust is one
  `forge.is_trusted_author` trusts (D1b 0.5).
- `read_round_budget(...)`: an unknown base makes the count unknown
  (`error` starts with `base: `), `archive_read` False, archive not read.

0.7 changes:

- The Interface records the two `assess_round_budget` parameters the code
  has taken since 0.4, `bot_username` and `archived_heads` (listed under
  the 0.4 changes above). No behaviour change.
- `project/resolve.py` states the identity's precedence once:
  `bot_username_precedence(config: ProjectConfig, forge: str, *,
  config_names_it: bool, env_value: str | None = None) -> str`.
  `effective_bot_username` and `trusted_bot_username` both call it, the
  latter with the base's configuration. No behaviour change.

`ReviewTeamOrchestrator._upsert_archive_comment(team) -> bool` and
`_publish_all(...) -> bool`: whether the archive write was accepted
(D5 0.4).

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
- (0.4) the PR's checkout sets `bot_username = "x"` and `max_rounds =
  99`, the base sets the real bot and 2 → the real bot's archive counts,
  the budget is 2, exhausted when the count reaches 2 (review and Coder).
- (0.4) the archive write fails → no dossier; the next run at that head
  whose archive write succeeds fires once; a later run at that head after
  a published archive fires nothing.
- (0.4) no bot identity (GitLab, nothing configured) → the ledger alone,
  reported on stderr, in the JSON (`source: "ledger"`) and in the archive.
- (0.5) the base names its own bot (`bot_username` ≠ the forge default)
  and that bot's archive lists N heads → the N heads count, on GitHub
  and on GitLab.
- (0.5) a marked comment the forge's identity trusts but the base's does
  not → count unknown, the archive is not rewritten (D1b 0.5); a marked
  comment neither trusts → ignored (0.3 line above).

### Failure scenarios
- ledger or archive unreadable → D7; an unread archive is not rewritten.
- no `repoach.toml` at a resolved base → `max_rounds` = 4, logged (D2b).
- (0.5) base unknown (forge `pull_request` failed), unresolvable, or a
  base file that does not parse → count unknown, archive neither read
  nor rewritten, the Coder refuses (D2b 0.5).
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
- 0.4: `base_config.py` is owned by this spec and depends on what
  `round_budget.py` already depends on (SP-UNIVERSAL-PROJECT-CONFIG for
  `parse_project_config`, `ENV_NAMES`, `bot_username_precedence`;
  SP-GENERATED-FILES-ARE-VERIFIED-NOT-READ for `blob_at`), plus
  SP-DB-PATH-XDG for `core.config.configured_env_value` (the environment
  layer of the bot identity).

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
- [ ] AC10 (0.4, D2b): `pytest -q tests/unit/test_review_round_budget.py -k "pr_config_cannot_disarm_the_review_budget or pr_config_cannot_disarm_the_coder_budget or bot_identity_is_read_at_the_base"` → green; the PR's `bot_username = "x"` and `max_rounds = 99` change nothing.
- [ ] AC11 (0.4, D5): `pytest -q tests/unit/test_review_round_budget.py -k "failed_archive_publish_defers_the_dossier"` → green: no dossier on the failed write, one on the retry at the same head, none after.
- [ ] AC12 (0.4, D9): `pytest -q tests/unit/test_review_round_budget.py -k "unknown_bot_identity_is_reported"` → green; `docs/merge_gate.md` tells GitLab operators to set `bot_username` on the base branch.
- [ ] AC13 (0.5, D1b, D2b): `pytest -q tests/unit/test_review_round_budget.py -k "unknown_base_is_an_unknown_count or foreign_archive_blocks_the_rewrite or base_bot_identity_counts_end_to_end"` → green: a review whose `pull_request` fails leaves the base's bot archive untouched and reports `round budget: unknown (base: ...)`; a marked comment only the forge trusts blocks the write; a base `bot_username` ≠ the forge default counts its archive on GitHub and GitLab. AC7's `archive_by_another_author_is_ignored` now covers the third-party case only.
- [ ] AC14 (0.6, D7): `pytest -q tests/unit/test_review_round_budget.py -k "publishes_the_type_never_the_message"` → green: an `OperationalError` naming a path and SQL reaches the log in full and the review JSON and archive comment by type only.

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
  0.4: FU1 also owes `[review].bot_username`. This PR reads it at the
  base for the round budget's archive check only; every other consumer
  still takes it from the PR's checkout through `select_forge` /
  `effective_bot_username`: the forge's marker trust
  (`find_marked_comment`, `upsert_marked_comment`, `is_trusted_author`,
  so every bot-signed comment: the archive write, the nit digest, the
  evidence and merge-attempt markers), `is_bot_login` in
  `thread_context.py`, `finding_post_threads.py` and
  `owner_commands.py`, `review_cmds.py`'s `bot_login`, and
  `ci_entry/cli.py`. FU1 must migrate every one of them, with
  `spec_sources` and `[gates]`, onto the same seam,
  `review/base_config.trusted_base_config` (and
  `trusted_bot_username`), never a second reader.
  0.5: FU1/FU3 also owe the installed code: `auto_fix` installs the pull
  request's head (`auto-review.yml:844-886`), so a pull request editing
  `src/` can neutralise the Coder-side budget until the tool is installed
  from a trusted revision.
- FU2: fold `MAX_CODER_ROUNDS` into `[review].max_rounds` (D8), its own
  spec.
- FU3: SP-CI-LEDGER-PERSISTS stays unimplemented; D1b no longer depends
  on it, but every other ledger-backed fact in CI still does.
