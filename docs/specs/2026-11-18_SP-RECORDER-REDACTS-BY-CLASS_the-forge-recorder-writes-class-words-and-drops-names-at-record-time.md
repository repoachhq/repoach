---
id: SP-RECORDER-REDACTS-BY-CLASS
title: The forge recorder replaces every login by its class word, drops names and avatars, makes user ids synthetic at record time, and refuses a fixture it cannot classify
version: 0.36
status: approved
author: agent
created: 2026-11-18
updated: 2026-12-09

owns:
  code: [scripts/record_forge_fixture.py, scripts/redact_forge_fixtures.py, tests/unit/test_forge_recording_redaction.py, tests/unit/test_forge_recording_acceptance_corpus.py, tests/unit/test_forge_recording_redaction_urls.py, tests/unit/test_forge_recording_redaction_known_values.py, tests/unit/test_forge_recording_redaction_edges.py, tests/forge_recording_support.py, tests/forge_corpus_model.py, tests/forge_corpus_rows_1.py, tests/forge_corpus_rows_2.py, tests/forge_corpus_rows_3.py, tests/forge_corpus_rows_4.py, tests/forge_corpus_rows_5.py, tests/unit/test_forge_closure.py, tests/unit/test_forge_closure_linearity.py, tests/unit/test_forge_recorder_sweep.py, tests/unit/test_forge_recording_review_fit.py]
  resources: []

depends_on: [SP-UNIVERSAL-FORGE, SP-SCRUB-PERSONAL-DATA-AT-HEAD]
provides_to: []

constraints:
  class_words: [maintainer, author, bot, agent, service]
  exit_unclassified: 2
---

# The forge recorder redacts by class at record time

Amendment log. Amendments 0.2 to 0.32 are kept verbatim in
`docs/specs/_amendments_recorder-redacts-by-class_0.2-0.20.md` (0.2 to 0.20, 2026-11-18 to 2026-11-23) and
`docs/specs/_amendments_recorder-redacts-by-class_0.21-0.32.md` (0.21 to 0.32, 2026-11-23 to 2026-11-30); the sections below state the
rules in force, and each amendment that a section cites by number (`0.17`, `0.28 (g)`) is in
one of those two files. The measurements of AC3, AC4, AC5 and AC8 are kept verbatim in
`docs/specs/_measurements_recorder-redacts-by-class.md` (0.34).

Amendment (0.36, 2026-12-09): review of PR #428 at `6322e81e`. No rule changes. AC10 and the
`## Tests` list claimed the test proves the readers linear, beyond the measurement 0.35 limits to
the reads visible to `_CountedStr`; both now say it bounds the growth of those instrumented
character reads. At `fc06838f`, the same limit is applied to the remaining wording of 0.35, the
linearity test module and its `_tests_` row.

Amendment (0.35, 2026-12-08): issue #406. Amends C15 (0.20 (n)): the bound on the closure host
readers (`_led`, `_version_context`, `hosts`, `public_addresses` and `judge` over them) is on
growth, not a wall-clock budget. The 0.20 test asserted `time.perf_counter() - started
< 8.0`, which measured host load under `pytest -n auto` and failed pre-merge CI in #389 and
#425. C15 now requires the count of character reads instrumented by `_CountedStr` to grow from
`n` to `4n` by a ratio strictly under `8x` for a `4x`
input (a linear count is `~4x`, a prefix-copying quadratic one `~16x`) — while keeping the
5 000-URL and 1 MB diff correctness assertions and every lead-shape assertion. A permanent
deterministic test pins that a monkeypatched prefix-copying variant of `_led` or
`_version_context` exceeds the `8x` bound (AC10). The measurement is deliberately limited to
the reads visible to `_CountedStr`: `__getitem__` (indexing and slicing), `__iter__`, `find`,
`rfind` and `count`. Reads through `re`, `in`, `startswith` or `split` are not counted, and
neither are operations on the plain `str` returned by a slice, so AC10 bounds nothing about
those uninstrumented operations, regex scans included.

Amendment (0.34, 2026-11-30): review round 16 of PR #319 at `f945d4e`. No rule changes. (a) `ci.yml`'s
`Pytest — fixture deny-list` step runs on a `push` alone: a `pull_request` step ran the head's own
test and `tests/conftest.py` with the secret in its environment, and could print an entry in a form
the runner's masking misses. Before a merge, `scripts/ci_local.sh` and `scripts/safe_merge.sh` run
the same test against the deny-list file (`docs/security_posture.md`, G2), and the comment of the
step names `repoach.core.denylist`; `docs/tech_debt.md` rows 113 and 115 are dropped, and the amendment
log keeps its note of the second one as history. (b) Two lines of the amendment log named a private
repository and a client project; they read `<private repository>` and `<client identifier>`.
(c) `find_secret_tokens` is `find_secret_tokens_and_keys` (the amendment log keeps the old name): it reads
token shapes in the raw text and secret-shaped keys in the decoded JSON, where `has_secret_token`
reads every decoded form. (d) AC9 and `tests/unit/test_forge_recording_review_fit.py` measure the
three files the diff scoper refused at `e087615` (findings 181 to 183) under the 140 000-character
cap of one file's diff, and every file the spec owns under 130 000 characters. (e) The judge of
finding 181 read this spec at about 135 000 characters and could not tell it from the cap: AC3, AC4,
AC5 and AC8 keep their requirement and their selectors and move the measurements that followed
them to `docs/specs/_measurements_recorder-redacts-by-class.md`, kept verbatim, so the spec holds
about 88 000 characters. (f) `tests/unit/test_forge_recording_review_fit.py` reads `docs/specs`, which the
suite job does not check out, so `.github/affected-jobs.toml` lists it under `[gate].pytest` with the other tree
judges; the gate's `test_gate_pytest_is_exactly_the_judges_their_suite_job_would_skip` failed at `c4ba4b1`
without that line.

Amendment (0.33, 2026-11-30): review round 15 of PR #319 at `e087615`. The diff scoper
refused this change at `e087615`: three files, this spec (288 459 characters), the redaction
tests (400 471) and the acceptance corpus (520 676), each exceeded the 140 000-character cap
of one file's diff, so no reviewer read them and each carried a blocking
`spec_gap` finding (SP-DIFF-SCOPER-OVERSIZE-BLOCK). No rule changes. (a) The amendment
narrative moves to the two files above and the tests table to
`docs/specs/_tests_recorder-redacts-by-class.md`; every file stays under 130 000 characters. (b) The redaction tests split into four
files by topic and the corpus rows into five row modules, with their shared helpers in
`tests/forge_recording_support.py` and `tests/forge_corpus_model.py`: the 204 tests, the
corpus rows and their order are unchanged, and `ci.yml`'s node id
`tests/unit/test_forge_recording_redaction.py::test_fixtures_hold_no_denylisted_value` still
names one collected test. (c) `test_every_node_id_ci_deselects_is_one_collected_test` collects
the four redaction files together, so its `> 100` bound is held unchanged. (d) The
`CONSTANT_FIELDS` docstring and the line of D3 above say what the code does: those two
fields are exempt from the closure oracle only, the generic class, the deny-list and the
secret token still judge them. (e) `docs/security_posture.md` cites `EXTENSION_TLDS` instead
of a count of country codes that had drifted from the table.

## Intent

Child 2 of SP-REPO-CARRIES-NO-PERSONAL-DATA. SP-SCRUB-PERSONAL-DATA-AT-HEAD
rewrites the recorded forge fixtures by hand to class words; this spec
makes the recorder write that shape itself, so the next
`scripts/record_forge_fixture.py` run against a real pull request
cannot bring a handle, a real name, an avatar URL or a user id back
into `tests/fixtures/forge/`.

## Threat model

(0.12, owner decision 2026-11-18.) The recorder protects against
personal data that leaks **by accident** from real pull requests —
logins, real names, user and repository ids, private hosts, namespaces,
repository names, home paths, public IPv4 addresses, personal mailboxes,
branch names, Co-authored-by noreply trailers, URLs with userinfo or
double slashes, and embedded GitHub user node ids. It does **not**
protect against an adversary who crafts text on purpose to evade the
recorder or its closure oracle. Forms that require deliberate
obfuscation (Unicode confusables, invisible characters, Markdown
splitting or escaping, non-node-id base64 payloads, JSON-in-a-string
escapes) are out of scope and accepted under NG4: what 0.11 already
handles for them is kept as best-effort defence-in-depth, without any
claim that they are caught in general.

## Context

### Measured on `origin/develop` `0be2a56` (2026-11-18)

