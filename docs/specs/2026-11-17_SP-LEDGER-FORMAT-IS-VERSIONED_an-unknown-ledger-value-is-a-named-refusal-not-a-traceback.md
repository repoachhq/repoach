---
id: SP-LEDGER-FORMAT-IS-VERSIONED
title: The findings ledger carries its format and writer version; a value, column or format the reader does not know is a named refusal on the pull request, never a traceback
version: 0.5
status: approved
author: agent
created: 2026-11-17
updated: 2026-11-17

owns:
  code: [src/repoach/review/ledger_format.py, tests/unit/test_ledger_format_skew.py, tests/fixtures/ledger_format/, tests/fixtures/ledger_skew/, scripts/skew_replay.sh]
  resources: [db:table:ledger_meta, format:ledger-format]

depends_on: [SP-FINDINGS-INIT-RACE, SP-MERGE-EXIT-CONTRACT, SP-REVIEW-PERSIST-RECORDED-AT, SP-AUTO-MERGE-WAITS-FOR-CHECKS-NOT-ITSELF, SP-ORCH-DOCSTRING, SP-DB-PATH-XDG, SP-GENERATED-FILES-ARE-VERIFIED-NOT-READ, SP-DEDUP-CLASSIFICATION-CONSTANTS, SP-FORK-FREEZE-GITHUB-DIR]
provides_to: []

constraints:
  ledger_format_at_introduction: 1
  skew_refusal_exit_code: 5
---

# An unknown ledger value is a named refusal, not a traceback

## Intent

The ledger a review run uploads is read by `main`'s merge gate. When
`develop` added the severity `note`, `main`'s reader crashed on the
first ledger carrying it (`ValueError: 'note' is not a valid Severity`,
exit 1), and the pull request was admin-merged. This spec gives the
ledger a format number and the writer's version, in a one-row table the
writer stamps and the reader checks before any row is materialised, and
makes every value the reader cannot place — a newer format, an enum
value outside its enum, a column it expects and does not find — one
refusal, `SKIP_LEDGER_SKEW`, exit 5, written in the pull request's merge
attempts comment with the writer version, the reader version and the
value. The format number is held honest by a committed snapshot: an enum
or column change without a bump is a red test. A script feeds a ledger
written by one ref to the reader of another, so the skew is measured
at release time, not discovered on a pull request.

## Context

Measured 2026-11-17 on `origin/develop` `5cea5a7`.

