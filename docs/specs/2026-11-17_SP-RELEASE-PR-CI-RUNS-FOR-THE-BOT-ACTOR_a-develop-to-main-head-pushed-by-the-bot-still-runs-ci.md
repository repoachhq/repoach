---
id: SP-RELEASE-PR-CI-RUNS-FOR-THE-BOT-ACTOR
title: The release pull request's CI reaches real job execution without an approval click; its head is pushed by a configured member-class identity
version: 0.9
status: approved
author: agent
created: 2026-11-17
updated: 2026-12-01

owns:
  code: [tests/unit/test_ci_admits_the_release_head.py]
  resources: []

depends_on: [SP-CI-JOBS-NO-OP-WHEN-NOT-AFFECTED]
provides_to: []

constraints:
  release_pr_owner_approval_clicks: 0
  fork_pr_contributor_approval: all_external_contributors
---

# The release pull request's CI runs, with no approval click

Amendment (0.3, 2026-11-18): personal strings replaced by placeholders (SP-SCRUB-PERSONAL-DATA-AT-HEAD D2); the fixture oracle is the class lint (D6).

Amendment (0.4, 2026-12-01): the member-class identity amendment the owner approved on 2026-11-17, drafted as 0.3 (the `0.3` labels below), is merged with the 0.3 above; its personal strings are replaced by the same placeholders. F1 and D1 now quote the empty-list fallback `'[]'` that `ci.yml` and `shellcheck.yml` carry since #316, so an unset `REPOACH_ALLOWED_ACTORS` admits no actor rather than a named handle. The title, Intent, D4, End state, Hard part and Open Questions no longer limit the identity's admission to the release pull request: the head is pushed by a configured member-class identity; when that identity is outside `REPOACH_ALLOWED_ACTORS` the runs of a pull request into `develop` are skipped, when it is the owner's token they run; in both cases no run is `action_required`. D7 now lists the three `gh api` commands that T5 requires in `docs/releasing.md`. F1 and T1 now state that `wheel-smoke` carries no `if` and is covered through its `needs`. D7, C1, the End state and the matching edge case now separate an identity outside the allowlist (`skipped`) from the owner's token, which the allowlist already admits (the run executes).

Amendment (0.5, 2026-12-01): the edge cases of a fork's `develop` and of an unset `REPOACH_MERGE_ACTOR`, and the failure scenario of renamed context fields, now say that the run is skipped only for an actor or merge identity outside the allowlist.

Amendment (0.6, 2026-12-01): D8 lists what holds for each of the two merge identities; C1, C2, C4, T4, D7, G4, the Interface, the Nominal behaviour, the credential-failure edge case, the held-runs failure scenario and the diagram cite it instead of describing the App alone. C1 and C2 require an empty `/approvals` answer for both identities; `triggering_actor` is evidence for the App only.

Amendment (0.7, 2026-12-01): wording only. The Context preamble names the later `develop` commits at which the `file:line` references of F1, F5, F7 and F9 were re-read; C4 words its log check as a grep for the token's prefix with no match and a masked `GH_TOKEN` line.