| # | Fact | Where |
|---|---|---|
| F1 | The recorder keeps an allow-list of keys and drops everything else, recursively; `login`, `name`, `username`, `id`, `url` and `web_url` are kept | `src/repoach/forge/recording.py:32` (`RECORDED_FIELDS`), `:74` (`"login"`), `:82` (`"name"`), `:122` (`"url"`), `:124` (`"username"`), `:125` (`"web_url"`), `:142-145` (`redact_payload`) |
| F1b | The forges read `name` as a check-run or job name, `url` as a pull request's URL and `web_url` as a merge request's, a pipeline's and a job's URL; none reads `avatar_url`, `html_url`, `full_name` or `email` | `src/repoach/forge/github.py:281,1776,1809` (`entry.get("name")`, `r.get("name")`), `:501` (`payload.get("url")`); `src/repoach/forge/gitlab.py:223` (`mr.get("web_url")`), `:982` (`pipeline.get("web_url")`), `:1016` (`job.get("name")`), `:1021` (`job.get("web_url")`); `git grep -n -E '\.get\("(avatar_url\|html_url\|full_name\|email)"' src/repoach/forge` → 0 |
| F1c | The keys the readers consume from a user object (`user`, `author`, `approved_by[].user`): `login` (`github.py:239,489`), `username` (`gitlab.py:171,725`) and the numeric `id` (`gitlab.py:728`, `Review(id=_int(user.get("id")) or 0)`); no reader consumes a user's `name`. The GitLab approvals fixture expects the user ids `11` and `12`; a dropped user `id` would replay as `0` | `git grep -n -E '(user\|author)\.get\("' src/repoach/forge/{github,gitlab}.py` → those five lines; `tests/fixtures/forge/gitlab/reviews_two_approvals.json` (`"id": 11`, `"id": 12`); the GitHub GraphQL `author.id` is the user's node id (`MDQ6…`), read by nothing, present in the three fixtures of F3 |
| F2 | Secret-shaped keys are dropped by name: token, secret, password, private_key, api_key, `node_id`, email | `src/repoach/forge/recording.py:138` (`SECRET_KEY_RE`), `:191-194` (`_secret_keys`) |
| F3 | Three fixtures carry the maintainer's handle as `login`, the real name as `name` and the GitHub user node id as the `id` of the recorded `author` object | `tests/fixtures/forge/gate/pr202_capture.json:17`; `tests/fixtures/forge/github/open_pull_requests.json:24`; `tests/fixtures/forge/github/pull_request.json:19` (parent F9) |
| F4 | Twelve fixtures carry the handle, in `login`/`username` values and in recorded argv (`collaborators/<handle>/permission`, `members/all?query=<handle>`) | `tests/fixtures/forge/github/*.json` (7), `tests/fixtures/forge/gitlab/is_maintainer*.json` (4), `tests/fixtures/forge/gate/pr202_capture.json` (parent F8) |
| F5 | Replay is argv-for-argv: the first argv that differs from the recording fails the conformance suite | `src/repoach/forge/recording.py:1-13` (module docstring), `:285-300` (`ReplaySpawn.__call__`) |
| F6 | The recording script is a frontier file (no owner) and imports the recording module; the recording module is owned by SP-UNIVERSAL-FORGE | `scripts/record_forge_fixture.py:18,29-37`; `Registry.owner_of("src/repoach/forge/recording.py")` → `SP-UNIVERSAL-FORGE`, `owner_of("scripts/record_forge_fixture.py")` → `None` |
| F7 | The redaction rule the fixtures follow is SP-SCRUB-PERSONAL-DATA-AT-HEAD D1 (`format:redaction-rule`): login → class word, name and user id dropped, host → placeholder | that spec's D1 table |

## Decisions (2026-11-18, rewritten at 0.17 on 2026-11-22)

The guarantee (D3, D7, D8) is stated first; the placeholders (D1, D1b,
D1c, D2) are the quality layer under it. Every rule below names the test
that turns red when it is broken; the acceptance corpus
(`tests/unit/test_forge_recording_acceptance_corpus.py`, AC1) pins the
whole behaviour row by row.

- D7 (0.17). **Known private values are replaced everywhere, as exact
  tokens.** `known_values(raw, *, roles, remote, denylist) -> Known` in
  `src/repoach/forge/recording.py` builds, before any rewrite, the set `K`
  of `(kind, ordinal, value)` the fixture must not hold, from these
  sources and no other guess:
  1. **structured fields of the recorded exchanges** (the decoded JSON
     answers, the argv, the method's arguments, the checkout's `origin`
     remote): every value under `login`/`username`/`author`/`resolved_by`/
     `user` (kind `login`, with `raw_logins` of the raw stdout so a login
     under a dropped key counts), every `id` of a user object in every
     form `user_id_key` names (the number, its digit string, the legacy
     node id padded and unpadded, the current `U_` node id — kind `id`),
     every `id` of a repository object (kind `id`), a user object's `name`, or
     the `name` beside a mailbox of a git author or committer object that holds
     no `login`, and a GitLab commit object's `author_name` and
     `committer_name` beside `author_email` and `committer_email` (0.18, 0.19; kind `name`: the whole value, which is judged but not replaced, and
     each of its words of at least `NEEDLE_MIN_LENGTH` letters or digits,
     which are replaced: row `name_multiword_name_in_title`), a user object's `email`,
     `public_email` or `commit_email`, and a commit object's `author_email` and
     `committer_email` (kind `mailbox`: the whole mailbox
     and its local part when at least `NEEDLE_MIN_LENGTH`; its host is a
     `host` value), the host of every URL under `URL_KEYS` and of the
     remote (kind `host`; `FORGE_HOSTS` always), and the namespace and
     repository of the remote's path, of every `URL_KEYS` value on a host
     that is not a public forge's, and of every argv API path
     (`repos/<o>/<r>`, `projects/<o>%2F<r>`, the CLI templates aside;
     an argv string of a recorded call and no other string, 0.25; each
     source and its reading are one row of `PROVENANCE`, 0.26; a GitHub
     API path `repos/<o>/<r>/<REST word>` in the structured sources of a
     call, never in prose, 0.27, NG4-16; prose is the channel the call
     declares, never a string's wording: a prose key, a prose argv field
     or flag, a declared stdin, a positional argument the method's
     signature names, 0.28;
     kind `segment`, through `path_identity`);
  2. **the deny-list** (kind `deny-list`; a numeric entry also in its two
     node-id forms);
  3. **the text reader of the oracle** (D8, `closure.hosts`, run over every
     decoded form of the string, 0.18): every
     host-shaped token found in any string of the raw exchanges that is
     neither a placeholder-class host nor on the public allowlist is a
     `host` value, and the namespace and repository of the path that
     follows it are `segment` values when the host is not a public
     forge's (through `path_identity`: every segment of a URL behind a
     scheme on the recorded instance, the first two `/<a>/<b>` after any
     other lead, so `//cdn.example.io/<ns>/<repo>/app.js` keeps
     `app.js`; rows `r10_a_proto_rel_*`, `reg_url_ftps_*`). **0.20**: the
     path is read only after a **led** host or a followed label host,
     never after a followed address (a followed address is the oracle's
     to judge, NG4-2); a text path yields values only when it holds both
     a namespace and a repository, or names an owner through an API root
     (`_api_route`: `users/`, `orgs/`, `repos/`, `apps/`, `groups/`,
     `api/vN/`), or stands before a GitLab `/-/` separator (0.21, B1:
     `<group>/-/issues`, `<user>/-/snippets`, `groups/<g>/<sub>/-/epics`),
     or sits in the identity slot of a route grammar (0.22: the Web IDE's
     `-/ide/project/<ns>/<repo>/…`, Bitbucket Server's
     `users/<u>/repos/<r>` and `projects/<KEY>/repos/<r>`, GitHub's
     `orgs/<o>/teams/<t>`) — a reserved route word (`uploads`, `help`,
     `explore`, `-`, `marketplace`, `.well-known`, `_RESERVED_ROUTE_WORDS`)
     is never an identity and a package tarball `<pkg>/-/<pkg>-<v>.tgz`
     names no one (0.22), and what follows `packages/npm/` of GitLab's
     own npm registry (`api/vN/…/packages/npm/`, `_npm_registry`) names
     no one, its `@<scope>` included: a scope read from a URL is never
     learnt on any registry (0.24, NG4-15; 0.23 read it as a root group
     on a false premise); a lone segment (`/docs`, `/health`, `/explore`)
     is a page and is never learnt (NG4-11); nothing is read after a placeholder-class or public
     host (NG4-12). Structured sources (the remote, `URL_KEYS`) keep
     reading a lone segment; the remote and an argv API path
     (`_api_project`: `repos/<o>/<r>/…`, `projects/<ns>%2F<r>/…`) are
     not URL paths and read as `<ns>/…/<repo>` by construction
     (`path_identity(remote=True)`, 0.23, 0.24), so a namespace that is a
     reserved word (`assets`, a real GitHub account) is a value, and a
     namespace of two segments or more is a value as each of its leading
     paths too (`<a>/<b>` → `org`, 0.24), while a `URL_KEYS` value keeps
     the route grammar. A `projects/<a>%2F<b>`
     token in any string yields `a` and `b` as segments; a GitHub API
     path `[/][api/v<N>/]repos/<o>/<r>/<word>` in any string, not inside a
     longer path or a URL, yields `o` and `r` when `<word>` is a REST
     repository sub-resource (`_GITHUB_REPO_API_ROUTES`, 0.26; an owner
     that is a reserved word, a literal or a number is not learnt); a project id by
     D9 is an `id` value.
  A value shorter than `NEEDLE_MIN_LENGTH` (4) or equal to a class word
  or a placeholder is a configuration error when it comes from source 1
  (`NeedleError`, `needle <kind> <n>: too short` / `: a class word or
  placeholder`, exit 2, as at 0.10) and is silently not a value when it
  comes from source 3 (a third party's short segment must not make a
  recording unrecordable; the host itself is still a value). A
  `NON_PERSON_LOGINS` login, with or without `[bot]`, is no value; a
  `[bot]` login's stem follows D2: its `@<stem>` mention is a login value
  always, and its bare stem only when the recording mentions it (rows
  `reg_renovate_with_actions_checkout_title_and_docs_github` and
  `r10_o32_renovate_mend_io_and_docs_renovatebot`). The deny-list entries
  stand in `Known` as kind `deny-list`, judged by `residual` after the six
  kinds and never replaced.
  **Replacement** (`replace_known(text, known, mapping) -> str`): every
  value is replaced in every string of the fixture — every exchange's
  stdout (JSON values and raw text alike), stdin, stderr and argv, the
  method's `args` and `kwargs`, `source` after its head, every
  key outside `CODE_KEYS` being judged but never rewritten (a forge reads
  it), and `case` being judged but never rewritten (it is the author's own
  word: rows `reg_case_field_*` refuse a known value in it) — by its class token: a login by its role word (D2), a host by
  `forge.example.com`, a namespace by `org`, a repository by `project`, a
  user id by its synthetic number and a node id by `U_<n>` (D1c), a
  repository id by its synthetic `2001..2999` number, a name word and a
  mailbox local part by the class word of their user, a deny-list entry
  by nothing (the list refuses, it never redacts; D3). Longest value first.
  The boundary is one function, `token_pattern(word)`: letters and digits
  are inside a token, everything else delimits, `re.I`, casefolded on both
  sides; a `%2F` or `%2f` between two tokens is a delimiter as well
  (`projects/<ns>%2F<repo>` is the one URL-encoded shape the forges' own
  argv carries, so `zqgroup%2Fzqmainrepo` reads `org%2Fproject`); a node
  id is matched with its `=` padding when it has one. Replacement runs
  after the convenience redaction (D1b) and before the oracle (D3), so a
  shape the convenience layer did not recognise is still cleared, and a
  value it already turned into a placeholder is not touched twice. Pinned
  by the acceptance rows: `g_<class>_<carrier>` (eight host classes, ten
  carriers), `pos_*` (every position), `uid_*`, `pid_*`, `name_*`,
  `email_*`, `code_three_label_private_host_*`, the round-10
  `r10_a_proto_rel_*` and `r10_a2_*` shapes, and by
  `tests/unit/test_forge_recording_redaction_urls.py::test_known_values_are_replaced_as_tokens_in_every_position_by_construction`
  (every source of `K`, every kind, every position, `%2F`, padding,
  longest-first; mutating any one of them turns it red).