| # | Fact | Where |
|---|---|---|
| F1 | `_rows_to_findings` builds each `Finding` with `ClaimType(row["claim_type"])`, `Severity(row["severity"])`, `FindingStatus(row["status"])`; `StrEnum` raises `ValueError` on an unknown value; every reader goes through it (`fetch_findings`, `fetch_all_findings`, `fetch_findings_if_recorded`) | `src/repoach/review/findings.py:781-806,810-860` |
| F2 | The gate's first read is `gather_merge_facts` → `fetch_findings(db_path, pr_number)`; `review merge` catches `ForgeError` only, so the `ValueError` is a traceback and exit 1; `merge-on-ci.yml` turns exit 1 into a red run | `src/repoach/review/merge_gate.py:398-403`; `src/repoach/cli/review_cmds.py:834-838`; `.github/workflows/merge-on-ci.yml:214-240` |
| F3 | Run 43995248874 (2026-11-17 01:24Z, `main` at `74cf2be`): traceback at `findings.py:765` (that release's line), `ValueError: 'note' is not a valid Severity`, `Process completed with exit code 1`; the writer was PR #302's code (`3c0ba97`, merged 2026-11-16), the reader release 11's predecessor; release #304 (`b963130`) cleared it | `gh run view 43995248874 --log-failed` |
| F4 | The enums the ledger stores: `Severity` 3 values, `FindingStatus` 10 values, `ClaimType` 8 values; `pr_findings` has 20 columns (the id and 19 data columns; 0.2 said 19, measured 20 on `5cea5a7` in 0.3); four columns were added after creation by `ALTER TABLE` migrations named with their spec; `init_findings_schema` runs them on every open | `src/repoach/review/findings.py:51-61,90-102,143-153,269-291,450-493` |
| F5 | One table is already versioned: `pr_spec_coverage.rule_version` (`SPEC_COVERAGE_RULE_VERSION = 2`), a stale row is re-graded (`refresh_stale_coverage`) and a row that cannot be re-graded is `StaleCoverageRecomputeError`, caught by the gate | `src/repoach/review/spec_gate.py:63,92,103,263`; `src/repoach/review/auto_merge.py:118,860` |
| F6 | The gate reads, from the ledger, `pr_findings`, `pr_review_integrity`, `pr_spec_coverage`, `pr_merges` and `generated_checks` (0.3 said four tables: `reverify_older_findings` → `settlements_at_head` → `fetch_generated_checks` reads the fifth at every later head, and builds `GeneratedState(row.state)`, which raises on an unknown value; measured in 0.4); SQLAlchemy `select(table)` names the declared columns, so an extra column written by a newer writer is never read, and a declared column the file lacks is an `OperationalError` at query time | `src/repoach/review/merge_gate.py:33-34,402,469`; `src/repoach/review/findings.py:269-316`; `src/repoach/review/persistence.py:112`; `src/repoach/review/spec_gate.py:79`; `src/repoach/review/head_reverify.py:625`; `src/repoach/review/generated_store.py:152-196` |
| F7 | `repoach.__version__` is the installed metadata (`hatch-vcs`, `release-branch-semver`): `0.1.0` on the tag, `0.2.0.devN+g<sha>` after it | `src/repoach/__init__.py:6-8`; `pyproject.toml:3,78,85`; `docs/releasing.md` |
| F8 | The attempts comment records every outcome through `upsert_attempt`, inside a `try` that logs and never changes the outcome; `merge_exit_code` maps `SKIP_*` to 5 and anything unrecognised to 1 | `src/repoach/review/auto_merge.py:204-214,1155-1176`; `src/repoach/review/merge_wait.py:496-520` |

## Decisions (2026-11-17)

- D1. One integer, `LEDGER_FORMAT`, over every ledger table the gate
  reads (F6), starting at 1. Its definition is a committed snapshot,
  `tests/fixtures/ledger_format/<N>.json`: for each table its column
  names and types, for each enum column its values, and (0.5) for each
  JSON-encoded column its declared shape, derived from
  the live `Table` objects and enums by `ledger_format.snapshot()`.
  Snapshots are append-only (one file per format ever defined). A test
  derives the live snapshot and compares it to `<LEDGER_FORMAT>.json`:
  any enum value, column or table change without a bump and a new file
  is red. The umbrella's Q3 decides between one integer and one per
  table; this spec is written to one.
- D2. The stamp. A table `ledger_meta(key TEXT PRIMARY KEY, value TEXT)`
  created by `ledger_format.stamp(db_path)` with rows `format` (the
  integer), `written_by` (`repoach.__version__`), `written_at` (UTC
  ISO-8601). The writer stamps after its last write of a run: the
  review orchestrator, before the artifact upload. A ledger with no
  `ledger_meta` is format 0, "unstamped", and is read as today (the
  bootstrap, Hard part).
- D3. The check. `ledger_format.check(db_path, pr_number)` runs before
  any `fetch_*` in the gate and returns a `LedgerCheck` or raises
  `LedgerSkewError` naming, in this order, the first of:
  `format <n> is newer than this reader's <LEDGER_FORMAT>`;
  `pr_findings.<column> missing` for a declared column the file lacks;
  `pr_findings.<column>='<value>' is not a <Enum> this reader knows`
  for a distinct value of an enum column of this pull request's rows
  (`SELECT DISTINCT`, three columns, one query each), outside the
  reader's enum. Every message carries `written by repoach <v>; this
  gate is repoach <v>`. A newer format is refused even when every value
  is known: the writer declared a shape the reader has no snapshot for.
- D4. The outcome. `LedgerSkewError` is caught by `run_auto_merge` and
  `review gate` (the two gate entry points) and becomes
  `OUTCOME_SKIP_LEDGER_SKEW = "SKIP_LEDGER_SKEW"`, exit 5, reason
  `ledger skew: <message>; a release carrying format <n> is needed
  before this lane can judge this head`. It is recorded in `pr_merges`
  and in the attempts comment (F8) like every outcome. `review gate`
  prints the same line and exits 5. The `review merge` docstring's
  exit table gains the tag.
- D5. The replay. `scripts/skew_replay.sh <reader-ref> <writer-ref>
  [--keep]` makes two detached worktrees under `tmp/skew/`, writes a
  ledger with the **writer**'s code (`PYTHONPATH=<writer>/src python -m
  repoach.review.ledger_format demo --db <path>`: one finding per enum
  value of each enum, one coverage row, one integrity row, stamped),
  then checks it with the **reader**'s code (`PYTHONPATH=<reader>/src
  python -m repoach.review.ledger_format check --db <path> --pr 0`). It
  prints `ledger: ok (format <n>, writer <v>, reader <v>)` or `ledger:
  <the LedgerSkewError message>` and exits 0 or 5. The release
  procedure runs it with `origin/main origin/develop` before the release
  pull request (umbrella Q5); the exit code is the verdict.
- D6. `pr_spec_coverage.rule_version` keeps its own number and its own
  re-grading (F5): it versions a **rule**, re-computed at the head; the
  ledger format versions a **shape**, which cannot be re-computed by an
  older reader. The snapshot includes the column, not the rule.
- D7 (owner, 2026-11-17). O3: one `LEDGER_FORMAT` integer over every
  ledger table the gate reads, as D1 is written. O5:
  `scripts/skew_replay.sh` is a manual step of `docs/releasing.md`, as
  D5 is written, not a release-gate report line. Second of the four to
  be implemented (SP-GATE-NAMES-FORMAT-SKEW decision f).
- D8 (amendment 0.3, implementation, 2026-11-17). What the code
  measured that 0.2 had wrong or left open; no owner decision changes.
  - The stamp sits in the `review pr` command
    (`src/repoach/cli/review_cmds.py`, frontier), right after
    `run_review` returns: it is the step before the workflow's upload.
    `orchestrator.py` is not frontier (SP-ORCH-DOCSTRING owns it), and
    that spec's `depends_on` is empty by design.
  - D3's column check covers the four tables the gate reads (F6), not
    `pr_findings` alone: `<table>.<column> missing`. On a ledger stamped
    with this reader's format every declared column must be there. On
    an unstamped or older ledger, the columns this reader's own
    migrations add on open (`_ADDED_FINDINGS_COLUMNS`,
    `_ADDED_REVIEW_COLUMNS`, `pr_spec_coverage`'s `_ADDED_COLUMNS`,
    named module constants since this PR) are exempt: the reader heals
    them before any read, as it always did, so "a stamped lower format
    proceeds" holds without the older snapshot, which lives in
    `tests/` and is not shipped.
  - Two stamps that are not a format are named too:
    `ledger_meta.format missing` and `ledger_meta.format='0' is not a
    positive integer`; an unstamped writer reads `written by repoach
    (unstamped)` in every message.
  - `<n>` in D4's reason is the writer's format when it is newer, else
    `LEDGER_FORMAT + 1`: a writer of the same format that carries an
    unknown value forgot its bump, and the reader that knows the value
    carries at least the next format.
  - `stamp`, `demo` and `check` take an optional version label
    (`--written-by`, `--reader`): both worktrees of `skew_replay.sh`
    run on one interpreter, whose installed metadata names one
    version, so the script labels each side `<ref> (<sha7>)`. `PYTHON`
    names the interpreter (default `python`), as `PIPX` does for
    `wheel_smoke.sh`.
  - Edges (Architecture Impact): `ledger_format.py` reads `pr_merges`
    from `persistence.py` (SP-REVIEW-PERSIST-RECORDED-AT); the tests
    read the attempts comment (SP-AUTO-MERGE-WAITS-FOR-CHECKS-NOT-ITSELF),
    run the orchestrator under `review pr` (SP-ORCH-DOCSTRING) and copy
    the settings (SP-DB-PATH-XDG). The dependency cycles stay 27.
- D9 (amendment 0.4, verifier findings, 2026-11-17). No owner decision
  changes; the shape is the one `develop` already writes.
  - `generated_checks` is a gate table (F6 corrected): it joins
    `GATE_TABLES`, and its columns join `1.json`. Bootstrap (Hard
    part): `generated_store.py`, `generated_types.py` and
    `spec_gate.py` are byte-identical to `origin/develop` `92cd241` on
    this branch (`git diff --stat origin/develop` lists none of them),
    so format 1 still is "what the ledger already was"; T7 pins it.
  - D3's value check covers every gate-table column a reader decodes
    into a closed vocabulary, not the three of `pr_findings` alone:
    `pr_findings.{claim_type,severity,status}`,
    `pr_spec_coverage.contract` (`ContractKind`),
    `generated_checks.state` (`GeneratedState`) and
    `generated_checks.script_ref` (`ScriptRef`), each scoped to the
    pull request's rows, `<table>.<column>='<v>' is not a <Vocabulary>
    this reader knows`. `contract` and `script_ref` were decoded by a
    fallback (unknown → `""`, unknown → `head`): a silent re-judgement
    of a value the writer meant otherwise, the class Easy solution
    rejected. The decoders keep their fallback, owned by their specs;
    on the gate path the check now runs first, so no unknown value
    reaches them. A healed column a file lacks (`contract` on an older
    ledger) holds no value to check and is skipped.
  - One wording for a stamp that is not a format: `ledger_meta.format=
    '<raw>' is not a positive integer`, for `x`, `0` and `-1` alike.
  - `review fix` stamps an existing ledger once the Coder returns: the
    coder job re-uploads the ledger (`auto-review.yml`, "Upload
    findings ledger (post-fix)") with rows its own code wrote, whatever
    the in-run re-review does next.
  - Edge: `ledger_format.py` imports `generated_checks`,
    `record_generated_checks`, `GeneratedCheck`, `GeneratedState` and
    `ScriptRef` from SP-GENERATED-FILES-ARE-VERIFIED-NOT-READ's files;
    the `review fix` stamp test builds a `CoderFindingsResult`
    (SP-DEDUP-CLASSIFICATION-CONSTANTS). The dependency cycles stay 27.
- D10 (amendment 0.5, verifier residual, 2026-11-17). A shape includes
  the encoding of a JSON TEXT column: D1's snapshot gains `json`,
  `<table>.<column>` → `list[str]`, `dict[str, str]`, `… or empty`
  where `NULL`/`""` stand for none. A `generated_checks` row with
  `argv='make'` passed `check` and then raised `JSONDecodeError` in
  `settlements_at_head`. `check` now decodes, for the pull request's
  rows, every JSON column of the five gate tables:
  `generated_checks.{argv,sources_changed,producer_inputs_changed}`
  (`list[str]`, decoded with no guard), `pr_merges.pending_checks`
  (`list[str] or empty`) and `pr_spec_coverage.origins`
  (`dict[str, str] or empty`). A value that does not decode or has
  another shape is `<table>.<column>='<value, 60 chars>' is not JSON
  <shape> this reader knows`, `SKIP_LEDGER_SKEW`. `pending_checks` and
  `origins` are decoded by a fallback that logs and reads a bad value
  as none, dropping what the writer recorded: they are checked for the
  reason D9 checks `contract`. `missing`, `planned`, `draft_refusals`
  and `report` are separator-joined text, not JSON: any string decodes,
  so they declare no shape. The decoders stay as their specs own them
  (SP-GENERATED-FILES-ARE-VERIFIED-NOT-READ for the three lists); the
  check runs before them on both entry points. Bootstrap: the declared
  shapes are what `origin/develop` `92cd241` writes
  (`record_generated_checks`, `record_merge`, `record_spec_coverages`,
  unchanged by this branch); T7 pins them. No column or value is added.

## End state

A review run's `repoach_review.db` carries `ledger_meta` with its
format, writer version and time. `main`'s gate, on a ledger of a newer
format or with a value outside its enums, writes on the pull request
`SKIP_LEDGER_SKEW — ledger skew: pr_findings.severity='later' is not a
Severity this reader knows (written by repoach 0.2.0.dev14+gabc1234;
this gate is repoach 0.1.0); a release carrying format 2 is needed
before this lane can judge this head`, exits 5, and the pull request
merges after the release by the next re-arm, with no admin merge. A
developer who adds an enum value sees
`test_live_snapshot_matches_the_committed_format` red until
`LEDGER_FORMAT` is bumped and `2.json` committed. `scripts/skew_replay.sh
origin/main origin/develop` prints `ledger: ok` or the refusal, and
`docs/releasing.md` runs it.

## Easy solution rejected

Make the reader tolerant: map an unknown severity to `blocking` (or
`advisory`), an unknown status to `open`, and go on. Rejected: a
mapping chosen by the older reader is a judgement the writer did not
make; `note` mapped to `blocking` would have held #303 on findings that
hold nothing, and the reverse mapping would have merged over a severity
the writer meant to block. The reader cannot know what a value it does
not define means, and the honest output is to say so and wait for the
code that does.

Also rejected: `PRAGMA user_version` alone (an integer with no writer
version, so the refusal could not name who wrote the ledger); catching
`ValueError` in `_rows_to_findings` and returning the known rows (a
silent drop of the unknown ones is the silent-green class); and a
format per table (Q3: `rule_version` already exists for coverage and
is a different kind of number, D6).

## Hard part

The stamp lands on the writer first. This spec merges into `develop`,
so the review runs stamp from that day on, while `main`'s reader, until
the next release, has neither `check` nor `ledger_meta` in its
metadata. An unknown **table** is harmless to it (F6: `select(table)`
never reads `ledger_meta`), so the stamp itself cannot crash the older
reader; but this pull request must add no enum value and no column,
or it would be the last crash of the kind it closes. After one release
both sides carry the contract. The test T7 holds that line: the
snapshot committed by this spec equals the live shape of `develop`
without this spec, format 1 is "what the ledger already was".

And `SELECT DISTINCT` over the enum columns is the honest check, not a
schema version alone: a writer that forgot the bump (D1's test exists
so it does not, but the reader cannot see the writer's tests) still
cannot pass an unknown value through, and the refusal names the value.
The cost is three short queries on the pull request's rows, before a
gate that already re-verifies every blocking finding on disk.

## Goals

- G1: the ledger carries `format`, `written_by`, `written_at`; the gate checks them before reading rows.
- G2: a newer format, an unknown enum value or a missing declared column is `SKIP_LEDGER_SKEW`, exit 5, named on the pull request; never a traceback.
- G3: `LEDGER_FORMAT` cannot drift from the shape: the snapshot test is red on an un-bumped change.
- G4: the skew between two refs is measurable in one command, at release time.

## Non-Goals

- NG1: no migration of values; the reader refuses, the release clears.
- NG2: no change to `pr_spec_coverage.rule_version` (D6).
- NG3: no change to which code `merge-on-ci.yml` runs (umbrella Q1).
- NG4: no change to the artifact transport (SP-LEDGER-TRANSPORT).

## Assumptions

- A1: the ledger file is SQLite written by one review run at a time (SP-FINDINGS-INIT-RACE handles the creation race; the stamp is one `INSERT OR REPLACE` per key after the run's writes).
- A2: `repoach.__version__` is readable in the review job and in the gate job (`pip install -e ".[dev]"` records the metadata, F7).

## Interface

```python
# src/repoach/review/ledger_format.py
LEDGER_FORMAT: int = 1
ledger_meta = Table("ledger_meta", metadata, Column("key", String, primary_key=True), Column("value", String, nullable=False))

class LedgerSkewError(RuntimeError):
    """The ledger carries a format, column or value this reader does not define; the message names them with both versions."""

class LedgerCheck(BaseModel):
    format: int                 # 0 when unstamped
    written_by: str             # "" when unstamped
    written_at: str             # "" when unstamped
    reader: str                 # repoach.__version__
    rows_checked: int           # pr_findings rows of the pull request whose enum columns were read

def snapshot() -> dict[str, object]: ...                 # tables -> columns (name, type); enum columns -> values; from the live metadata and enums
def stamp(db_path: Path, *, written_by: str | None = None) -> None: ...                 # creates ledger_meta if absent, upserts the three keys
def check(db_path: Path, pr_number: int, *, reader: str | None = None) -> LedgerCheck: ...   # raises LedgerSkewError (D3); an absent file or absent pr_findings is an empty, unstamped ledger
def demo_ledger(db_path: Path, pr_number: int = 0, *, written_by: str | None = None) -> None: ...  # one finding per enum value of each enum, one coverage and one integrity row, stamped (D5)

# python -m repoach.review.ledger_format {snapshot | stamp --db P [--written-by V] | check --db P --pr N [--reader V] | demo --db P [--pr N] [--written-by V]}   (labels: D8)
#   stdout: one JSON object (SP-CLI-STDOUT-ONE-JSON); check exits 5 on LedgerSkewError with the message on stderr

# src/repoach/review/auto_merge.py
OUTCOME_SKIP_LEDGER_SKEW: str = "SKIP_LEDGER_SKEW"      # in the exit-5 set of merge_exit_code

# scripts/skew_replay.sh <reader-ref> <writer-ref> [--keep]   # exit 0 ok, 5 skew, 2 a ref does not resolve or a worktree cannot be made
```

The gate: `run_auto_merge` and the `review gate` command call
`check(db, pr_number)` right after the ledger is located and before
`decide_at_head`; `LedgerSkewError` → the outcome of D4.

## Behavior

### Nominal
A stamped ledger of format `LEDGER_FORMAT` with known values →
`LedgerCheck`, the gate proceeds as today; `review gate` prints
`ledger: format 1, written by repoach 0.1.0`.

### Edge cases
- unstamped ledger (format 0), known values → proceeds, `review gate` prints `ledger: unstamped (pre-format), values known`.
- stamped with a lower format than the reader's → proceeds (an older writer; the reader's snapshots cover it), printed.
- format equal, an enum value unknown → refusal naming the value (a writer that forgot the bump).
- format newer, every value known → refusal naming the format (D3, last sentence).
- a pull request with no rows → `rows_checked 0`, proceeds.

### Failure scenarios
- `ledger_meta` present with a `format` that is not a positive integer (`x`, `0`, `-1`) → `LedgerSkewError: ledger_meta.format='x' is not a positive integer` (one wording, D8 and D9).
- the SQLite file is unreadable → the existing `OperationalError` path, unchanged (not a skew).
- `scripts/skew_replay.sh` cannot resolve a ref → exit 2 naming it, no worktree left behind.

## Tests

| # | File | Test | Mutation that turns it red |
|---|---|---|---|
| T1 | `tests/unit/test_ledger_format_skew.py` | `test_live_snapshot_matches_the_committed_format`: `snapshot()` equals `tests/fixtures/ledger_format/1.json` | add `Severity.LATER = "later"` without bumping |
| T2 | same | the newer-shaped payload: `tests/fixtures/ledger_skew/format_2_with_later_severity.sql` (a text dump: `ledger_meta` format 2, writer `repoach 9.9.9`, a `pr_findings` row with `severity='later'`) loaded into a temp SQLite → `check` raises naming `format 2 is newer than this reader's 1` and both versions | skip the format comparison |
| T3 | same | same format, one row `severity='later'` → raises naming `pr_findings.severity='later'`; same for `status` and `claim_type`, and (0.4) for `pr_spec_coverage.contract`, `generated_checks.state` and `generated_checks.script_ref`, scoped to the pull request's rows; `fetch_generated_checks` raises `ValueError` on the same ledger (0.5) A JSON column value off its declared shape (`argv='make'`, `'[1]'`, `''`; `pending_checks='ci'`; `origins='[]'`) is named; `NULL`/`''` proceed where the column allows none. | drop one of the six entries of `ENUM_COLUMNS` or the five of `JSON_COLUMNS` |
| T4 | same | a declared column dropped from the fixture (`ALTER TABLE … DROP COLUMN budget_used`) → raises naming the column before any row is read, for each of the five gate tables; an unstamped ledger lacking the healed `contract` column proceeds | let `select` raise `OperationalError`; query an absent healed column |
| T5 | same | `run_auto_merge` with a forge fake and a skewed ledger → outcome `SKIP_LEDGER_SKEW`, `merge_exit_code` 5, one attempt recorded with the reason; `review gate` prints the line and exits 5; no traceback (`capsys`) | let `LedgerSkewError` propagate |
| T6 | same | an unstamped ledger with known values proceeds; a stamped lower format proceeds; `rows_checked` counts the pull request's rows only | refuse format 0 |
| T7 | same | format 1 is what the ledger already was: `1.json` lists exactly 3 severities, 10 statuses, 8 claim types and the 20 `pr_findings` columns of F4, plus the columns of `pr_review_integrity`, `pr_spec_coverage` and `pr_merges` as they are on `origin/develop` `5cea5a7`, and (0.4) `generated_checks`'s 17 columns, the 6 `GeneratedState` values, the 2 `ScriptRef` values and the 5 `ContractKind` values as they are on `origin/develop` `92cd241` (0.5) `json` equals what develop's three writers encode. | add an enum value or a column in this pull request |
| T8 | same | `demo_ledger` writes one finding per value of every enum, one coverage row per contract kind and one generated check per state (both script refs among them), stamped; `check` on it passes with `rows_checked == 8 + 3 + 10 == 21` (the `pr_findings` rows) (0.5) Every JSON column holds a non-empty value. | leave an enum out |
| T9 | same | `scripts/skew_replay.sh HEAD HEAD` exits 0 with `ledger: ok`; the test runs the working tree's script (0.4: not the clone's committed copy, so an uncommitted edit is the one judged) inside a temp clone whose refs it replays, `--keep` absent, and asserts `tmp/skew/` is removed | leave the worktrees behind; check with the writer's code (both uncommitted) |