Amendment (0.8, 2026-12-01): the App token carries every permission the merge step exercises, traced call by call from `review merge`: D6, D8 (a new row naming each identity's permissions), T4, G4, C4 and the Interface now name `contents: write`, `pull-requests: write`, `checks: read` and `statuses: read`. With the 0.7 pair alone the CI gate's read of `commits/<sha>/check-runs` and the merge's read of `statusCheckRollup` are refused, so every lane run would end `SKIP_CI` and nothing would merge.

Amendment (0.9, 2026-12-01): D9 and T6 added, with a D8 row and the Interface. Under the App token, the merge-attempts comment is written by the merge identity. `GitHubForge._marked_raw` trusted only `review_bot_login`, so every attempt posted a new comment, and `review merge-attempts`, `review stranded` and `review retry` stopped seeing the App's attempts. The marker readers now also trust the configured merge identity, for that marker only.

## Intent

`ci.yml` and `shellcheck.yml` run a `pull_request` event only for an
actor on `REPOACH_ALLOWED_ACTORS`, so that untrusted pull request code
never runs on the self-hosted runner; and the repository requires the
owner's approval before any workflow runs for an external contributor.
The release pull request `develop` → `main` is synchronised by whoever
last pushed `develop`, and since both merge lanes merge with the Actions
token that is `github-actions[bot]`: on #307 the first attempt of `CI`
and `ShellCheck` was held at `action_required` (GitHub classed the bot
as external), the owner's re-run was then `skipped` by the allowlist
(the re-run kept `github.actor`), and the owner had to close and reopen
the pull request to get a real run. The code on that head is
`develop`'s, merged through the gate and already run by `ci.yml` on
every push to `develop`. This spec makes the identity that pushes
`develop` a member-class one (a GitHub App installed on the
organisation, or the owner's fine-grained token), adds one clause, the same for both workflows, that admits that identity on the same-repo
`develop` → `main` pull request, keeps the approval policy at its
strictest, and requires a live measurement before the choice of
identity is trusted, because GitHub does not document which actor it
classifies.

## Context

Measured 2026-11-17 on `origin/develop` `5cea5a7`, re-read read-only on
`repoachhq/repoach` the same day (0.3). Rows re-read at a later `develop`
commit: the `file:line` references of F5, F7 and F9 at `92cd241` (#312); the
quote and `file:line` references of F1 at `12f2740` (#329), its `'[]'`
fallback carried since `7fd31af` (#316).

| # | Fact | Where |
|---|---|---|
| F1 | The jobs `gate`, `test` and `wheel-build` of `ci.yml` and the one job of `shellcheck.yml` carry `if: github.event_name != 'pull_request' \|\| contains(fromJSON(vars.REPOACH_ALLOWED_ACTORS \|\| '[]'), github.actor)`; `wheel-smoke` carries no `if`, only `needs: [gate, wheel-build]`, and inherits the gate through it (a skipped parent skips it); the comment: "Untrusted PR code runs on a self-hosted runner: gate pull_request events to the maintainer allowlist" | `.github/workflows/ci.yml:39,115,261,313-315`; `.github/workflows/shellcheck.yml:32` |
| F2 | Release PR #307 (`develop` → `main`, head `79b9321`, author: the maintainer): `CI` run 44071742332 and `ShellCheck` run 44071742312, event `pull_request`, **attempt 1**: `actor` = `triggering_actor` = `github-actions[bot]` (type Bot), conclusion `action_required` — held for approval. **Attempt 2**, re-run by the maintainer: conclusion `skipped`, `actor` still `github-actions[bot]`, every job skipped by the allowlist of F1 with `steps: 0`; the check runs read `skipped` under unexpanded names. After the owner's close/reopen (actor: the maintainer), runs 44081266335 and 44081266349 (12:14Z) concluded `success`. The head commit is the squash merge of #308 (`web-flow`); the push to `develop` that synchronised #307 was the gate's merge | `gh api repos/repoachhq/repoach/actions/runs/44071742332` (`event`, `actor.login`, `triggering_actor.login`, `conclusion`, `run_attempt`); `…/runs/44071742332/attempts/1`; `…/runs/44071742332/jobs`; `gh api repos/repoachhq/repoach/commits/79b9321` |
| F3 | The repository setting `fork-pr-contributor-approval` is `all_external_contributors`, the strictest value. Owner decision 2026-11-17: **kept** — the repository is public with self-hosted runners, and the approval is the second barrier against fork code | `gh api repos/repoachhq/repoach/actions/permissions/fork-pr-contributor-approval`; owner, 2026-11-17 |
| F4 | GitHub's documentation of that setting defines "all external contributors" as users who are not a member or owner of the repository or organisation; it says nothing about bots or GitHub Apps. That the Actions token's identity counts as external is **inferred from F2**, not documented; which actor is classed — the pull request author (the maintainer on #307, a member, yet held), the pusher of the head, or the run's `triggering_actor` — is not documented either. F2 already excludes the author alone | docs.github.com, "Approving workflow runs from public forks"; F2 |
| F5 | Both merge lanes merge as the Actions token: `merge-on-ci.yml` (`GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}` on the merge step) and the `auto_merge` job of `auto-review.yml` (`Run auto-merge`, same token); `GitHubForge.merge` runs `gh pr merge <n> --<method>`, so the identity is the token's and no Python changes | `.github/workflows/merge-on-ci.yml:214-240`; `.github/workflows/auto-review.yml:1354-1372`; `src/repoach/forge/github.py:1896-1923` |
| F6 | `merge-on-ci.yml` admits `github-actions[bot]` as the actor of a completed run for the same reason, with the same argument: the merge is re-verified at head, never trusted from the event | `.github/workflows/merge-on-ci.yml:68-77` |
| F7 | After SP-CI-JOBS-NO-OP-WHEN-NOT-AFFECTED (owner decision O2), `ci.yml` runs on `push` to `main` and `develop` with the full set; every commit of `develop` therefore runs on the self-hosted runner on the day it lands, as a trusted `push` event | `docs/specs/2026-11-16_SP-PR-RUNS-AFFECTED-JOBS_*.md`, decision g; `.github/workflows/ci.yml:4-9` |
| F8 | `docs/releasing.md` and the delivery state record the workaround: "fix = gh pr close + reopen (actor: the maintainer) gives real runs" | the delivery state of 2026-11-17, section 8 |
| F9 | The release gate reads `ci_green` as a fact; since SP-SKIPPED-REQUIRED-CHECK-IS-NOT-GREEN (#312, `92cd241`) a skipped run is `required_check_failed`, so without this spec every release pull request opens red until a close/reopen | `src/repoach/cli/release_cmds.py:176`; SP-SKIPPED-REQUIRED-CHECK-IS-NOT-GREEN D1 |
| F10 | The release pull request is opened by the owner with `gh pr create` (a member-class identity already); the owner approves nothing else in the release procedure but the `pypi` environment | `docs/releasing.md`, "Each release" |

## Decisions (2026-11-17)

- D1. One more clause, the same in both files (umbrella Q4), admitting
  the configured merge identity, never a literal bot:

  ```yaml
  if: >-
    github.event_name != 'pull_request'
    || contains(fromJSON(vars.REPOACH_ALLOWED_ACTORS || '[]'), github.actor)
    || (github.actor == vars.REPOACH_MERGE_ACTOR
        && github.event.pull_request.head.repo.full_name == github.repository
        && github.event.pull_request.head.ref == 'develop'
        && github.event.pull_request.base.ref == 'main')
  ```

  `REPOACH_MERGE_ACTOR` is a repository **variable** (a login, not a
  secret): the App's `<slug>[bot]`, or the owner's login under the
  fallback of D7. Admitted: that identity, on a pull request whose
  head is this repository's `develop` and whose base is `main`.
  Nothing else changes: a fork, a feature branch pushed by any bot,
  `github-actions[bot]` itself and any other actor keep today's rule.
  An unset variable compares `github.actor` to the empty string and
  admits nobody.
- D2. The branch names are the committed ones, not `vars`: `develop`
  and `main` are the integration and release branches of
  `repoach.toml` (`[repoach].integration_branch`) and of the rulesets;
  a workflow `if` cannot read `repoach.toml`, so the literal is held
  equal to the config by the test (T3).
- D3. The procedure line is removed: `docs/releasing.md` no longer
  tells the owner to close and reopen, nor to approve a held run; it
  says the pull request's `CI` runs on its own and what to do when it
  does not (read `actor`, `triggering_actor` and `conclusion` of the
  run, D7's commands).
- D4 (owner, 2026-11-17). O4: the `if` clause of D1 covers the same-repo
  `develop` → `main` pull request; the head is pushed by a configured member-class identity; when that identity is outside `REPOACH_ALLOWED_ACTORS` the runs of a pull request into `develop` are skipped, when it is the owner's token they run; in both cases no run is `action_required`. The close/reopen
  procedure goes. Last of the four to be
  implemented, after PR #310 has merged (SP-GATE-NAMES-FORMAT-SKEW
  decision f; A2).
- D5 (0.3). The head is pushed by a member-class identity. Both merge
  lanes (F5) merge with a token of that identity instead of
  `GITHUB_TOKEN`: the merge step of `merge-on-ci.yml` and the
  `Run auto-merge` step of `auto-review.yml` receive it as `GH_TOKEN`;
  every other step keeps `GITHUB_TOKEN`. The release pull request is
  opened by the owner (F10) and its head is pushed by that identity, so
  whichever of the two GitHub classes, both are member-class. The
  identity is a GitHub App installed on the `repoachhq` organisation,
  named `repoach-merge`, with the fallback of D7.
- D6 (0.3). Secrets and scopes. Nothing in a file, nothing in the
  repository tree, nothing printed.
  - App: the private key is the repository secret
    `REPOACH_MERGE_APP_PRIVATE_KEY`; the App id is the repository
    variable `REPOACH_MERGE_APP_ID`. The token is minted per job by
    `actions/create-github-app-token` pinned by commit SHA, with
    `owner: repoachhq`, `repositories: repoach`,
    `permission-contents: write`, `permission-pull-requests: write`,
    `permission-checks: read`, `permission-statuses: read` and no other
    permission; the App itself is installed on this one repository with
    those four permissions and no webhook. The minted token lives for
    the job and is masked by the action. The four are what the merge
    step exercises (0.8): `gh pr merge` and `--delete-branch` write
    contents; the merge-attempts comment writes pull-request comments;
    the CI gate reads `commits/<sha>/check-runs` (checks) and every
    merge reads `statusCheckRollup` (checks and commit statuses).
    Without the two reads the CI gate cannot read the checks, every lane
    run ends `SKIP_CI` (exit 5) and nothing merges.
    `branches/<branch>/protection` (administration) is not granted: its
    403 is read as unreadable and the configured required checks apply,
    as under `GITHUB_TOKEN` today.
  - Fallback token: the owner's fine-grained personal access token,
    repository secret `REPOACH_MERGE_TOKEN`, resource owner `repoachhq`,
    this repository only, `Contents: Read and write`, `Pull requests:
    Read and write`, expiry at most 90 days, recorded in
    `docs/releasing.md` as a dated rotation line (the date, never the
    token).
  - A repository secret, not an environment with a required reviewer:
    a reviewer would reintroduce the click this spec removes.
  - The token reaches `gh` through the step `env` only; no `echo`, no
    file, no `set -x` in the step; `review merge` logs the forge
    answers it already logs (`merge_attempts`, `gate_decision`), none
    of which carries the token.
- D7 (0.3). The identity is trusted only once measured. Before the
  clause of D1 and the token of D5 land, a throwaway same-repo pull
  request is opened **and** its head pushed by the candidate identity
  (a one-line change under `docs/`, branch `tmp/identity-oracle-<date>`,
  base `develop`), and its `CI` run is read with these three
  commands:
  1. `gh api repos/repoachhq/repoach/actions/runs?head_sha=<sha>` →
     `workflow_runs[].{event, actor.login, triggering_actor.login,
     conclusion, run_attempt}`;
  2. `gh api repos/repoachhq/repoach/actions/runs/<id>/approvals` →
     empty when no approval was given;
  3. `gh api repos/repoachhq/repoach/actions/runs/<id> --jq '{actor: .actor.login, triggering_actor: .triggering_actor.login}'`.

  The verdict: `conclusion` is **not** `action_required`. For an
  identity outside the allowlist of F1 (the App) it is expected to be
  `skipped`: that pull request into `develop` is admitted by nothing,
  and `skipped` is the proof — attempt 2 of F2 shows the two barriers
  are read apart. For the owner's token the actor is on
  `REPOACH_ALLOWED_ACTORS`, so the run executes. In both cases "no
approval given" is read as D8 states it. The pull request is
  then closed and its branch deleted. Fallbacks, in
  order, each measured the same way and written in C1:
  1. App token, pull request opened and pushed by the App →
     `action_required`: the App is classed external. Switch to the
     owner's fine-grained token (D6), `REPOACH_MERGE_ACTOR` = the
     owner's login; the clause of D1 is then redundant with the
     allowlist and stays for the day an App passes.
  2. Owner token, opened and pushed by the owner → still
     `action_required`: the classification reads something other than
     the author or the pusher; measure the split with the two
     identities of D8 — head pushed by the App, pull request opened by
     the owner; then the reverse —
     and write which field decides. If no member-class identity passes
     without an approval, this spec's C1 is red, the line stops
     (SP-RED-STOPS-THE-LINE), and the owner's decision table reopens
     with the measurements: nothing here is deferred, the oracle names
     what is true.

- D8 (0.6). The two merge identities. D7 leaves exactly two candidates.
  Every statement of this spec and of the umbrella that depends on
  which one was chosen cites a column of this table; a statement that
  cites none holds for both.

  | Fact | The App (`repoach-merge`) | The owner's token (fallback of D7) |
  |---|---|---|
  | `REPOACH_MERGE_ACTOR`, and `actor` of the runs its pushes trigger | `<slug>[bot]` | the owner's login, which is the maintainer's |
  | On `REPOACH_ALLOWED_ACTORS` | no | yes |
  | `pull_request` run on the same-repo `develop` → `main` head | executes, admitted by the third alternative of D1 | executes, admitted by the allowlist; the third alternative is redundant |
  | `pull_request` run where the third alternative is false (pull request into `develop`, feature head, variable unset, renamed context fields) | `skipped` | executes, admitted by the allowlist |
  | Proof that no approval was given | `run_attempt: 1` and an empty `/approvals` answer; `triggering_actor` other than the maintainer corroborates | `run_attempt: 1` and an empty `/approvals` answer only: `triggering_actor` is the maintainer with or without an approval and proves nothing |
  | Credential, and `GH_TOKEN` of the two merge steps | secret `REPOACH_MERGE_APP_PRIVATE_KEY`; a mint step yields `steps.merge_token.outputs.token` (prefix `ghs_`) | secret `REPOACH_MERGE_TOKEN` (prefix `github_pat_`); no mint step |
  | Variables | `REPOACH_MERGE_APP_ID`, `REPOACH_MERGE_ACTOR` | `REPOACH_MERGE_ACTOR` |
  | Credential failure | the mint step fails | `gh pr merge` fails on authentication |
  | `mergedBy` of a lane merge | `app/repoach-merge` | the owner's login, the same as a manual `gh pr merge` by the owner |
  | Permissions of the token | `contents: write`, `pull-requests: write`, `checks: read`, `statuses: read` (D6) | `Contents` and `Pull requests`, read and write (D6) |
  | Where the permissions are read | the App's installation page | the token's settings page |
  | Author of the merge-attempts comment the lanes write (D9) | `<slug>[bot]`, trusted through `REPOACH_MERGE_ACTOR` | the owner's login, trusted through `REPOACH_MERGE_ACTOR` |

- D9 (0.9). Marker comments under two identities. The merge step
  writes the merge-attempts comment (`<!-- repoach-merge-attempts:v1 -->`,
  `review/merge_wait.py` `upsert_attempt`) with its `GH_TOKEN`, so
  under D5 its author is the merge identity. Until 0.9 the GitHub
  forge's marker reader (`GitHubForge._marked_raw`,
  `src/repoach/forge/github.py:1201-1233`) kept only comments by
  `review_bot_login` (default `github-actions[bot]`,
  `src/repoach/core/config.py:445`). After the switch every attempt
  would post a new comment that the next attempt cannot find, so
  `replace_last` breaks. And `review merge-attempts`, `review stranded`
  (`merge_wait.py:602`) and `review retry` (`review_retry.py:142`)
  would stop seeing the lanes' attempts.
  - A setting `merge_actor` (env `REPOACH_MERGE_ACTOR`, empty by
    default, user-level like `review_bot_login`, never read from a
    project's `.repoach.env`) names the merge identity.
  - For the merge-attempts marker only, the GitHub forge trusts a
    comment authored by `review_bot_login` **or** by `merge_actor`, so
    the attempts `github-actions[bot]` already posted stay visible and
    the merge identity's are seen. When both authors' comments exist,
    the upsert keeps the oldest, writes the merged body into it and
    deletes the rest, as it does today for duplicates.
  - Every other trust decision keeps `review_bot_login` alone: the
    review archive and the nit digest markers, `is_trusted_author`,
    `is_maintainer`, thread context and owner commands. The merge
    identity never vouches for a review verdict.
  - Every step that runs a reader or writer of that comment sets
    `REPOACH_MERGE_ACTOR: ${{ vars.REPOACH_MERGE_ACTOR }}`:
    - the two merge steps;
    - `Dispatch the retry, or record the retry run` of `auto-review.yml`
      (it writes the comment as `github-actions[bot]`);
    - `Dispatch merge-on-ci for every stranded PR` of
      `release-verify.yml`.

    An unset variable gives an empty setting, which is today's
    behaviour. The GitLab forge is unchanged: no merge identity merges
    there.
  - `merge-on-ci.yml` runs `main`'s code, so in that lane the reader
    change takes effect with the release that carries it.
  - Rejected: setting `REPOACH_REVIEW_BOT_LOGIN` to the merge identity
    in the merge steps.
    - It hides the attempts `github-actions[bot]` already posted
      (history lost, a duplicate comment).
    - It un-trusts the review archive in those steps.
    - The retry step still writes as `github-actions[bot]`, so each
      writer would see only its own comment.

## End state

The next release pull request opens with `CI` and `ShellCheck`
running on its head, `pull_request` event, conclusion `success`, no
close/reopen; **and**, as of 0.3, its runs reach real job execution
with **no owner approval click and no change to the approval policy**
(`fork-pr-contributor-approval` stays `all_external_contributors`):
the head was pushed by the `repoach-merge` App (or the owner's token,
D7), a member-class identity. In short, the head is pushed by a configured member-class identity; when that identity is outside `REPOACH_ALLOWED_ACTORS` the runs of a pull request into `develop` are skipped, when it is the owner's token they run; in both cases no run is `action_required`. `repoach release gate` reads
`ci_green: true` on the first try. The allowlist still refuses every
other actor on `pull_request`; `github-actions[bot]` is admitted
nowhere it was not before. The identity choice is written in C1 with
the measured `actor`, `triggering_actor` and `conclusion` of the
oracle run.

## Easy solution rejected

Keep the close/reopen as the written procedure (F8). Rejected: it is a
manual step to obtain the gate's own evidence, taken on every release
(six in fifteen days), and since SP-SKIPPED-REQUIRED-CHECK-IS-NOT-GREEN
landed (F9) the release pull request opens red every time, with a red
whose cause is the actor of a merge the gate made itself.

Loosen `fork-pr-contributor-approval` (to first-time contributors, or
off) so the bot's run is no longer held. Rejected on two counts. It
alone does not unskip the jobs: attempt 2 of F2 was approved by the
owner's re-run and still concluded `skipped`, because `github.actor`
stayed `github-actions[bot]` and the allowlist of F1 refused it — the
approval and the allowlist are two barriers, and loosening the first
leaves the second. And it weakens the fork barrier on a public
repository whose runners are the owner's machines: the approval is
what stands between a fork's first workflow run and those machines
(F3, owner decision).

Admit `github-actions[bot]` literally in the clause of D1 (the 0.2
design). Rejected by F2: the bot's run is held at `action_required`
before any `if` is evaluated, so the clause alone changes nothing
without an approval click; the identity has to be one GitHub does not
hold.

`pull_request_target` for the release pull request: it runs the base's
workflow with write permissions on a head's code, the pattern the
allowlist exists to avoid.

## Hard part

Which actor GitHub classifies is undocumented (F4). The documentation
names "users" who are not members; #307 was authored by a member and
held anyway, so the author alone is not what is read; the pusher of the
head (`github-actions[bot]`) and the run's `triggering_actor` (the same
login on attempt 1) are both candidates, and nothing says whether an
App installed on the organisation is "a member" to that check. A spec
that chose the App and declared the problem solved would be stating a
hypothesis as a fact. So D7 makes the identity choice an **outcome of
a measurement**, with the fallbacks named in order and the field that
decides written down, and the end state is reached only when the
oracle has returned a conclusion other than `action_required` with no
approval given.

Then, saying exactly what is trusted. The allowlist's purpose is that
code nobody vetted never runs on the owner's machine with the owner's
runner. A head that is this repository's `develop` is code the gate
merged: reviewed, CI-green on its own pull request, and run again as a
`push` on `develop` (F7). The clause therefore adds no code to the set
that already runs; it only lets the `pull_request` event of the release
report what the `push` event already proved. The three conjuncts are
each load-bearing: `head.repo.full_name` excludes a fork's `develop`,
`head.ref == 'develop'` excludes a feature branch pushed by the merge
identity, `base.ref == 'main'` keeps the clause off a pull request into `develop`.
And the identity is the fourth: `vars.REPOACH_MERGE_ACTOR`, one login
the owner set, so a second App or a renamed bot is admitted by nobody
until the variable says so. T1 holds all four present in every job of
both files that carries the clause, and `wheel-smoke` is covered through
its `needs`.

## Goals

- G1: the release pull request's `CI` and `ShellCheck` run on its head, `pull_request` event, without a manual toggle and without an approval click, under the unchanged approval policy.
- G2: the allowlist admits nothing else new: a test enumerates the clause's conjuncts in every job that carries it, and the identity is one configured login.
- G3: the identity is measured before it is trusted (D7), and the measurement is written in C1.
- G4: the merge credential is a repository secret (the App's private key, or the owner's token, D8); the token it yields carries only the permissions D8 lists for its identity, on one repository, and reaches the two merge steps and nothing else.

## Non-Goals

- NG1: no change to the review workflow's reviewer allowlist (`auto-review.yml`'s `review` job): the release pull request is not reviewed by the bots, and that job mounts the provider keys (SP-CI-SECRETS-ISOLATION). Only its `auto_merge` job's merge step changes token (D5).
- NG2: no change to the coder fix loop's `action_required` handling of bot-pushed feature heads (SP-CI-FIX-LOOP-CLOSURE): the coder still pushes as `github-actions[bot]`.
- NG3: no new runner. One new secret, one or two new variables (D6), as the owner's one-time setup.
- NG4: no change to `fork-pr-contributor-approval` (F3).

## Assumptions

- A1: GitHub evaluates `github.event.pull_request.head.repo.full_name`, `head.ref`, `base.ref` and `vars.*` in a job `if` on `pull_request` events (documented context fields; the test cannot run GitHub, so C1 is the live oracle).
- A2: SP-CI-JOBS-NO-OP-WHEN-NOT-AFFECTED (#310) lands first; this spec edits the same `if` lines of `ci.yml` and would otherwise conflict.
- A3: a push made with an App or personal token creates the `pull_request` `synchronize` runs on the release pull request as the Actions token's push did on #307 (F2); GitHub suppresses new runs only for events the Actions token itself raises, and even those were created there.
- A4: an approval given to a held run is visible either in `/approvals` or as a second attempt; C1's measurer also writes that no one clicked "Approve and run" on the oracle run.

## Interface

Two workflow files gain the clause of D1 in every job `if`. Two merge
steps change `GH_TOKEN` (D5). Four steps gain `REPOACH_MERGE_ACTOR`
(D9). One setting, `Settings.merge_actor`, and the merge-attempts
marker constant moves to `repoach.forge.protocol`, so the GitHub forge
can name it (`review.merge_wait` re-exports it). `docs/releasing.md`
loses the close/reopen step and gains the owner's one-time setup (the
credential and the variables of the chosen identity, D8) and the oracle's commands (D7).

```yaml
# merge-on-ci.yml (and the auto_merge job of auto-review.yml), before the merge step
# shape for the App; for the owner's token (D8) the mint step is absent and GH_TOKEN is the secret
- name: Mint the merge identity's token
  id: merge_token
  uses: actions/create-github-app-token@<sha>   # pinned
  with:
    app-id: ${{ vars.REPOACH_MERGE_APP_ID }}
    private-key: ${{ secrets.REPOACH_MERGE_APP_PRIVATE_KEY }}
    owner: repoachhq
    repositories: repoach
    permission-contents: write
    permission-pull-requests: write
    permission-checks: read
    permission-statuses: read
- name: Run the merge gate at head
  env:
    GH_TOKEN: ${{ steps.merge_token.outputs.token }}   # fallback of D7: ${{ secrets.REPOACH_MERGE_TOKEN }}
```

```python
# tests/unit/test_ci_admits_the_release_head.py (tree judge: reads the YAML from the repository root)
def test_runs_on_names_every_alternative_of_d1() -> None: ...  # renamed by SP-FORK-CI-HOSTED-RUNNER from test_every_pull_request_job_admits_the_configured_identity_on_the_same_repo_develop_head_into_main: it checks presence in `runs-on`, not grouping
def test_no_other_actor_is_admitted() -> None: ...          # exactly three `||` alternatives; no literal `[bot]` login anywhere in an `if`
def test_the_branch_literals_match_the_config() -> None: ...  # 'develop' == [repoach].integration_branch; 'main' == the release branch named in docs/releasing.md
def test_only_the_two_merge_steps_use_the_merge_token() -> None: ...  # the merge token appears as GH_TOKEN of exactly those steps; every other GH_TOKEN is secrets.GITHUB_TOKEN
def test_releasing_doc_has_no_toggle_and_names_the_oracle() -> None: ...
def test_every_merge_attempts_step_names_the_merge_identity() -> None: ...

# src/repoach/core/config.py, env REPOACH_MERGE_ACTOR, user-level (D9)
merge_actor: str = ""

# tests/unit/test_forge_github.py
def test_merge_attempts_marker_trusts_the_merge_identity_only() -> None: ...
```

## Behavior

### Nominal
A pull request into `develop` passes the gate; the merge step merges
with the merge identity's token (minted for the App, read from the
secret for the owner's token, D8); the push to `develop` is that
identity's; it synchronises the open release pull request; GitHub does not hold the
run (the identity is member-class, measured by D7); `CI` and
`ShellCheck` run, conclude on their own merits.

### Edge cases
- a fork whose branch is named `develop` opens a pull request into `main` → `head.repo.full_name` differs, so the clause admits nothing: for an actor outside the allowlist, skipped as today (and held for approval first, F3).
- the coder bot pushes a feature branch → `github-actions[bot]`, admitted by nothing new → today's rule (`action_required`, released by the loop).
- the merge identity pushes a feature branch (it never does; a misuse) → `head.ref != 'develop'`, so the clause admits nothing: `skipped` for an identity outside the allowlist; under the owner's token it runs, admitted by the allowlist.
- the owner pushes `develop` by hand → admitted by the allowlist, as today.
- `REPOACH_MERGE_ACTOR` unset → the clause admits nobody: for a merge identity outside the allowlist the release pull request's runs are `skipped`, named red by the release gate (F9), never green; under the owner's token they run, admitted by the allowlist.
- the merge credential fails (D8) → for the App (secret rotated, App uninstalled) the mint step fails before `gh pr merge`, a red `merge-on-ci` run naming the mint step; for the owner's token (expired, revoked) `gh pr merge` fails on authentication, a red `merge-on-ci` run naming the merge step. In both cases no merge happens under another identity.

### Failure scenarios
- GitHub changes the context field names → the clause is false; for a merge identity outside the allowlist the run is skipped, and SP-SKIPPED-REQUIRED-CHECK-IS-NOT-GREEN names it `required_check_failed: …=SKIPPED` on the release gate instead of reading it green; the fix is the clause, not the gate. Under the owner's token the run still executes, admitted by the allowlist.
- GitHub starts holding the merge identity's runs (a policy change) → `action_required` on the release pull request, read by the release gate as not green; D7's commands say which field changed. For the App, fallback 1 of D7 applies; for the owner's token, fallback 2.

## Tests

| # | File | Test | Mutation that turns it red |
|---|---|---|---|
| T1 | `tests/unit/test_ci_admits_the_release_head.py` | every job of `ci.yml` and `shellcheck.yml` that has no `needs` on a gated job, and every job with an `if` of its own (today `test` and `wheel-build`), has an `if` whose text, whitespace-normalised, holds the allowlist clause and the four conjuncts of D1 (`vars.REPOACH_MERGE_ACTOR`, `head.repo.full_name`, `head.ref == 'develop'`, `base.ref == 'main'`); `wheel-smoke`, with no `if`, is covered through `needs: [gate, wheel-build]` | drop `head.repo.full_name` from one job |
| T2 | same | the `if` holds exactly three `\|\|` alternatives and no literal `[bot]` login | add `\|\| github.actor == 'github-actions[bot]'` |
| T3 | same | the literals `'develop'` and `'main'` equal `[repoach].integration_branch` of `repoach.toml` and the release branch `docs/releasing.md` names | change one literal |
| T4 | same | in `merge-on-ci.yml` and `auto-review.yml`, both files carry the same one of the two shapes of D8: either a mint step pinned by a 40-hex SHA that declares exactly `permission-contents: write`, `permission-pull-requests: write`, `permission-checks: read` and `permission-statuses: read`, its output being the `GH_TOKEN` of exactly the two merge steps; or no mint step, `secrets.REPOACH_MERGE_TOKEN` being the `GH_TOKEN` of exactly the two merge steps. In both shapes every other `GH_TOKEN` is `secrets.GITHUB_TOKEN` | give the token to the ledger step; add a permission to the mint step; use one shape in each file |
| T5 | same | `docs/releasing.md` holds no "close" + "reopen" procedure line, no "approve the run" line, names this spec, and carries the three `gh api` commands listed in D7 | restore a line |
| T6 | `tests/unit/test_forge_github.py`; `tests/unit/test_ci_admits_the_release_head.py` | (a) `test_merge_attempts_marker_trusts_the_merge_identity_only`: over a comment list by the review bot, the merge identity and a stranger, the merge-attempts marker reader returns the first two, oldest first; the archive marker reader returns the review bot's only; an empty `merge_actor` trusts nothing new. (b) `test_every_merge_attempts_step_names_the_merge_identity`: the four steps of D9 set `REPOACH_MERGE_ACTOR` to `${{ vars.REPOACH_MERGE_ACTOR }}` | trust the merge identity for every marker; drop the variable from one step |

## Success conditions

- C1 (external oracle: the forge, the identity): the throwaway pull request of D7, opened and pushed by the chosen identity, has `gh api repos/repoachhq/repoach/actions/runs?head_sha=<sha> --jq '.workflow_runs[] | {event, actor: .actor.login, triggering_actor: .triggering_actor.login, conclusion, run_attempt}'` showing, for `CI` and `ShellCheck`, `event: pull_request`, `actor` = the identity, `run_attempt: 1`, `conclusion` not `action_required` (D8: `skipped` for the App; under the owner's token the run executes, read as at least one job of `gh api …/runs/<id>/jobs` with a non-empty `steps`), with **no** approval given: for both identities `gh api …/runs/<id>/approvals` is empty and no second attempt exists; for the App only, `triggering_actor` is also the App and not the maintainer (D8: under the owner's token `triggering_actor` is the maintainer in every case and is not evidence). The identity, the sha, the run ids and the three fields are written beside this line; a fallback taken is written with its own measurement.
- C2 (external oracle: the forge, the release): the first release pull request after this lands has `gh run list --commit <head> --workflow CI --event pull_request --json conclusion,attempt` showing `success` on attempt 1, `gh api repos/repoachhq/repoach/actions/runs/<id> --jq '{actor: .actor.login, triggering_actor: .triggering_actor.login}'` naming the merge identity on both, `gh api repos/repoachhq/repoach/actions/runs/<id>/approvals` empty (D8: the proof of no approval that holds for both identities), and `gh api repos/repoachhq/repoach/issues/<n>/events --jq '.[].event'` holding no `closed`/`reopened` pair; `gh api repos/repoachhq/repoach/actions/permissions/fork-pr-contributor-approval` still answers `all_external_contributors`. The pull request number and run id are written beside this line.
- C3 (external oracle: the forge, the negative): a fork pull request, or a `github-actions[bot]`-pushed feature branch's `pull_request` run after the change, is held or `skipped` as before (`gh run list --commit <head> --json conclusion`); the verifier cites one such run, or writes that none occurred and judges T2 instead.
- C4 (the secret never leaves): in `gh run view <merge-on-ci run id> --log` of the first merge under the new identity, a grep for the token's prefix (`ghs_` for an App token, `github_pat_` for the fallback) returns no match; the `GH_TOKEN` env line shows `***`; the place D8 names for the chosen identity (the App's installation page, or the owner's token's settings page) lists this repository and the permissions D8 lists for that identity; the verifier writes "none printed", the identity and those permission names beside this line.
- C5: `pytest -q tests/unit/test_ci_admits_the_release_head.py tests/unit/test_forge_github.py tests/unit/test_affected_workflow_wiring.py tests/unit/test_ci_checkname_sync.py` green with T1–T6 in `-v`; the `ShellCheck` workflow green on the branch (no shell is edited, the YAML is); `repoach arch check --base origin/develop` → `edge-honesty: ok`.

## Architecture Impact
- Adds dependency: SP-RELEASE-PR-CI-RUNS-FOR-THE-BOT-ACTOR -> SP-CI-JOBS-NO-OP-WHEN-NOT-AFFECTED (`ci.yml` is that spec's file; this one edits its job conditions after it lands)
- `shellcheck.yml`, `merge-on-ci.yml`, `auto-review.yml`, `docs/releasing.md` are frontier (owned by no spec). No code, no table, no cycle.

## Diagram
```mermaid
flowchart LR
    M[merge lanes merge as the configured merge identity, D8] --> E[pull_request synchronize on the release PR]
    E --> H{held for approval?}
    H -->|member-class identity: no| I{if: allowlist OR identity on same-repo develop into main}
    H -->|external: action_required| X[D7 fallback, measured]
    I -->|true| C[CI and ShellCheck run]
    I -->|false| S[skipped, named by the gate]
```

## Acceptance Criteria
- [ ] AC1: `pytest -q tests/unit/test_ci_admits_the_release_head.py` → green. Today: no such file.
- [ ] AC2: `pytest -q tests/unit/test_affected_workflow_wiring.py tests/unit/test_ci_checkname_sync.py` → green with the clause and the token steps added.
- [ ] AC3: `repoach arch check --base origin/develop` → `edge-honesty: ok`.
- [ ] AC4: C1's measurement is written in this file, with the identity chosen, before the clause of D1 merges.

## Open Questions
- None. The owner decided O4 (the `if` clause on the same-repo `develop` → `main` pull request) on 2026-11-17 as recommended, recorded in D4, and approved the 0.3 amendment the same day: the approval policy stays at `all_external_contributors` (F3), the head is pushed by a member-class identity (D5), chosen by the live oracle of D7 with the App first and the owner's fine-grained token as the measured fallback.