- D8 (0.17). **Host-shaped, mailbox-shaped and public, by construction.**
  `src/repoach/forge/closure.py` defines, with explicit sets and one short
  reader each, never a regex shared with `recording.py`:
  - a **label run**: `L1.L2…Ln`, `n >= 2`, each label `[A-Za-z0-9-]{1,63}`
    not starting or ending with `-`, an optional trailing `.`, delimited by
    any character outside `[A-Za-z0-9.-]`; `Ln` led by a letter, at least two
    characters (0.28 (n)); a run with digits only before `Ln` follows 0.28 (p);
  - **H1, led**: the run is immediately preceded by `<scheme>://`
    (`URL_SCHEMES` or any `[A-Za-z][A-Za-z0-9+.-]*://`) or by
    `<local>@` (a non-empty run of `LOCAL_CHARS` = letters, digits,
    `._%+-:${}` right before `@`); every such run is a host, whatever `n`;
  - **H2, led by `//` or followed** (0.18): `n >= 3`, `Ln` in `HOST_TLDS`,
    `L1` not in `REVERSE_DNS_HEADS` (`com`, `org`, `net`, `io`, `dev`, `me`,
    `co`, `edu`, `gov`: Java/Android/Maven reverse-DNS names such as
    `com.example.app` and `org.apache.commons.io`), and the run either
    right after `//` or right before `/<segment>` (a letter, a digit or one
    of `_-.~%` after the slash) or `:<port digits>`. **A dotted name that is
    neither led (by a scheme, `<local>@` or `//`) nor followed is ordinary
    text, whatever its last label** (`response.data.id`, `self.logger.info`,
    `cfg.Server.Host`, `Host mirror.zqcorp.net is down`): the rule is
    stated here and in `closure.hosts`, nowhere else. A host known from a
    structured field is replaced everywhere, led or not (D7). A
    protocol-relative `//` lead is **not** H1: `//<run>` needs three labels,
    so `x := 1 //cfg.dev/env/prod` is a comment and
    `//code.kvncloud.io/ns/repo` is a host, in every quoting, spacing and
    assignment context alike. `NON_HOST_TOKENS` is deleted. A percent
    escape (`%2F`) before a run is a delimiter, never part of its first
    label;
  - `HOST_TLDS`: the explicit frozenset of every ISO 3166-1 alpha-2 code and
    of the reserved or retired country codes `uk`, `eu`, `su` and `ac`,
    the generic TLDs listed in the module (`com`, `net`, `org`, `edu`,
    `gov`, `mil`, `int`, `info`, `biz`, `name`, `pro`, `dev`, `app`, `io`,
    `cloud`, `tech`, `site`, `online`, `xyz`, `co`, `me`, `tv`, `ai`,
    `ly`, `to`, `fm`, `gg`, `gl`, `ws`, `wiki`, `page`, `live`, `run`,
    `team`, `works`, `zone`, `network`, `systems`, `services`,
    `solutions`, `software`, `engineering`, `digital`, `agency`, `studio`,
    `host`, `hosting`, `domains`, `email`, `codes`, `tools`, `build`,
    `one`, `world`, `global`, `group`, `company`, `ltd`, `inc`, `llc`,
    `gmbh`) and the private-use suffixes (`internal`, `local`, `lan`,
    `intranet`, `home`, `corp`, `localdomain`, `test`, `example`,
    `invalid`, `localhost`), **minus** `EXTENSION_TLDS` = `ac`, `am`,
    `cc`, `cr`, `cu`, `gd`, `in`, `md`, `mk`, `ml`, `mm`, `pl`, `pm`,
    `pro`, `ps`, `py`, `rs`, `sc`, `sh`, `so`, `st`, `sv`, `tf` (0.20: the
    class is the source, build and binary file extensions a compiler or
    a linter cites as `<file>:<line>`, the one follow shape a file name
    shares with a host: `config.h.in:5`, `settings.local.py:10`,
    `kernel/foo.bar.cu:12:3`, `core.alu.sv:33` are files). A self-hosted
    forge on one of those twenty-three codes is learnt when led (H1) or
    structured (D7), not un-led (NG4-3);
  - **IPv4** (0.19, owner decision: it follows the host rule; 0.20): a
    dotted quad with token boundaries is an address **only when it is led**
    (a scheme `://`, `//` or `<local>@`: rows `g_ipv4_*_led_proto_rel_*`)
    **or followed** (`:<port digits>` or `/<segment>`), whatever its
    octets, and not in a **version context** (`_version_context`, by
    class: a path segment — a single `/` right before it, not `//`, so
    `/ojdbc8/19.3.0.0/ojdbc8-19.3.0.0.pom` and `/x/1.2.3.4/files` are
    versions and `1.2.3.4/24` is still an address; a comparator `==`,
    `>=`, `<=`, `~=`, `!=` before it with any spaces or tabs; the label
    `version` before it with any run of ` \t:=` separators, `Version:
    1.8.0.252`, `version = 1.8.0.252`; a `-` or `+` right after it, a
    pre-release or build tag). A led address is a host: replaced by the
    recorder (D7 source 3) with its namespace and repository read, and
    `unknown host` for the oracle when it is neither placeholder-class
    nor public. A followed address is judged and its path is **never
    read**: public (outside `IPV4_RESERVED`) it is refused, reason
    `public address` (`104.16.0.1:8080`, `104.16.0.1/kvnteam`); private,
    loopback or reserved it is written as it stands (`curl
    10.0.0.12:8080/metrics`, `10.1.2.3:8080/<ns>/<repo>`: NG4-2). A
    placeholder-class address (loopback, `0.0.0.0`, `255.255.255.255`, RFC
    5737) is skipped before any read. A **bare quad in prose is ordinary
    text**, version or address alike (`JDK 1.8.0.252`, `pkg = 1.2.3.4`,
    `resolver 1.1.1.1`): NG4-9. The 0.18 zero-octet exception is deleted;
  - **IPv6** (0.18, 0.19, 0.20): a bracketed literal `[<hex groups>]`, with an optional
    `%<zone>` or `%25<zone>` and an optional dotted IPv4 tail (two groups,
    read through the IPv4 reader and built from its canonical form, so
    `[::ffff:01.2.3.4]` is an address and never an exception),
    that parses as an IPv6 address; led (by a scheme, `<local>@` or `//`) it is a host, un-led and
    global with more than two colons (`xs[2020::]` and `xs[::2]` are slices)
    it is a `public address`; the loopback, the unspecified `::` and the
    documentation prefixes `2001:db8::/32` and `3fff::/20` are
    placeholder-class, and nothing is read after a placeholder-class
    literal (NG4-12), as after a placeholder IPv4; the namespace and
    repository after a led private or global literal are read (D7 source
    3) and the convenience layer rewrites the whole URL (D1b: a bracketed
    host is a text URL, 0.20), port dropped like any rewritten URL;
  - **placeholder-class hosts** (`is_placeholder_host`): `forge.example.com`,
    `example.com`/`.org`/`.net` and their subdomains, any `.example`,
    `.test`, `.invalid`, `localhost`, `127.0.0.0/8`, the unspecified and
    limited-broadcast addresses `0.0.0.0` and `255.255.255.255` (RFC 1122:
    a bind or a log line, never a machine; 0.20, exact addresses only,
    `0.1.2.3` is reserved and still a host when led), the RFC 5737
    networks (0.17: `203.0.113.9` in a URL is kept, as the posture table
    has always said), and for IPv6 the loopback, `::` and the
    documentation prefixes;
  - **public allowlist** (`is_public_host`, option A, extensible by owner
    decision): the registrable suffixes of `closure.PUBLIC_SUFFIXES` (named `PUBLIC_REFERENCE_HOSTS` before 0.17) — the
    18 of 0.15 plus `pythonhosted.org`, `cloudflare.com`, `jsdelivr.net`,
    `unpkg.com`, `renovatebot.com`, `mend.io` (round-10 Preference 1),
    `apache.org` (0.19: `repo.maven.apache.org`) and `nuget.org` (0.20:
    `api.nuget.org`), 26 suffixes — matched as the
    exact host or `.<suffix>`, trailing dot stripped, casefolded; a public
    forge host (`github.com`, `gitlab.com`, `githubusercontent.com` and
    subdomains) is **never** public here: a namespace on it may be the
    recorded person's, so it is a `host` value and becomes the
    placeholder;
  - **mailbox** (`mailboxes(text)`): `<local>@<host>` with `local` a
    run of `LOCAL_CHARS` holding a letter or a digit, its `mailto:` prefix
    dropped and its leading `._%+-$` ignored when judging the literals
    (`_git@forge.example.com`, `+git@…`, diff markers), and `host` a label
    run or an IPv4; it
    is a **literal** when the whole string is `git@<placeholder-class
    host>`, `noreply@forge.example.com`, `no-reply@forge.example.com`,
    `<class word>@users.noreply.forge.example.com` (the D1b noreply
    placeholders), or when `local` holds no `:` and `host` is a
    documentation domain of SP-NO-PERSONAL-DATA-GATE D1
    (`MAILBOX_DOC_DOMAIN_RE`, copied: exact `example.com|org|net`, suffix
    `.invalid|.test|.example|.localhost|.internal`, `localhost`) or a
    placeholder-class **address** (0.20: `root@127.0.0.1`, `deploy@0.0.0.0`,
    `admin@203.0.113.9` name no one, by the RFCs the placeholder class
    cites; `forge.example.com` is not such a host, NG4-5);
    everything else is `unknown mailbox`, including a credential
    (`local` with `:`, so `x-access-token:${GITHUB_TOKEN}@…` and the
    0.16 corruption `forge.example.com{GITHUB_TOKEN}@forge.example.com`
    are both refused when the convenience layer leaves them) and a
    personal mailbox on a subdomain of `example.com` (as the gate judges
    it).
  Every set is enumerated by a test that walks it: `HOST_TLDS` (every
  entry two to twelve letters, every `EXTENSION_TLDS` entry absent, every
  `REVERSE_DNS_HEADS` entry present as a TLD too), `IPV4_RESERVED`, the
  allowlist, the placeholder class, the 128 ASCII characters as token
  delimiters, `LOCAL_CHARS`
  (`tests/unit/test_forge_closure.py::test_host_rule_tld_lists_reverse_dns_heads_and_extension_codes_by_enumeration`,
  `::test_ipv4_rule_reserved_table_version_lead_and_led_addresses_by_enumeration`,
  `::test_mailbox_rule_literals_credentials_and_doc_domains_by_enumeration`,
  `::test_public_allowlist_and_placeholder_class_by_enumeration`). The
  ordinary corpus justifies the rule: every two-label code token of
  rounds 5–10 (`Xcode.app`, `config.dev`, `ssl.ca`, `stream.io`,
  `torch.net`, `os.path`, `self.config`, `np.array`, `file.py`,
  `README.md`, `svc.io`, `cfg.dev`, `render.io`, `app.io`, `fs.io`,
  `ret.io`, `spring.io`, `math.io`, `store.io`, `metrics.net`,
  `docs.rs`) is un-led and two-label, hence ordinary by construction, and
  every private host the verifiers planted (`git.zqcorp.io`,
  `mirror.zqcorp.net`, `code.kvncloud.io`, `git.kvnworks.net`,
  `gitlab.qwzcorp.internal`, `git.mvkother.io`) has three labels and a
  listed suffix, hence a host in every context (rows
  `code_*_comments_and_dotted_identifiers`, `code_macos_*`,
  `code_three_label_*`, `code_reverse_dns_*`, `r10_o14`–`r10_o20`,
  `r10_a_*`, `g_private_unknown_*`).