## Success conditions

- C1 (external oracle: the ledger that crashed the live gate): the verifier downloads the artifact of PR #303 (`gh api repos/repoachhq/repoach/actions/artifacts?name=findings-ledger-303`, the zip, `repoach_review.db`) and runs `python -m repoach.review.ledger_format check --db repoach_review.db --pr 303` under this branch's code → `ledger: unstamped (pre-format), values known`, exit 0, `rows_checked` equal to the 8 findings release 11 read (F3). Then, on a copy, `sqlite3 repoach_review.db "UPDATE pr_findings SET severity='later' WHERE id=(SELECT min(id) FROM pr_findings WHERE pr_number=303)"` → exit 5, the message naming `pr_findings.severity='later'`, the writer (`unstamped`) and the reader version. Both command lines and outputs are written beside this line.
  - Measured 2026-11-17 by the implementer, on artifact 14289970435
    (`findings-ledger-303`, run 43994326687, 01:20Z, the ledger gate run
    43995248874 crashed on): `python -m repoach.review.ledger_format check
    --db repoach_review.db --pr 303` → stderr `ledger: unstamped
    (pre-format), values known`, stdout `{"format":0,"written_by":"",
    "written_at":"","reader":"0.1.0","rows_checked":8}`, exit 0. After
    `sqlite3 copy.db "UPDATE pr_findings SET severity='later' WHERE
    id=(SELECT min(id) FROM pr_findings WHERE pr_number=303)"`: stderr
    `ledger: pr_findings.severity='later' is not a Severity this reader
    knows (written by repoach (unstamped); this gate is repoach 0.1.0)`,
    exit 5. The verifier re-runs both.
- C2 (external oracle: `scripts/skew_replay.sh`): `scripts/skew_replay.sh HEAD HEAD` → `ledger: ok (format 1, …)`, exit 0; `scripts/skew_replay.sh HEAD <throwaway commit adding Severity.LATER and bumping LEDGER_FORMAT to 2 with its 2.json>` → exit 5 naming `format 2 is newer than this reader's 1`; `scripts/skew_replay.sh origin/main HEAD` → exit 2 naming `reader origin/main has no ledger_format module`, the measured bootstrap of Hard part, written beside this line with the `origin/main` SHA.
  - Measured 2026-11-17 by the implementer, `origin/main` `f329bf3`:
    `scripts/skew_replay.sh HEAD HEAD` → `ledger: ok (format 1, writer
    HEAD (<sha7>), reader HEAD (<sha7>))`, exit 0; against a local
    throwaway commit adding `Severity.LATER` with `LEDGER_FORMAT = 2` and
    its `2.json` (never pushed) → `ledger: format 2 is newer than this
    reader's 1 (written by repoach <sha7> (<sha7>); this gate is repoach
    HEAD (<sha7>))`, exit 5; `scripts/skew_replay.sh origin/main HEAD` →
    `skew_replay: reader origin/main has no ledger_format module
    (f329bf3)`, exit 2. `tmp/skew/` absent after each. T9 holds the
    ok, the newer-writer and the unresolved-ref shapes in a clone.