- D3 (rewritten 0.17). **The recorder refuses what the oracle finds, in a
  fixed order, naming a reason and a position, never a value.**
  `refuse_unclassified(fixture, denylist, known)` in
  `scripts/record_forge_fixture.py` judges, in this order, and raises
  `UnclassifiedValueError` on the first hit:
  1. every login-bearing value of every exchange is a class word or a
     `NON_PERSON_LOGINS` entry (`unclassified: <path>`, unchanged);
  2. for every string of `scanned_strings(fixture)` (exchanges first, then
     `args`, `kwargs`, `case`, `source` after its head, `result`; every
     key outside `CODE_KEYS` as a string named `{key <i>}`), in that
     order, and for each string in this order:
     - `generic class home_path at <path>` (`HOME_PATH_RE`, the one gate
       copy the recorder keeps);
     - `deny-list entry <n> at <path>` (`Denylist.hit`, literals kept,
       the entry's node forms included);
     - `residual <kind> <n> at <path>`: `closure.residual(text, known)`,
       the known values in kind order `login`, `host`, `segment`, `id`,
       `name`, `mailbox`, each as `token_pattern` over the text and over
       its decoded forms — four rounds of percent-decoding, HTML-entity
       decoding and string-escape decoding (`\uXXXX`, `\xHH` and `\/`,
       the JSON and C-family escapes a pasted payload carries: 0.20), every
       form casefolded, `%2F` a
       delimiter — and the account number of every user node id found
       embedded in a longer run (`node_id_numbers`: the legacy
       `MDQ6VXNl…` prefix anywhere in a base64 run, a `U_` run decoding
       to MessagePack `[0, n]`), the one 0.11 reader this oracle keeps
       because an embedded node id is a real accidental shape (a GraphQL
       error pasted in a comment); NFC, NFKC and IDNA A-labels are
       read since 0.28 (m), `Cf` removal and the `CONFUSABLES` table are
       **not** carried over (NG4-4);
     - `unknown host at <path>`: `closure.hosts(text)` finds a host
       (D8) that is neither a placeholder-class host nor public;
     - `public address at <path>`: a public IPv4 that is followed and not led, or an un-led global IPv6 literal (D8, 0.19);
     - `unknown mailbox at <path>`: `closure.mailboxes(text)` finds one
       that is not a literal (D8).
  The ordinals count within their kind, as at 0.11. A `CONSTANT_FIELDS`
  value (`forge`, `method`) is exempt from the closure oracle only: the generic class, the
  deny-list and the secret token still judge it. `source`'s
  head is `RECORDED_SOURCE_HEAD_RE`. The deny-list stays opaque
  (`<denylist: n entries>`, `Needles` → `Known` reprs as a count, a
  failing check under `pytest -l` prints no entry).
  **The oracle is independent by construction and by test.**
  `src/repoach/forge/closure.py` imports `re`, `ipaddress`, `base64`,
  `html`, `urllib.parse` and `dataclasses` only — never
  `repoach.forge.recording`, never the scripts — and defines its own
  `token_pattern`, label-run reader, mailbox reader, IPv4 reader and
  decoders (since 0.28 (o) the token pattern and the decoders live in
  `repoach.core.text_forms`, standard library only, which it imports).
  `recording.py` imports `closure` (for D7 source 3 and for
  the placeholder and public predicates the convenience layer must agree
  with), the reverse never holds.
  `tests/unit/test_forge_closure.py::test_the_oracle_shares_no_code_object_with_the_redactor`
  imports both modules and asserts: no `re.Pattern`, function, class or
  frozenset object reachable from `closure.__dict__` is the same object
  (`is`) as one reachable from `recording.__dict__` or from either
  script's namespace; `closure` has no attribute whose `__module__` is
  `repoach.forge.recording`; `ast`-walking `closure.py` finds no `import`
  of `recording`, `record_forge_fixture` or `redact_forge_fixtures`; and
  no pattern source string of `closure` equals a pattern source string of
  `recording` (so a copy-paste is caught too). The oracle shares three
  readers' **outputs** with the pipeline, never their code: it receives
  `Known` (values and kinds) as data; which segment is a namespace
  (`path_identity`), which string encodes which account (`user_id_key`)
  and which keys hold a login (`login_values`) stay in `recording.py` and
  feed `K` (D7). A defect there is a missing value, not a blind position;
  a defect in the oracle's own readers is what AC3's mutation run must
  find.
  **The secret gate.** `record()` keeps `find_secrets` for the forge
  token shapes of `SECRET_VALUE_PATTERNS` (`glpat-`, `glrt-`, `ghp_`,
  `github_pat_` and the GitLab runner token) and no longer counts its
  mailbox pattern: `find_secret_tokens_and_keys` in `recording.py` iterates
  `SECRET_TOKEN_PATTERNS`, the tuple without the mailbox entry (measured
  2026-11-22: 79 acceptance rows holding `git@forge.example.com:…`,
  `noreply@forge.example.com`, `author@users.noreply.forge.example.com`
  or `support@example.com` were refused by it as "secret-shaped"; a
  mailbox is the oracle's to judge, rule D8). A realistic token still
  refuses (`secret-shaped value at <path>`, live and offline since 0.28 (j); earlier `refusing to write a fixture carrying <n> secret-shaped
  value(s)`, row `r10_p21b_gh_api_realistic_ghp_token_refused`).
  **Accepted refusals** (the pipeline knowingly leaves the value to the
  oracle; each one a corpus row): a deny-list entry anywhere; a known
  value in an encoded or lookalike form the replacer does not decode
  (`%6a%64…`, `&#x…;`, `\u…`); a known value as a key outside
  `CODE_KEYS`; a mention-only login's bare word (D2); an embedded node id
  with an alphanumeric prefix or suffix; a personal mailbox, which the
  replacer turns into `<class word>@forge.example.com` and the oracle
  refuses as `unknown mailbox` (rows `email_dropped_key_mailbox_in_prose_refused`,
  `email_personal_on_private_known_host_refused`); a 3-character login or
  segment of the recorded project (`NeedleError`).
- D9 (0.17). **One project-id rule.** A token `projects/<n>` with `n` of
  at least five digits, in any string (`_PROJECT_ID_RE`, token-bounded:
  argv, `args`, `kwargs`, `stdin`, `stderr`, raw and JSON stdout,
  `result`, prose, a `glab api` line balanced or not, an
  `api/v<N>/projects/<n>` path, a web `projects/<n>/merge_requests/42`
  path) and the `id` of every repository object name a project; each is
  an `id` value of `K` (D7) and is remapped to `2001..2999`
  (`UserIdMap.for_projects`, D1c) in every position, the convenience
  layer never turning the number into `project` (`path_identity` treats
  `projects/<digits>` as an id segment). `synthetic_project_ids` declares
  the `id` of a repository object only: a synthetic number standing in
  text has four digits and is no project id. Four digits and fewer are never ids (`projects/2026/q1.md`,
  `/projects/2025/architecture.md`, `glab api /projects/42/issues`,
  `gitlab.example.com/api/v4/projects/1234/…` stay byte-identical; a
  self-hosted project numbered below 10 000 is the named residual,
  NG4-6). There is no kept-host exception and no `glab api` grammar.
  Pinned by rows `api_*`, `r10_c_glab_api_*`, `r10_i1_d4_*`, `r10_p15`–
  `r10_p20`, `r10_o10`, `r10_o13`, `r10_o36`, `r10_o37`, `reg_url_glab_api_*`,
  `reg_url_api_v*` and by
  `tests/unit/test_forge_recording_redaction_urls.py::test_project_ids_are_five_digit_projects_tokens_in_every_position_by_construction`
  (four digits, five digits, every position, the year paths of 2020–2030).
- D1. **Personal keys are dropped by name, `name` by context, `id` kept
  as a key** — unchanged from 0.16 (`PERSONAL_KEY_RE`, `redact_payload`,
  `RECORDED_FIELDS` with `commits`/`messageHeadline`/`messageBody`, a
  user object's `name` and URL keys dropped, a check run's `name` kept,
  F1b/F1c). 0.17 adds only that a dropped `name`, `email`, `public_email`
  or `commit_email` value is read into `K` before it is dropped (D7).
- D1b (demoted 0.17). **Convenience placeholders, shape kept.** What
  stays, unchanged in behaviour and pinned by the corpus rows that
  already passed at 0.16: `redact_url` on `URL_KEYS` values and on text
  URLs of `URL_SCHEMES` (`http`, `https`, `ssh`, `git`, `ftp`, `ftps`):
  host → `forge.example.com`, namespace → `org`, repository → `project`
  (`.git` kept), the GitHub route allowlist (`_GITHUB_ROUTES`) and the
  GitLab `/-/` rule for what follows (`/pull/12` kept, `/wiki/Home`
  dropped; 0.21: everything before `/-/` is an identity — one segment the
  namespace, two or more the namespace and the repository, after an owner
  root such as `groups/` or `users/` every segment up to it the
  namespace — written `org/-/<route>`; 0.22: the grammars are one table —
  a reserved route word is never an identity and keeps its path as it
  stands, the Web IDE's `-/ide/project/<ns>/<repo>/edit/…` and the
  owner-root slots `users/<u>/repos/<r>`, `projects/<KEY>/repos/<r>`,
  `orgs/<o>/teams/<t>` are read, an npm tarball `<pkg>/-/<pkg>-<v>.tgz`
  is kept whole; 0.23: the `@<scope>` of GitLab's npm registry is
  written `@org` on the instance, project and group endpoints (0.24:
  withdrawn, the scope is written as it stands unless it is a known
  value), the roots
  are matched in any case, and a remote — not a URL path — reads
  `<ns>/…/<repo>` whatever its first word), query dropped, fragment dropped unless a comment anchor
  (`FRAGMENT_ANCHOR_RE`); the SCP normaliser (`<user>@<host>:<path>` read
  as `ssh://`, written `git@forge.example.com:org/project`, a
  line-leading `+`/`-`/space diff marker allowed); userinfo never kept,
  the whole URL replaced when it has one — and, 0.17, the userinfo class
  extended by `$`, `{` and `}` so `https://x-access-token:${GITHUB_TOKEN}@github.com/o/r.git`
  becomes `https://forge.example.com/org/project.git` instead of the
  corrupted `https://forge.example.com{GITHUB_TOKEN}@forge.example.com/…`
  (R10-D2; rows `g_*_https_var_userinfo`, `r10_rg_ci_*`, `r10_ci_insteadof_*`);
  the kept hosts (placeholder-class and public, D8, scheme and host
  lowercased, userinfo stripped, path and query still subject to D7);
  the trailing-punctuation and Markdown-delimiter rules of 0.13–0.16
  (`_URL_TRIM_TAIL`, `_split_url_tail`, `_strip_balanced_tail`); the
  noreply rules (`<id>+<login>@users.noreply.<host>` →
  `author@users.noreply.forge.example.com` / `bot@…`, system noreply and
  `actions@github.com` → `noreply@forge.example.com`); a repository
  object's `name`/`path` → `project`, `description` dropped. What is
  gone: the protocol-relative grammar — a `//host/path` is no longer
  rewritten by shape in any context; its host, namespace and repository
  are replaced as known values (D7) and its path is kept
  (`<script src="//forge.example.com/org/project/app.js">`, rows
  `r10_a_proto_rel_*`, `reg_r10_protocol_relative_*`); the `glab api`
  tokeniser (D9); `unredacted_host` (D3 judges hosts); the mailbox and
  IPv4 generic classes (D8). Nothing in this decision is a safety claim:
  a row of the corpus that names a convenience output pins that output,
  and D7 clears what the convenience layer misses.
- D1c. **User and repository ids are synthetic and declared** —
  unchanged from 0.9/0.10 (`UserIdMap`, `1001..1999`, `2001..2999`,
  `synthetic_user_ids`, `synthetic_project_ids`, `trusted_declaration`,
  the sequence over a hash, keyed by `(forge, number)`, one map per
  recording and one per corpus offline). 0.17 changes one thing: a known
  id standing in free text (a branch `fix/user-<id>`, a GraphQL error
  citing a node id, `SP-<id>`, `project <id> was archived`) is replaced
  by its synthetic form (`fix/user-1001`, `U_1001`, `SP-1001`, `project
  2001`) instead of refused (rows `reg_branch_with_*_id`,
  `reg_node_*_in_url_path`, `reg_ci_log_graphql_*`,
  `reg_invented_sp_uid_literal_refused`, `uid_*`, `pid_*`); the 0.9
  refusal survives only for an embedded form (D3).
- D2. **Logins are classified at record time** — unchanged from 0.16:
  `build_roles` precedence (the configured bot, the `is_maintainer`
  login, the change request's author — so a Dependabot pull request
  recorded with its author names `dependabot[bot]` `author` and
  `@dependabot` `@author`, row `r10_o28` — then `author-<n>`, `bot-<n>`,
  `service`), `NON_PERSON_LOGINS`, `MENTION_RE` as a finder of unknown
  handles (a mention-only login replaced in its `@` form only, its bare
  word refused; 0.20: a mention-only handle shorter than
  `NEEDLE_MIN_LENGTH` is replaced in its `@` form and is no value, so
  `cc @bob` never refuses the recording), the language keywords after `@`
  (0.20, `LANGUAGE_AT_WORDS`, casefolded: `PYTHON_DECORATORS`, the
  completed `CSS_AT_RULES` of the CSS, PostCSS, Sass, Less and Tailwind
  specifications, `DOC_TAGS` — JSDoc, TSDoc, Javadoc, PHPDoc block tags
  and Doxygen commands — and `LANGUAGE_ANNOTATIONS` — Java, Kotlin, Swift
  and Dart with their standard libraries; a framework's annotation such
  as `@Autowired` or `@Test` is not a language word and gets a class
  word, the documented residual of the finder), the userinfo characters
  `:${}` blocking a mention before `@` like a letter does
  (`${TOKEN}@host` is a credential, 0.20), scoped packages, `[bot]` stems
  (`bot_mention_stem`, `bot_stem`), the common-word login replaced
  everywhere, `CLI_PLACEHOLDER_RE` literals (`:owner`, `:repo`, `:id`,
  `/dev/null`, `SPEC_IDS`, the non-person logins, `docs.github.com`,
  `docs.gitlab.com`). The token boundary is D7's.
- D4 (rewritten 0.17). **The offline transform is the live pipeline minus
  the forge.** `redact_fixture(data, ids=None, *, forge, projects=None,
  remote="", denylist=()) -> dict` in `scripts/redact_forge_fixtures.py`
  builds `K` with `known_values` from the fixture's own structured
  fields (its exchanges, `args`, `kwargs`, `bot_username`), the `remote`
  it is given (the CLI passes none; the acceptance test passes the row's)
  and the `denylist`, runs the same `redact_payload`, convenience
  redaction, `replace_known`, id synthesis and `legacy_roles`
  classification, and judges the result with the same
  `refuse_unclassified` (`ResidualValueError`, `<reason> at
  <file>:<path>` from `run()`, exit 2, nothing written, the whole corpus
  computed before any file is written). Parity, pinned by the acceptance
  test's offline leg: for every written row, `redact_fixture(live
  fixture)` is the live fixture (a fixed point); for every row whose raw
  text holds no value only the live recorder learns (every login under a
  `login` or `username` key, including the logins of `assignees` and
  `mergedBy` that the redaction drops, and their `[bot]` stems; each word
  of a name; a mailbox, its local part and its host; every `id` with its
  node forms, a repository's included; the author), the raw text put back
  into the live fixture's structured frame transforms to exactly the live
  fixture; for every refused row of that kind, the raw recording is
  refused with the same reason prefix. 0.18: the offline transform also
  gives the logins under dropped keys a class word, as `raw_logins` does
  live (`legacy_roles(data, also=raw_logins(exchanges))`: `args` and `kwargs` keep the keys the redaction drops, so `legacy_roles` walks `kwargs` itself, and a login in the members of `args`, which are never renamed, is refused; a committed fixture has
  no such key left, so the counterpart concerns a raw recording only). `--check` and the 0.9
  reproduction stand (C2: the committed fixtures are a fixed point and
  the rebuild from `7fd31af` is byte-identical).
- D5 (0.8) and D6 (0.9) — unchanged: the placeholders derived from a
  real remote in the tests, the deny-list test's file route, the CI
  secret wiring, the posture page (`docs/security_posture.md`, eleventh
  commit at 0.17, stating D7, D8, D9 and the deletion list).

## What 0.17 removes or demotes

The implementer deletes these from `src/repoach/forge/recording.py`
unless marked *demote*, with their tests, and names each deletion in the
commit that makes it (one commit per class):

| Class | Symbols | Why |
|---|---|---|
| protocol-relative grammar | `_PROTO_REL_LEAD_RE`, `_PROTO_REL_BODY`, `_PROTO_REL_IN_TEXT_RE`, `_PROTO_REL_WHOLE_RE`, `_redact_proto_rel`, `_unredacted_proto_rel`, `_is_slash_led`, `_TEXT_VALUE_LEAVES`, `is_structured_json_path`, `_JSON_VALUE_OPENER_CLASS`, `_QUOTE_CLASS`, `_HSPACE_CLASS` | R10-D1: the lead grammar is the leak; D7 replaces known values in every context |
| `glab api` tokeniser | `_GLAB_API_CMD_RE`, `_GLAB_API_FALLBACK_ID_RE`, `_GLAB_API_VALUE_FLAGS`, `_GLAB_API_ARG_PROJECT_ID_RE`, `_is_glab_api_argv`, `_glab_api_endpoint`, `_glab_api_text_id_spans`, `_API_PROJECT_ID_RE`, `_API_VERSION_RE`'s role in ids, `_api_project_id_spans`, `_kept_url_spans`, `_is_real_api_project_id`, `shlex` | R10 WF5, Preference 2: one rule, D9 (`_PROJECT_ID_RE`) |
| host reader | `locations`, `Location`, `remote_location` (*demote*: a parser of the `origin` remote only, D7 source 1), `_HOST_TOKEN_RE`, `_AFTER_HOST_DELIMITERS`, `_AFTER_HOST_CHAR`, `_AFTER_HOST_NOSLASH`, `_AFTER_HOST_SEG`, `_AFTER_HOST_RE`, `_URL_USERINFO_BEFORE_RE`, `_USERINFO_AHEAD_RE`, `_USER_BEFORE_RE`, `_has_user_before`, `_IPV4_AFTER_BLOCK_CLASS`, `_IPV4_LED_HOST_RE`, `_is_ipv4_host`, `_raw_url_host` | superseded by `closure.hosts` (D8), the one reader for `K` source 3 and for the oracle |
| needle builder | `needles`, `Needles`, `NEEDLE_KINDS`, `is_public_forge_host` (*demote*: used by D7 source 1), `PUBLIC_FORGE_DOMAINS` (*keep*) | renamed and rebuilt as `known_values` / `Known` (D7) |
| oracle forms | `oracle_forms`, `_plain`, `_decoded_once`, `CONFUSABLES`, `_JSON_U_ESCAPE_RE`, `_DECODE_ROUNDS`, `residual`, `embedded_id_numbers`, `_NEW_NODE_IN_TEXT_RE`, `_LEGACY_NODE_IN_TEXT_RE`, `_LEGACY_USER_NODE_PREFIX_RE`, `_legacy_node_number`, `_NODE_SUFFIX_MAX`, `_LEGACY_NODE_MAX` | re-implemented in `closure.py` (decoders, `node_id_numbers`, `residual`) with NFC/NFKC and A-labels since 0.28 (m), without `Cf`/confusables (NG4-4) |
| refusal helpers | `unredacted_host`, `_SYSTEM_NOREPLY_RE` (*demote*: convenience) | D3 judges hosts through the oracle |
| recorder script | `IPV4_RE`, `IPV4_RESERVED`, `IPV4_VERSION_BEFORE_RE`, `IPV4_VERSION_AFTER`, `_public_ipv4`, `MAILBOX_RE`, `MAILBOX_DOC_DOMAIN_RE`, `_SCP_AFTER_MAILBOX_RE`, `_personal_mailbox`, `URL_USERINFO_RE`, the `mailbox` and `public_ipv4` branches of `generic_class`; `find_secrets`'s use in `record()` | moved to `closure.py` as `IPV4_RESERVED`, `is_doc_mailbox_host` and the mailbox rule (D8); `find_secret_tokens_and_keys` (D3) |
| kept-host exceptions | the kept-URL span exemption and the `< 4 digits` rule of project ids | D9: one threshold, five digits |
| character-class helper | `_char_class` (*demote*: a helper, no longer a claim) | 0.16 WF3 |

Demoted to convenience, kept: `redact_url`, `redact_urls_in_text`,
`redact_urls_in_value`, `_URL_IN_TEXT_RE`, `_SCP_IN_TEXT_RE`,
`_split_url_tail`, `_strip_balanced_tail`, `_normalize_kept_url`,
`_NOREPLY_MAILBOX_RE`, `_SYSTEM_NOREPLY_RE`, `_GITHUB_ROUTES`,
`path_identity` (also a `K` reader), `_RFC3986_*` and
`_URL_USERINFO_PREFIX` (extended by `${}`), `MENTION_RE`, `mentions`,
`bot_mention_stem`, `bot_stem`, `classify_text`, `classify_logins`,
`CLI_PLACEHOLDER_RE`, `PUBLIC_REFERENCE_HOSTS` (now read through
`closure.is_public_host`), `_EXAMPLE_HOST_RE` (now
`closure.is_placeholder_host`). Tests retired with their subject, each
named in the deleting commit:
`test_hosts_are_found_without_the_redactors_regexes`,
`test_locations_uses_positive_host_rule_and_scheme_led_ipv4`,
`test_protocol_relative_urls_require_positive_url_context_and_leave_code_comments_intact`,
`test_protocol_relative_body_context_and_value_rules_by_construction`,
`test_glab_api_shlex_parsing_quoted_flags_argv_and_unbalanced_fallback`,
`test_glab_api_command_recognition_flag_table_and_span_rules_by_construction`,
`test_api_project_ids_skip_doc_examples_and_cover_all_positions`,
`test_api_project_ids_ignore_year_paths_and_support_api_versions`,
`test_web_projects_identity_distinguishes_numeric_ids_from_names_by_construction`,
`test_the_oracle_judges_encoded_and_lookalike_forms` (its confusable
half), `test_residual_needles_are_seen_in_every_generated_form` (rewritten
over `closure.residual`), `test_segments_come_from_the_recorded_project_and_any_private_host_it_cannot_tell`
(rewritten over `known_values`), `test_round8_guard_invariants_kill_surviving_mutants`
(the `unredacted_host` assertions), `test_case_insensitive_patterns_are_flagged`
(extended to `closure.py`). Every other test of
`tests/unit/test_forge_recording_redaction.py` stays green unchanged or
with its expected text updated to a corpus row's, never loosened.

## End state

`scripts/record_forge_fixture.py` run against a real pull request writes
a fixture in which every known private value of the recording (D7) has
been replaced by its class token in every string, every `login`/
`username` is a class word or a non-person login, no personal key exists,
every user and repository id is a declared synthetic number, every URL
and remote the convenience layer recognises carries the placeholder host,
namespace and repository with its shape kept, and no string holds a host
that is neither a placeholder nor public, nor a public address, nor a
mailbox that is neither a placeholder nor a documentation literal, each
read in its encoded forms (percent, entity and `\uXXXX`, four rounds) as
well as written (0.18; at 0.17 only a known value was; 0.20: the
string-escape layer `\uXXXX`, `\xHH`, `\/` included), and in which the
oracle raised on nothing, a recording nested past the readers was refused
(`nesting too deep`, 0.21) rather than crashed on, and ordinary text — a
version, a diagnostic, a documentation tag, a mailbox on a placeholder
address, a path after a placeholder host, a lone page segment — is
byte-identical; or it exits 2 naming the reason and the position (D3). A
third party's private host cited bare in prose, two-label hosts un-led, a
private address bare or followed, a public IPv4 address cited bare or as a
path segment, an IPv6 address bare or un-led, a lone path segment after a
host, a path after a placeholder-class host, a mention of a
non-participant whose login is a language word, an identity after a
reserved route word, a third party's npm scope on a registry host
that is not a GitLab instance and an API path cited in prose are the named residuals (NG4-2, NG4-3,
NG4-8, NG4-9, NG4-10, NG4-11, NG4-12, NG4-13, NG4-14, NG4-15, NG4-16, NG4-17, NG4-18, NG4-19). The offline transform
does the same with the same functions (D4). The acceptance corpus is
green live and offline, the class sweep (AC8) finds no leak outside the
residuals and no change of ordinary text outside the documented
rewrites, the oracle is independent by test, and a mutation
run on `closure.py` leaves no non-equivalent survivor.

## Easy solution rejected

(0.17) Another round of shape fixes: rejected by the owner after ten —
each round fixed the shapes found and the next round found new ones, and
round 10 regressed round 9's. A TLD list alone for host shape: rejected
by the ordinary corpus — `config.dev`, `stream.io`, `ssl.ca`, `file.py`,
`README.md`, `run.sh` all end in a real TLD, so a two-label rule refuses
ordinary code; the rule needs a lead or a follow and the third label (D8, 0.18). Requiring
a scheme or `@` for every host: rejected by round 10 — `const CDN =
'//code.kvncloud.io/…'` and YAML `cdn: //…` have neither. Refusing every
`//host` lead as a URL: rejected — Go, JS, TS, C and Java comments
(`x := 1 //cfg.dev/env/prod`) are ordinary text (rows `r10_o14`–`r10_o20`).
The earlier rejections (0.6–0.16: hand rewrites, dropping `login`,
`sed`, dropping URL keys, dropping or hashing ids, magnitude thresholds)
stand.

## Hard part

(0.17) The same string is a host in one text and an identifier in
another, and no grammar of the surrounding text decides it reliably
(ten rounds measured that). What decides it is what the recording knows:
a value seen in a structured field is private wherever it reappears, so
it is replaced as a token everywhere; what remains for the oracle is only
the host-shaped, address-shaped and mailbox-shaped tokens the recording
never saw structurally, and for those the rule is one list and one
lead, enumerable and refusing by default. The second hard part is to keep
the convenience layer from undoing the guarantee: it runs first, D7 runs
after it, and the oracle judges last with code it shares with neither.
The earlier hard parts (stable class words, `name` by context, synthetic
ids declared) stand.

## Goals

- G1–G5: as at 0.16 (keys dropped by name and context, ids synthetic and declared, URL shape kept, logins classified with a stable mapping, the recorder refuses what it cannot classify, no real-remote string in the tests, the fixtures a fixed point).
- G6 (0.17): fail-closed — no private value of a recording can reach a fixture through an unrecognised shape; what the pipeline does not recognise, the oracle refuses by a rule stated by construction (D3, D7, D8), and the acceptance corpus holds the whole behaviour (AC1).

## Non-Goals

- NG1 (0.6): re-recording the existing fixtures live; they are transformed offline (D4).
- NG2: the generic lint (SP-NO-PERSONAL-DATA-GATE); this spec copies two things from it, `HOME_PATH_RE` and the documentation-domain list of mailboxes, and does not run the gate.
- NG3: redacting secrets (F2 and the forge-token gate of D3 do it already).
- NG4 (rewritten 0.17): accepted residuals under the **accidental-leak** threat model, each one a corpus row or a documented absence:
  1. A login the recording never learns — cited only as a bare word, under no login key and with no `@`. The maintainer's own accounts are in the deny-list; anyone else's is trimmed (`--trim`) or another change request is recorded. Rows `r10_p03_pip_index_token_private_registry` (a third party's `qwzpayments` with `remote=""`, written; its sibling `r10_p03b` with the remote known, replaced). (0.19) Key shapes the recorder does not read a login from are unreached the same way: a `user` object with a `name` only (no `login`, no mailbox), the keys `LOGIN`, `user_login` and `author_login`, and a login under a `login` key inside a JSON string of a text position (`{"assignee": {"login": "x"}}` in a body) (rows `v18_name_only_user_NG4_1`, `v18_login_upper_key_NG4_1`); no forge payload carries them. (0.20) The bare word of a mention-only handle shorter than `NEEDLE_MIN_LENGTH` (`cc @bob, as bob said`: `@bob` is replaced, `bob` is written) is unreached the same way, too short to be a token (row `v20_short_handle_at_form_replaced_bare_word_kept`; named test `test_a_short_mention_only_handle_is_replaced_in_its_at_form_and_never_refuses`).
  2. A **bare or followed** private, loopback or reserved IPv4 address, wherever it stands (`ssh: connect to host 10.20.30.40 port 22`, `curl 10.0.0.12:8080/metrics`, `10.1.2.3/<ns>/<repo>`): ordinary text, written as it stands, its path never read (rows `g_ipv4_private_bare_prose_written`, `v17_private_ipv4_path_followed_NG4_2`, `v18_followed_private_ipv4_port_path_NG4_2`, `v20_followed_private_ipv4_*`; 0.20, the orchestrator's correction of the 0.19 rule). A led one is a host: replaced, its namespace and repository read (row `v20_led_private_ipv4_reads_namespace`). The IPv6 counterpart is NG4-10.
  3. A **two-label** host that stands only un-led or protocol-relative and in no structured field (`zqcorp.io/ns/repo` in prose, `//zqcorp.io/…`): indistinguishable from a code token by construction (D8 H2 needs three labels), written as is (row `code_two_label_apex_host_schemeless_prose_residual`); the same host scheme-led, `@`-led or in any `URL_KEYS` value or the remote is a known value and is replaced everywhere (row `code_two_label_apex_host_scheme_led`). Likewise a host whose TLD is in `EXTENSION_TLDS`, un-led.
  4. Adversarial evasion forms (0.12, unchanged in scope; the 0.11 confusable and invisible-character pass is dropped from the oracle): Unicode confusables and invisible characters (a fullwidth solidus, a zero-width split), Markdown-split or escaped values, non-node-id base64, percent, entity or string escapes beyond four decoding rounds. A finding of these forms is NG4, not a defect. (0.20) The JSON escape `\/` and the hex escape `\xHH` are **not** of this class: they are a decoded layer like `\uXXXX`, so `http:\/\/<host>\/<ns>` is replaced or refused (row `v20_escaped_slash_*`; named test `test_json_and_hex_string_escapes_are_a_decoded_layer`).
  5. A mailbox the convenience layer turns into `<class word>@forge.example.com` is refused, not written (D3 accepted refusals): the author of a recording that quotes a personal mailbox trims it.
  6. A project id of fewer than five digits cited in text is written as is (D9; `projects/1234` on a self-hosted instance with fewer than 10 000 projects); under an `id` key it is synthetic whatever its size (D1c).
  7. A name word shorter than `NEEDLE_MIN_LENGTH` (`Jo`, `Li`) is not a value (D7).
  8. (0.18, owner decision D1) A third party's private host cited **bare in prose** — a dotted name with no scheme, no `<local>@`, no `//` before it and no `/<segment>` or `:<port>` after it — is ordinary text, whatever its last label, and is written as is (`Host mirror.zqcorp.net is down`, row `code_three_label_private_host_schemeless_no_path`, test `test_a_bare_dotted_host_in_prose_is_the_documented_residual`); led or followed it is a host and is refused or replaced, and a host known from a structured field is replaced wherever it stands. The price of not corrupting `response.data.id` and `self.logger.info`.
  9. (0.19, owner decision; 0.20) A public IPv4 address cited **bare, wherever it stands** — prose, a JSON or YAML value (`{"host": "104.16.0.1"}`), a list — or standing as a **path segment** of a URL (`ipinfo.io/104.16.0.1/json`: a single `/` before a quad is a version context, D8) is ordinary text, whatever its octets, and is written as is: it cannot be told from a version (`1.8.0.252`, `ASA 9.12.4.1`, `pkg = 1.2.3.4`, `/ojdbc8/19.3.0.0/`) by its digits. Led by a scheme, `<local>@` or `//`, or followed by `:<port>` or `/<segment>`, it is a host (`104.16.0.1:8080` and `104.16.0.1/kvnteam` are refused). Rows `g_ipv4_public_bare_prose_written_NG4_9`, `v18_bare_public_ipv4_in_prose_NG4_9`, `v20_public_ipv4_as_path_segment_NG4_9`; named tests `test_a_bare_dotted_quad_in_prose_is_ordinary_text_whatever_its_octets`, `test_a_quad_after_a_single_slash_is_a_version_and_a_comparator_allows_spaces`.
  10. (0.19) An **unbracketed** IPv6 address (`ping 2a00:1450:4001:80b::200e`) and a bracketed literal that has a path but no lead (`see [fd00::1]/ns/repo`, `[fd00::1]:8080/ns/repo`) are ordinary text, as a bare IPv4 address is (NG4-2, NG4-9): the address is written and the namespace and repository after an un-led literal are not read; a bracketed global literal alone is a `public address`, and a led one is a host. Rows `v18_v04_unbracketed_global_unled`, `v18_v13_ipv6_unled_ula_path_NG4_10`; named test `test_a_bare_or_un_led_ipv6_address_is_the_documented_residual`.
  11. (0.20, decided under the owner's goal; 0.21: the rule applies to every host — the recorded instance, a public forge, a third party's — this line said "a third-party host") A **lone path segment** after a host in a non-URL lead (`//code.kvncloud.io/kvnteam`, `git@host:kvnteam`) is a page, not an identity, and is written; a text path names someone only with both a namespace and a repository or through an API root (D7 source 3). The price of not learning `docs`, `health`, `metrics` or `explore` as a namespace and rewriting that word everywhere. Rows `v20_lone_segment_*`; named test `test_a_lone_path_segment_after_a_host_is_a_page_not_a_namespace`.
  12. (0.20, decided under the owner's goal) A third party's namespace and repository after a **placeholder-class or public host** (`http://localhost/<ns>/<repo>`, `http://[2001:db8::1]/<ns>/<repo>`, `//www.example.com/<ns>/<repo>`) are not read: the host names no one, and the recorded project's own namespace and repository are known values replaced wherever they stand. The price of not learning `api` and `users` from `http://localhost:3000/api/users`. Rows `v17_ipv6_doc_url_path_NG4_12`, `v20_ipv6_doc_upper_padded_path_NG4_12`, `v20_localhost_api_path_not_read`; named test `test_nothing_is_read_after_a_placeholder_class_host`.
  13. (0.21, decided under the owner's goal) A **mention of a non-participant whose login is a language word** — one of the 425 `LANGUAGE_AT_WORDS` of D2 (`cc @test please review`, `ping @main`, `fix: @link reported this`) — is written in its `@` form: the finder cannot tell the handle from the word by construction, and narrowing the skip set to a syntactic context would rewrite ordinary prose about doc tags and pasted code (`cc @param please`, `completion: @escaping`) and would not close a line-leading mention. A participant's login equal to a language word is a known value, replaced wherever it stands and refused when it survives. Rows `v21_language_word_mention_only_NG4_13`, `v21_language_word_mention_only_in_title_NG4_13`, `v21_language_word_participant_login_replaced*`; named test `test_a_mention_only_handle_equal_to_a_language_word_is_the_documented_residual`; sweep `language_word_cells` (849 cells).
  14. (0.22, decided under the owner's goal and the owner's list) An **identity that follows a reserved route word** is not read: GitLab's legacy `s/<user>` redirect and its admin area (`admin/users/<u>`, `admin/groups/<g>`, `admin/projects/<ns>/<r>`), Bitbucket's `snippets/<ws>/<id>`, a segment after `.well-known`. A reserved word names no one, so the path led by one is written as it stands (`uploads/-/system/…`, `help/user/profile`); the price is the name an instance's own pages carry after one, which a reviewer pastes seldom and which the generic reading replaced at 0.21 while corrupting the word before it (`uploads` → `org`). Row `v22_gitlab_s_redirect_identity_after_a_reserved_word_NG4_14` (live, the identity after `s/` written on the instance; 0.23 — this item cited the ordinary rows `v22_*_reserved_word_*`, which plant no identity after the word); named test `test_a_reserved_route_word_is_never_an_identity` (the five grammars asserted); sweep `RESERVED_WORDS` (every forge's words in two shapes). The rule is a URL path's: the recorded remote and an argv API path read `<ns>/…/<repo>` by construction (0.23 (a), 0.24 (a) and (b)).
  15. (0.23, decided under the owner's goal; 0.24: every registry, the GitLab instance included) An **npm scope read from a URL** (`https://npm.<corp>/@<scope>/<pkg>/-/<pkg>-<v>.tgz`, a Nexus or Artifactory proxy, GitLab's own `api/vN/…/packages/npm/@<scope>/…` on the instance, project and group endpoints, and the company-scope case `npm.<corp>/@<corp>/…`) is never learnt and is written as it stands, the host replaced; a scope equal to a known namespace (the remote's) is replaced as that value. A scope is as often a forwarded or proxied public one (`@babel`, `@types`, which GitLab's package forwarding brings to its own endpoints, whose project and group forms impose no scope naming) as a corporate one, and reading it as a namespace corrupts every yarn.lock line and every import of the fixture's code; the price is a third party's or the company's own scope kept in a URL and beside it. Rows `v23_scoped_tarball_on_a_private_registry_keeps_its_scope_NG4_15`, the five `v23_gitlab_npm_scope_*_is_ordinary_text_NG4_15`, `v24_company_scope_on_its_own_registry_is_ordinary_text_NG4_15` (and the controls `v23_scoped_tarball_on_a_nexus_proxy_keeps_its_scope`, `v24_forwarded_types_scope_next_to_a_gitlab_npm_url_stays_in_code`, `v24_forwarded_babel_scope_on_a_gitlab_project_endpoint_stays_in_code`, `v24_gitlab_npm_scope_equal_to_the_remote_namespace_is_replaced`); named test `test_an_npm_scope_is_never_learnt_on_any_registry` (the ordinary shapes asserted).
  16. (0.27, the owner's decision of 2026-11-24, structure versus prose) An **API path cited in prose** — `[/][api/v<N>/]repos/<o>/<r>/<REST word>…` in a body, a merge request description, a code block, a review comment's `path`/`new_path`/`old_path`, a title, a commit message, a GitLab change's `diff`, a raw (non-JSON) stdout, or a channel the call declares prose (an argv `body=`/`path=`/`title=` field, the argument of `--body`/`--title`/`--message`/`--description`, a stdin declared by `--body-file -` or `-F body=@-`, a positional argument the method's signature names `body`; 0.28) — names no one and is written as it stands; the same path in the argv, stdin, stderr, a JSON stdout field or the method's arguments is read (D7, `PROVENANCE` row `structured`), whatever words follow it (0.28: the 0.27 cited-file sentence rule is withdrawn). Reading prose cost 74 corrupted ordinary directory cells at 0.26; the price is another repository named through the GitHub API in a comment, which SP-NO-PERSONAL-DATA-GATE and its optional NER oracle cover later. Rows `v27_body_led_by_a_github_api_path_is_prose_NG4_16`, `v27_json_string_in_a_body_is_prose_NG4_16`, `v27_review_path_field_api_path_is_prose_NG4_16`, `v27_reserved_owner_api_path_in_a_body_is_prose_NG4_16`, `v27_code_block_api_path_is_prose_NG4_16`, `v27_gitlab_body_api_path_is_prose_NG4_16`, `v27_raw_stdout_led_by_an_api_path_is_prose_NG4_16`; named test `test_an_api_path_cited_in_prose_is_the_named_residual_ng4_16`; the declared channels: `test_prose_is_declared_by_the_call_never_by_its_wording`, `test_a_prose_positional_argument_is_named_by_the_method_signature`, rows `v28_*`.
  17. (0.29) A **one-character last label after a mailbox's `@`** (`u@ci.x`) is written: it is how documentation spells a mailbox (`a@b.c`) and code a product (`A@B.T`). In a URL's authority it is a host. Row `r10_one_character_last_label_after_a_mailbox_at_NG4_17`.
  18. (0.28 (o), 0.29) An authority that **RFC 3986 reads whole** ends where the RFC ends it: `redis://localhost:12/<x>@redis` and `https://pypi.org/<x>@redis` are a host and a path, as `http://localhost:4873/@scope/pkg` is, and so is a dotted name before a `/` with no port, a userinfo before it or not. An allowed host only, when digits stand for a port; any other is refused when an `@` follows inside a segment. A raw space that follows a user with no password ends a token.
  19. (0.29) A **Stack Overflow share link** (`stackoverflow.com/a/<answer>/<user id>`, `/q/<question>/<user id>`) names the sharer by id and is written: no public vendor page that documents the form could be read.

## Assumptions

- A1: SP-SCRUB-PERSONAL-DATA-AT-HEAD has merged (unchanged).
- A2: no forge reads `avatar_url`, `html_url`, `full_name`, `email`, or the `name` of a user object (unchanged; re-measured by the implementer beside AC1).
- A3 (0.8, 0.14, 0.17): SP-NO-PERSONAL-DATA-GATE has not landed; `HOME_PATH_RE` and the documentation-domain list are the two copies this spec keeps, held equal by that spec's tests once it lands. Open: that gate's exact `example.com` rule would flag the noreply placeholders on `users.noreply.forge.example.com` (Open Questions, Q5).

## Interface

Inputs (0.17; the 0.6–0.16 names not listed here are deleted or demoted per **What 0.17 removes or demotes**):
- `src/repoach/forge/closure.py`: `LOCAL_CHARS`, and from `closure_tables.py` (0.28 (k)) `HOST_TLDS`, `EXTENSION_TLDS`, `REVERSE_DNS_HEADS`, `IPV4_RESERVED`, `PUBLIC_SUFFIXES` (the 25 registrable suffixes), `PUBLIC_HOSTS`, `TENANT_ROUTES`, `ACCOUNT_NAMESPACES` (0.28 (m)), `FORGE_PATH_HOSTS`, `GO_MODULE_HOSTS`, `TENANT_ROUTE_PUBLIC` (0.28 (n)), `TENANT_QUERIES` (0.28 (p)); `is_numeric_label_host(host)` (0.28 (p)), `is_placeholder_host(host)`, `is_public_host(host)`, `is_tenant_path(host, path)`, `has_tenant_path(text)` (0.28 (l)), `tenant_identities(text) -> list[str]` (0.28 (n)), `userinfos(text) -> list[Mailbox]`, `is_cut_userinfo(userinfo)`, `has_cut_userinfo(text)`, `tenant_forms(text)` (0.29), `is_doc_mailbox_host(host)`, `Host(host, led, start, end, literal=False)`, `hosts(text) -> list[Host]`, `Mailbox(local, host, start, end)`, `mailboxes(text) -> list[Mailbox]`, `public_addresses(text) -> list[str]`, `forms_of(text, *, literals=())`, `is_literal_mailbox(box)`, `JUDGED_KINDS`, `Known` (an opaque, count-only repr; `values(kind)`), `residual(text, known) -> tuple[kind, n] | None`, `judge(text, known) -> Refusal | None` with `Refusal(reason, kind, n)` and reasons `residual`, `tenant path`, `unknown host`, `public address`, `unknown mailbox`, `url userinfo`.
- `src/repoach/forge/recording.py`: `holds_cut_url(text) -> bool` (0.29), `rewrite_recorded_source(source, forge)`, `replace_known_in_source(source, known)` (0.28 (l)), `login_sightings(values)`, `assign_roles(sightings, *, bot="", maintainer=None, author=None, held=...)` (0.28 (k)), `known_values(raw, *, roles, remote="", denylist=None, min_length=4, ids=None, projects=None, forge="github", keep_users=frozenset(), keep_projects=frozenset()) -> Known`, `replace_known(text, known, mapping=None) -> str`, `replace_known_in_value`, `replace_known_in_stdout`, `Known.mapping()`, `ReplaySpawn(exchanges, normalize=None)`, `_PROJECT_ID_RE`, `project_id_values` (D9), `_api_route(path)`, `LANGUAGE_AT_WORDS` with its parts `PYTHON_DECORATORS`, `CSS_AT_RULES`, `DOC_TAGS`, `LANGUAGE_ANNOTATIONS` (in `recording_tables.py` since 0.28 (k)), `_URL_IPV6_HOST` and `_URL_BODY` of `_URL_IN_TEXT_RE` (0.20), plus the unchanged 0.16 names of D1, D1b (demoted), D1c and D2.
- `src/repoach/forge/fixture_pipeline.py` (0.28 (l)): `classify_calls`, `synthesize_user_ids`, `replace_known_in_calls`, `redact_recording(calls, args, kwargs, *, raw, roles, remote, denylist, forge, method) -> RedactedRecording`, `cut_userinfo_path(recording) -> str` (0.29), `seal_fixture(fixture, *, denylist, known, cut_userinfo, users_in=None, sort_keys=False)`, `FixtureWriteError` (0.29), and since 0.28 (m) the offline transform: `redact_fixture(data, ids=None, *, forge, projects=None, remote="", denylist=None)`, `redact_corpus(root, *, check, denylist=None)`, `fixture_known`, `fixture_roles`, `fixture_forge`, `redact_output`, `corpus_start`, `render`, `ResidualValueError`, `UnknownForgeError`, and since 0.28 (p) the live recorder: `record_live(*, forge_name, cwd, case, method, args, kwargs, trim, out_root) -> Path`, `build_roles(calls, *, bot, maintainer, author, also=())`, `origin_url(cwd) -> str`, `OriginRemoteError`, `git_env()`, `GIT_ENV_KEYS`, `WRITE_METHODS`; `repoach.forge.fixture_judge.has_secret_token(text)`, and since 0.28 (n) `find_secret_tokens_and_keys(text)`, `SECRET_TOKEN_PATTERNS`, `CONSTANT_FIELDS`; `repoach.core.denylist.Denylist.judged_with(known)`, `entry_fold(entry)` (0.28 (n)).
- `src/repoach/forge/fixture_reading.py` (0.28 (n)): `RECORDED_FIELDS`, `FIXTURE_SCHEMA_KEYS`, `CODE_KEYS`, `LOGIN_KEYS`, `CLASS_WORD_RE`, `NON_PERSON_LOGINS`, `SECRET_KEY_RE`, `SYNTHETIC_IDS_KEY`, `SYNTHETIC_PROJECT_IDS_KEY`, `RECORDED_SOURCE_HEAD_RE`, `is_classified_login(login)`, `login_values(payload, path="")`, `decode_json_values(text)`, `secret_keys(value)`, `fixture_strings(value, path)`, `scanned_strings(fixture)`.
- `src/repoach/core/text_forms.py` (0.28 (o), standard library only): `decoded_forms(text, *, keep_encoded_spaces=False) -> list[str]` and `ENCODED_SPACE` (0.29), `ascii_labels(text) -> str`, `folds(text) -> tuple[str, ...]`, `node_id_numbers(text) -> list[str]`, `token_pattern(word)`, `folded_forms(text) -> list[str]`; `repoach.forge.recording.userinfo_crosses_path(url) -> bool` (0.28 (o)); `repoach.core.denylist.KnownValues` (the module since 0.29).
- `scripts/record_forge_fixture.py`: `main(argv=None)`, `FIXTURE_ROOT`, the CLI unchanged; the recorder is `fixture_pipeline.record_live` (0.28 (p)).
- `scripts/redact_forge_fixtures.py`: `redact_fixture(data, ids=None, *, forge, projects=None, remote="", denylist=None)`, `fixture_known(data, *, roles=None, remote="", denylist=None, ids=None, projects=None, forge="github")` (`None` is the maintainer's deny-list since 0.28 (k)), `fixture_roles(data, also=())`, `ResidualValueError`, `run`, the CLI unchanged.

Outputs: a fixture file, or exit 2 with one of `unclassified: <path>`, `generic class home_path at <path>`, `deny-list entry <n> at <path>`, `deny-list entry <n>: too short`, `residual <kind> <n> at <path>` (kinds `login`, `host`, `segment`, `id`, `name`, `mailbox`), `tenant path at <path>`, `unknown host at <path>`, `public address at <path>`, `unknown mailbox at <path>`, `url userinfo at <path>`, `refusing to record <method>: no protocol method has that name`, `needle <kind> <n>: too short`, `needle <kind> <n>: a class word or placeholder`, `synthetic user id <n> past 1999`, `synthetic project id <n> past 2999`, `secret-shaped value at <path>`, `nesting too deep: the recording cannot be walked` (0.21, a `RecursionError` of any reader; `origin remote: unreadable (<reason>)`, 0.28 (p); offline `nesting too deep: the fixture cannot be walked`) on stderr, stdout empty. `generic class mailbox`, `generic class public_ipv4` and `unredacted host` are no longer written by anything.

Errors: `UnclassifiedValueError`, `DenylistError`, `OriginRemoteError` (0.28 (p)), `FixtureWriteError` (0.29), `UnknownForgeError`, `NeedleError`, `ResidualValueError`, `SyntheticIdsExhaustedError` as at 0.16; every message carries a kind, an ordinal or a path, never a value.

## Behavior

### Nominal

The implementer writes `closure.py` and its enumeration tests first, then
`known_values`/`replace_known`, then rewires `refuse_unclassified` and
`redact_fixture`, then deletes the table above class by class, removes
the `xfail` mark from the acceptance corpus, and runs it live and
offline; every row that differs is a defect of the implementation, never
a row to edit. One recording against PR #316 (C3) closes the pass.

### Edge cases

Every edge case of 0.8–0.16 is a row of the acceptance corpus or of
`tests/unit/test_forge_recording_regression_corpus.py` (folded into the
acceptance corpus and deleted in the 0.17 pass: its rows are the
acceptance rows prefixed `reg_`). New at
0.17, each a row: a private host in a quoted or spaced assignment in Go,
JS, TS, Python, TOML, YAML (single-quoted or bare), PHP, Ruby, CSS
`url( … )`, a JS template literal, an HTML attribute with spaces, a diff
line (`r10_a_proto_rel_*`: written with the placeholder, path kept); the
same host also cited with `https://` (`r10_a2_*`); `insteadOf` blocks
and `GOPRIVATE` lines (`r10_ci_*`, `r10_b_*`: written, `git@forge.example.com:`
kept); `${CI_JOB_TOKEN}` and `$GITLAB_TOKEN` userinfo (written, the
userinfo gone); a `glab api` line with an apostrophe, two ids, an
unbalanced quote, `%2F` (`r10_c_*`, `r10_d_*`, `r10_i1_d4_*`: ids `2001`,
`2002`, segments `org%2Fproject`); a three-label schemeless private host
in prose with a path or a port (`code_three_label_private_host_*`:
replaced) and without either (written, NG4-8); a two-label apex host un-led (written, NG4-3) and scheme-led
(replaced); three-label file names and reverse-DNS package names
(unchanged); `files.pythonhosted.org`, `cdnjs.cloudflare.com`,
`cdn.jsdelivr.net`, `www.mend.io`, `docs.renovatebot.com` (kept); a user
`name` and `email` under dropped keys cited in prose (replaced by the
class word) and a personal mailbox in prose (`unknown mailbox`); a known
id in prose (synthetic); every position with a URL, an SCP remote, a
login and a deny-list entry (`pos_*`, `deny_in_*`).

### Failure scenarios

- A value not in `roles` → exit 2, `unclassified: exchanges[3].stdout.author.login`.
- A home path → exit 2, `generic class home_path at <path>`.
- A deny-list entry, a node form of a numeric one included → exit 2, `deny-list entry <n> at <path>`.
- A known value the replacer missed (an encoded form, a key, a mention-only bare word, an embedded node id) → exit 2, `residual <kind> <n> at <path>`.
- A host that is led or followed (D8) and is neither a placeholder nor public, after replacement, in any decoded form → exit 2, `unknown host at <path>` (only reachable when D7 missed it: the oracle's reader is also `K`'s source 3, so a mutation of `replace_known` is what this catches).
- A public IPv4 address that is followed (`:<port>` or `/<segment>`) and not led, outside a version context, or an un-led global IPv6 literal, in any decoded form (`\/` and `\xHH` included) → exit 2, `public address at <path>` (0.19, 0.20; a bare public quad, or one that is a path segment, is NG4-9).
- An input that once made the oracle raise (`[::ffff:01.2.3.4]`, `U_` + 5 000 digits) → judged like any other (0.20, C6); the oracle raises nothing: `tmp/fable020/crash_probe.py` and `test_the_oracle_never_raises_on_a_mapped_tail_or_a_long_digit_run`.
- A personal mailbox, a credential userinfo the convenience layer left → exit 2, `unknown mailbox at <path>`.
- The deny-list is absent → judged with none; the fixture test skips, naming the reason (unchanged).

## Tests

The table that names each test, what it pins and the mutation that must turn it red is
`docs/specs/_tests_recorder-redacts-by-class.md` (90 rows, one per test or corpus rule; every selector names the file that holds it).
The tests live in:

- `tests/unit/test_forge_recording_redaction.py`, `tests/unit/test_forge_recording_redaction_urls.py`,
  `tests/unit/test_forge_recording_redaction_known_values.py` and
  `tests/unit/test_forge_recording_redaction_edges.py`, with the helpers they share in
  `tests/forge_recording_support.py`: the recorder, the offline transform, the deny-list and the CLI;
- `tests/unit/test_forge_recording_acceptance_corpus.py`: the corpus runner, over the rows of
  `tests/forge_corpus_rows_1.py` to `tests/forge_corpus_rows_5.py` and the model of
  `tests/forge_corpus_model.py`;
- `tests/unit/test_forge_closure.py`: the oracle, by enumeration and by construction;
- `tests/unit/test_forge_closure_linearity.py`: the growth bound on the instrumented character reads of the oracle's readers (C15, AC10);
- `tests/unit/test_forge_recorder_sweep.py`: the class sweep;
- `tests/unit/test_forge_recording_review_fit.py`: the size of each file of the change against the review's cap.

## Success conditions

- C1 (oracle: pytest, CI): `pytest -q tests/unit/test_forge_recording_redaction*.py tests/unit/test_forge_recording_acceptance_corpus.py tests/unit/test_forge_closure.py tests/unit/test_forge_closure_linearity.py tests/unit/test_forge_conformance.py tests/unit/test_review_gate_forge_parity.py tests/unit/test_forge_recorder_sweep.py` → green, the deny-list test by the file route; the acceptance module without its `xfail` mark (0.20: the sweep module joins the condition; 0.35: the linearity module joins it).
- C2 (oracle: the script and git): `scripts/redact_forge_fixtures.py --check` → `forge fixtures: 0 would change`, exit 0; the rebuild from `7fd31af`'s fixtures (the two hand edits of 0.10 applied first) is byte-identical to the branch's, a second run changes 0 files; `git grep -o -E 'https?://([a-z0-9.-]+\.)?(github|gitlab)\.com' -- tests/fixtures/forge` → empty but `docs.*`.
- C3 (oracle: the script, by the implementer, output written beside AC5): the six read methods of 0.11 against repoachhq/repoach PR #316 (`--trim 5`, `--cwd` the checkout, the deny-list by the file route), each exit 0, 0 real-value hits in the six files, measured with the maintainer's own deny-list and reported as counts.

## Acceptance Criteria

- [x] AC1: the acceptance corpus passes, live and offline, with its `xfail` mark removed (`pytest -q tests/unit/test_forge_recording_acceptance_corpus.py` → `2 passed`); no row edited to match the code but the six the owner authorised (amendment 0.18 (e)), the seventh that follows from D1 (`code_three_label_private_host_schemeless_no_path`) and the three the IPv4 decision and `apache.org` move (amendment 0.19 (d)); the counts written here, computed from the file by `tmp/fix018/count_rows.py` and pinned by a test. Counts (implementer, 2026-11-22, 0.19): 752 rows = 523 planted (a marker, a refusal or a residual) + 229 ordinary = 684 written + 68 refused, 10 of the planted being documented residuals; by source 260 `reg_*` rows of the folded regression corpus, 139 round-10 probes, 170 generated along the 0.17 axes, 155 `v17_*` rows of the 0.17 verifier's probes (84 planted, 71 ordinary) and 28 `v18_*` rows (18 planted, 10 ordinary). Measured at `fb79648`: every row passes live and offline. **0.20** (Fable, 2026-11-23, `tmp/fable020/count_rows.py`, pinned by the split test): 800 rows = 545 planted + 255 ordinary = 729 written + 71 refused, 16 residuals; 48 rows `v20_` (22 planted, 26 ordinary, 3 residuals — this line said 4); four rows corrected under the audit's proof, each cited in its commit: `v17_private_ipv4_path_followed_NG4_2` and `v18_followed_private_ipv4_port_path_NG4_2` (C1), `v17_ipv6_doc_url_path_NG4_12` (C3), `v17_prefixed_label_known_host` (C2); one renamed, `v18_v13_ipv6_unled_ula_path_NG4_10`. **0.21** (Fable, 2026-11-23, `tmp/fable020/count_rows.py`, pinned by the split test): 815 rows = 558 planted + 257 ordinary = 742 written + 73 refused, 18 residuals; 15 rows `v21_` (13 planted, 2 ordinary, 2 residuals); no row corrected. **0.22** (Fable, 2026-11-23, pinned by the split test): 829 rows = 568 planted + 261 ordinary = 756 written + 73 refused, 18 residuals; 14 rows `v22_` (10 planted, 4 ordinary, 0 residuals); no row corrected (`reg_short_third_party_url_x_com` is why `user` is not a reserved word). **0.23** (Fable, 2026-11-23, pinned by the split test): 844 rows = 583 planted + 261 ordinary = 770 written + 74 refused, 18 residuals; 14 rows `v23_` (14 planted, 1 of them refused, 0 ordinary) and one more `v22_` row (15 `v22_`: 11 planted, 4 ordinary); no row corrected. **0.24** (2026-11-23, pinned by the split test): 853 rows = 592 planted + 261 ordinary = 779 written + 74 refused, 18 residuals; 9 rows `v24_` (9 planted, 0 refused, 0 ordinary); five `v23_gitlab_npm_scope_*` rows corrected and renamed under 0.24 (c), cited in the test commit. **0.25** (2026-11-23, pinned by the split test): 861 rows = 594 planted + 267 ordinary = 787 written + 74 refused, 18 residuals; 8 rows `v25_` (2 planted, 0 refused, 6 ordinary); no row corrected. **0.26** (2026-11-24, pinned by the split test): 871 rows = 602 planted + 269 ordinary = 797 written + 74 refused, 18 residuals; 10 rows `v26_` (8 planted, 0 refused, 2 ordinary); no row corrected; one row declares `url_field_class`.
- [x] AC2: the oracle independence test passes (`test_the_oracle_shares_no_code_object_with_the_redactor`).
- [x] AC3: a mutation run on `src/repoach/forge/closure.py` — every line of every reader and every set mutated by the operator classes of `tmp/impl017/mutate.py` (comparison, boolean, negation removal, constants, literal elements, method swaps, dropped calls and `continue`), run in detached worktrees with a verified green baseline, strict kill = rc 1 plus a `FAILED` line — leaves **0 non-equivalent survivors**; each equivalent survivor is named with its proof and the run, its counts and the tests it added are in `docs/specs/_measurements_recorder-redacts-by-class.md`.
- [x] AC4: C1 green; C2 with the rebuild byte-identical; C3 (live PR #316, `--trim 5`) green; the figures, with their commands, are in `docs/specs/_measurements_recorder-redacts-by-class.md`.
- [x] AC5: the full unit suite (`tmp/r6/clean_env.sh .venv/bin/python -m pytest -q tests/unit -n 4`), `ruff check`, `ruff format --check` (`python -P -m ruff`, the pinned version) and `repoach arch check --base origin/develop` → green, `edge-honesty: ok`, the cycle and conflict lines identical to `origin/develop`'s. The figures, with their commands, are in `docs/specs/_measurements_recorder-redacts-by-class.md`.
- [x] AC6: every symbol of **What 0.17 removes or demotes** marked delete is absent from `src/` and `scripts/` (`git grep -n <symbol>` → 0), every retired test named in its deleting commit, and no new regex of `recording.py` or the scripts recognises a `//`, `glab api` or mailbox shape for safety.
- [x] AC7: `docs/security_posture.md` states D7, D8, D9 and the deletion in its own `docs(security)` commit; the spec is bumped once, in one `docs(specs)` commit.
- [x] AC8 (0.20): the class sweep `tests/unit/test_forge_recorder_sweep.py` — every lead, token kind, follow, encoding and position of every rule of D7, D8, D1b and D2, 46 realistic carriers in seven host classes, 40 ordinary lines in four positions, each cell's expectation computed from the rule set — gives no crash, no leak, no over-refusal, no corruption and no offline parity break; a deterministic fifth of it (at least 500 cells, by a stable hash of the id) runs in the unit suite, and the whole-sweep figures and the audit are in `docs/specs/_measurements_recorder-redacts-by-class.md`.
- [x] AC9 (0.34): the files of the change stay inside the review's cap of one file's diff, 140 000 characters (`reviewer._DIFF_HARD_CAP_CHARS`): `tests/unit/test_forge_recording_review_fit.py::test_the_three_files_refused_at_e087615_fit_the_diff_scoper_as_added_files` runs this spec, `tests/unit/test_forge_recording_redaction.py` and `tests/unit/test_forge_recording_acceptance_corpus.py` through `scope_diff` and finds none oversized, omitted or cut, and `tests/unit/test_forge_recording_review_fit.py::test_every_file_the_recorder_spec_owns_stays_under_the_file_budget` holds each file the spec owns under 130 000 characters.
- [x] AC10 (0.36, C15): `tests/unit/test_forge_closure_linearity.py::test_the_readers_are_linear_in_the_text` bounds the growth of the instrumented character reads (0.35) of `_led`, `_version_context`, `hosts`, `public_addresses` and `judge` from `n` to `4n` (ratio `< 8.0` for `4x` input, no wall-clock bound) while keeping the 5 000-URL, 1 MB diff and lead-shape assertions; `tests/unit/test_forge_closure_linearity.py::test_a_quadratic_prefix_copying_reader_fails_the_linearity_bound` proves deterministically that a prefix-copying quadratic `_led` or `_version_context` exceeds the `8.0` bound; `tests/unit/test_forge_closure_linearity.py::test_a_quadratic_prefix_scanning_reader_fails_the_linearity_bound` proves the same for a `_led` rescanning its prefix by `count`, `find`, `rfind` or iteration.

## Architecture Impact

- Adds module: `src/repoach/forge/closure.py` (under the `src/repoach/forge/` directory SP-UNIVERSAL-FORGE owns, so it is not listed in this spec's `owns.code`, which the architecture gate would report as a second owner; tested by this spec; imports the standard library only).
- Adds dependency: `src/repoach/forge/recording.py` → `src/repoach/forge/closure.py` (D7 source 3, the placeholder and public predicates). The reverse edge is forbidden by test (AC2).
- Removes coupling: the recorder script no longer carries the gate's `mailbox` and `public_ipv4` copies (two of the three 0.8 copies); `HOME_PATH_RE` and the documentation-domain list remain, the latter now in `closure.py`.
- Cycles and ownership conflicts: unchanged (27 and 5 at `origin/develop` `8ee2c38`, re-measured under AC5: the same lines).

## Diagram

```mermaid
flowchart LR
    P[real PR, gh/glab answers] --> K[known_values: structured fields + deny-list + closure.hosts over raw text → K]
    P --> R[redact_payload: keys dropped, user name by context]
    R --> C[convenience: redact_url, SCP, noreply, classify_logins, ids synthetic]
    K --> T[replace_known: every K value → class token, every string]
    C --> T
    T --> O{closure: residual K? unknown host? public address? unknown mailbox? + home path, deny-list}
    O -- yes --> E[exit 2: reason, kind, ordinal, path]
    O -- no --> F[fixture written]
```

## Open Questions

- O1, O2, Q1–Q4 (0.6–0.10): resolved as recorded at 0.16.
- Q5 (0.17, owner, resolved 2026-11-22): the placeholders stay on `forge.example.com`, and SP-NO-PERSONAL-DATA-GATE will accept `example.com` and all its subdomains (RFC 2606). The question as asked: SP-NO-PERSONAL-DATA-GATE D1's documentation-domain rule, copied here, accepts `example.com` exactly and `.example` suffixes; the recorder's noreply placeholders `author@users.noreply.forge.example.com` / `bot@…` / `noreply@forge.example.com` are on `forge.example.com`, which that rule does not accept. Either the gate adds `forge.example.com` and its subdomains to its documentation domains when it lands, or the placeholders move to `author@users.noreply.example.com`. The oracle treats the four placeholders as literals meanwhile (D8).
- Q6 (0.17, owner, resolved 2026-11-22: the explicit list): `HOST_TLDS` is an explicit list (ISO 3166-1 alpha-2 plus the generic TLDs named in D8). The alternative is the full IANA root zone (about 1 500 entries) committed as a data file and refreshed by hand; it would catch a self-hosted forge on an exotic new TLD cited un-led, at the cost of a file to maintain. Default if unanswered: the explicit list; an exotic-TLD host is learnt when led or structured.
- Q7 (0.17, owner, resolved 2026-11-22: five digits): D9's threshold is five digits, so a self-hosted project id below 10 000 cited only in text is written (NG4-6). Lowering it to four digits refuses or rewrites every `projects/<year>/…` path of 2020–2030 (R8-D2, the round-8 over-refusal). Default if unanswered: five.