- C3: `pytest -q tests/unit/test_ledger_format_skew.py tests/unit/test_findings_schema_race.py tests/unit/test_review_auto_merge.py tests/unit/test_merge_attempts_ledger.py` green with T1–T9 in `-v`; `repoach arch check --base origin/develop` → `edge-honesty: ok`; `docs/merge_gate.md` carries a dated section "The ledger names its format" and `docs/releasing.md` the `skew_replay.sh` step; `shellcheck scripts/skew_replay.sh` clean (the `ShellCheck` workflow judges it).

## Architecture Impact
- Adds dependency: SP-LEDGER-FORMAT-IS-VERSIONED -> SP-FINDINGS-INIT-RACE (`ledger_format.py` imports the `Table` objects, the enums and `init_findings_schema` from `findings.py`, that spec's file)
- Adds dependency: SP-LEDGER-FORMAT-IS-VERSIONED -> SP-MERGE-EXIT-CONTRACT (the new outcome is one of its exit-5 skips; the tag joins the table in the `review merge` docstring)
- Adds dependency (0.3): SP-LEDGER-FORMAT-IS-VERSIONED -> SP-REVIEW-PERSIST-RECORDED-AT (`ledger_format.py` imports `_pr_merges`, `_ADDED_REVIEW_COLUMNS` and `init_schema` from `persistence.py`, that spec's file)
- Adds dependency (0.4): SP-LEDGER-FORMAT-IS-VERSIONED -> SP-GENERATED-FILES-ARE-VERIFIED-NOT-READ (`ledger_format.py` imports the `generated_checks` table, its writer and its vocabularies from `generated_store.py` and `generated_types.py`, D9)
- Adds dependency (0.4): SP-LEDGER-FORMAT-IS-VERSIONED -> SP-DEDUP-CLASSIFICATION-CONSTANTS (the `review fix` stamp test builds a real `CoderFindingsResult` from `coder_findings.py`, D9)
- Adds dependency (0.3): SP-LEDGER-FORMAT-IS-VERSIONED -> SP-AUTO-MERGE-WAITS-FOR-CHECKS-NOT-ITSELF, SP-ORCH-DOCSTRING, SP-DB-PATH-XDG (the tests import `merge_wait`, `orchestrator` and `core.config`)
- New resource: `db:table:ledger_meta` (created and read only by `ledger_format.py`); `format:ledger-format` (the snapshot files). The gate (`auto_merge.py`, `review_cmds.py`, frontier) imports `ledger_format`; `review pr` (`review_cmds.py`, frontier) calls `stamp` (D8). No cycle: `findings.py` and `persistence.py` import nothing from the new module.

## Diagram
```mermaid
flowchart LR
    O[review run: orchestrator] -->|writes rows, then stamp| L[(repoach_review.db + ledger_meta)]
    L --> C[ledger_format.check]
    C -->|ok| G[gather_merge_facts]
    C -->|LedgerSkewError| S[SKIP_LEDGER_SKEW, exit 5, attempts comment]
    N[snapshot test] --> F[tests/fixtures/ledger_format/N.json]
```

## Acceptance Criteria
- [ ] AC1: `pytest -q tests/unit/test_ledger_format_skew.py` → green. Today: no such file.
- [ ] AC2: `python -m repoach.review.ledger_format snapshot` equals `tests/fixtures/ledger_format/1.json`.
- [ ] AC3: `scripts/skew_replay.sh HEAD HEAD` → `ledger: ok`, exit 0.
- [ ] AC4: `repoach arch check --base origin/develop` → `edge-honesty: ok`; `pytest -q tests/unit/test_review_auto_merge.py tests/unit/test_merge_attempts_ledger.py` green.

## Open Questions
- None. The owner decided O3 (one integer) and O5 (manual step) on 2026-11-17 as recommended, recorded in D7; approved with the family (SP-GATE-NAMES-FORMAT-SKEW decision g).
