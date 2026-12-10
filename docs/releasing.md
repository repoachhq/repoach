# Releasing repoach to PyPI

`SP-PYPI-RELEASE`. A `v*` tag pushed on a commit of `main` publishes that
commit to PyPI. Nothing else publishes: no branch push, no PR, no manual
upload. This page is the owner's procedure and what each check proves.

**Merge the release PR `develop` → `main` with "Create a merge commit",
never "Squash and merge".** A squash gives `main` a copy of `develop`'s
content without its history, so every file `develop` touches afterwards
conflicts textually and the next release PR opens as `CONFLICTING`. This
happened: release PR #235 was squash-merged (`1946dda`, a single parent),
and the next release PR #242 conflicted on four files until `main` was
merged back into `develop`. Leave the repository's "Allow squash merging"
setting on (feature PRs into `develop` use it); choose the merge-commit
button on the release PR.

## Where the version comes from

The git tag is the only source. `pyproject.toml` declares
`dynamic = ["version"]` and `hatch-vcs` reads the tag at build time;
`repoach.__version__` reads the installed metadata.

| Checkout | `repoach --version` |
|---|---|
| exactly on `v0.1.0` | `repoach 0.1.0` |
| N commits after the last tag (or with no tag yet) | `repoach 0.1.0.devN+g<sha>` (the next minor, `release-branch-semver`) |
| uncommitted changes | `…+g<sha>.d<YYYYMMDD>` |

An editable install records the version at install time: re-run
`pip install -e ".[dev]"` after a new tag to see it.

## One-time setup (owner)

These steps need the owner's accounts; no agent can do them.

1. **Claim or recover the PyPI project.** Sign in to the PyPI account that
   holds the `repoach` name reservation (`repoach 0.0.1`). If the account is
   lost, recover it through PyPI's account recovery; if the name was never
   yours, a PEP 541 request or a new project name are the only routes.
2. **Enable 2FA** on that account (PyPI requires it to manage publishers).
3. **Add the trusted publisher** on PyPI: project `repoach` → *Manage* →
   *Publishing* → *Add a new publisher* → GitHub, with
   - owner `repoachhq`
   - repository `repoach`
   - workflow `publish.yml`
   - environment `pypi`
4. **Create the GitHub environment** `pypi`: repository *Settings* →
   *Environments* → *New environment* `pypi` → *Required reviewers*: the
   owner; *Deployment branches and tags*: tags matching `v*`. The upload job
   then waits for that approval on every release.
5. **Choose the runner** (spec decision D4). Every job runs on
   `vars.REPOACH_RUNNER`, `self-hosted` when unset: the owner's machine must
   be up for a release. Setting the repository variable to `ubuntu-latest`
   moves `ci.yml` too, so a release-only change belongs in `publish.yml`.
   The one exception is `build-and-publish`, which always runs on
   `ubuntu-latest`: `pypa/gh-action-pypi-publish` is a Docker action, and
   the self-hosted runner has no Docker (run 44044713038 failed with
   `docker: command not found`). It keeps the `pypi` environment and the
   `id-token: write` permission, so trusted publishing is unchanged.
6. **Set up the merge identity** (`SP-RELEASE-PR-CI-RUNS-FOR-THE-BOT-ACTOR`
   D5–D8). Both merge lanes (`merge-on-ci.yml` and the `auto_merge` job of
   `auto-review.yml`) merge into `develop` as the GitHub App
   `repoach-merge`, so the push that synchronises the release pull request
   is a member-class identity's, not `github-actions[bot]`'s, which GitHub
   holds for approval.
   - Create the App on the `repoachhq` organisation: repository
     permissions *Contents: Read and write*, *Pull requests: Read and
     write*, *Checks: Read-only* and *Commit statuses: Read-only*, nothing
     else, no webhook. Install it on this repository only. The merge step
     reads the head's check runs and status rollup with this token; without
     the two reads the CI gate cannot see the checks and nothing merges.
   - Repository secret `REPOACH_MERGE_APP_PRIVATE_KEY`: the App's private
     key. Repository variable `REPOACH_MERGE_APP_ID`: the App id.
     Repository variable `REPOACH_MERGE_ACTOR`: the App's bot login,
     `<slug>[bot]`. Nothing of this goes into a file of the tree.
   - The steps that read or write the merge-attempts comment (the two
     merge steps, the review retry step, the stranded sweep) pass that
     variable as `REPOACH_MERGE_ACTOR`, so the comment the App writes is
     trusted beside `github-actions[bot]`'s, for that marker only (D9).
     To read it locally with `repoach review merge-attempts`, set
     `REPOACH_MERGE_ACTOR` in your user environment.
   - Each merge job mints a token with
     `actions/create-github-app-token` (pinned by commit SHA), limited to
     this repository and those four permissions; the action masks it. Only
     the merge step receives it; every other step keeps `GITHUB_TOKEN`.
     A rotated key or an uninstalled App fails the mint step, so the merge
     never happens under another identity.
   - Measure the identity before trusting it (D7): see *When the release
     pull request's CI does not run* below.

## Each release

1. Before opening the release PR, replay the ledger skew between the
   released gate and the code about to be released
   (SP-LEDGER-FORMAT-IS-VERSIONED D5), from a checkout whose
   `origin/main` and `origin/develop` are fetched, with the
   interpreter that runs repoach's tests:

   ```bash
   git fetch origin main develop
   scripts/skew_replay.sh origin/main origin/develop
   ```

   It writes a ledger holding every value `develop`'s code defines and
   checks it with `main`'s reader, in two worktrees under `tmp/skew/`
   that it removes. `ledger: ok (format 1, writer …, reader …)`, exit 0:
   `main`'s gate reads what `develop` writes. `ledger: <refusal>`, exit
   5: `develop` writes a format, column or value `main` refuses with
   `SKIP_LEDGER_SKEW`; this release is what clears it, so copy the line
   into the release PR description under *Measured*. Exit 2 names a ref
   that does not resolve, or a ref with no `ledger_format` module: until
   the first release that carries SP-LEDGER-FORMAT-IS-VERSIONED, `main`
   has no reader to replay against, and the line says so.
2. Merge the release PR `develop` → `main` through the release gate
   (`repoach release gate --pr <N>`, then the owner merges;
   `release-verify.yml` checks the shape of `main` after the merge).
3. Optional dry run: *Actions* → *Publish to PyPI* → *Run workflow* on
   `main`. It builds, prints `dry run: wheel <version>, no tag`, and runs the
   wheel smoke on 3.11 and 3.13; it never publishes nor creates a release.
4. Tag `main` and push the tag:

   ```bash
   git fetch origin main
   git checkout main && git pull --ff-only origin main
   git tag v0.1.0
   git push origin v0.1.0
   ```

   A pre-release uses a PEP 440 tag, e.g. `v0.1.0rc1`: PyPI marks it a
   pre-release, `pipx install repoach` skips it and
   `pipx install repoach==0.1.0rc1` installs it. Use the canonical spelling
   (`rc1`, not `-rc.1`): the version check compares strings.
5. Approve the `pypi` deployment when the run asks for it.
6. Check: `pip index versions repoach` lists the version, and the release
   page carries the generated notes.

The release pull request's `CI` and `ShellCheck` run on their own: the
head is `develop`, pushed by the merge identity of step 6, and the jobs
admit that identity to the configured runner on this repository's
`develop` → `main` pull request
(`SP-RELEASE-PR-CI-RUNS-FOR-THE-BOT-ACTOR` D1). There is no manual toggle
to obtain the run.

A published version cannot be replaced. If anything after the upload is
wrong, fix it on `develop` and release the next version with a new tag;
never delete and re-push a tag that reached PyPI.

## When the release pull request's CI does not run

`repoach release gate` reads a `skipped` or `action_required` run as not
green. Read the run before changing anything, with these three commands
(`SP-RELEASE-PR-CI-RUNS-FOR-THE-BOT-ACTOR` D7):

```bash
gh api repos/repoachhq/repoach/actions/runs?head_sha=<sha> \
  --jq '.workflow_runs[] | {name, event, actor: .actor.login, triggering_actor: .triggering_actor.login, conclusion, run_attempt}'
gh api repos/repoachhq/repoach/actions/runs/<id>/approvals
gh api repos/repoachhq/repoach/actions/runs/<id> --jq '{actor: .actor.login, triggering_actor: .triggering_actor.login}'
```

- `actor` is not the value of `REPOACH_MERGE_ACTOR`: the head was pushed
  by another identity (a merge outside the two lanes, or the variable is
  unset or stale). Fix the variable or the lane; the configured runner
  admits nobody else. Since SP-FORK-CI-HOSTED-RUNNER such a run is not
  `skipped`: the jobs of `ci.yml` and `shellcheck.yml` carry no `if`, and
  a pull request the trust predicate does not admit runs them on
  `ubuntu-latest` ([security_posture.md](security_posture.md)).
- The jobs ran on `ubuntu-latest` with `actor` equal to
  `REPOACH_MERGE_ACTOR`
  (`gh api repos/repoachhq/repoach/actions/runs/<id>/jobs --jq '.jobs[] | {name, labels}'`):
  the clause of D1 was false; check that the head is this repository's
  `develop` and the base `main`.
- `conclusion: skipped`: a job of another workflow, or a job whose `needs`
  failed; `ci.yml` and `shellcheck.yml` no longer skip on the actor.
- `conclusion: action_required`: GitHub classes the identity as external.
  Do not loosen `fork-pr-contributor-approval`; the fallback is spec D7's
  (the owner's fine-grained token), measured the same way.
  Under that fallback `REPOACH_MERGE_ACTOR` is your own login, and the
  code trusts any comment by that login that carries
  `MERGE_ATTEMPTS_MARKER` (`<!-- repoach-merge-attempts:v1 -->`). Never
  paste or quote a comment containing that marker on a pull request: it
  would become the merge-attempts record and drive review retry and
  stranded handling. Prefer the App.

The same three commands are the identity oracle of D7, run once before
the identity is trusted: open a throwaway same-repo pull request into
`develop` (a one-line change under `docs/`, branch
`tmp/identity-oracle-<date>`) whose head is pushed by the App. Its runs
must not be `action_required`; for the App, which is not on
`REPOACH_ALLOWED_ACTORS`, they are expected to run on `ubuntu-latest`
(SP-FORK-CI-HOSTED-RUNNER, [security_posture.md](security_posture.md);
before it they were `skipped`). No approval was
given when `run_attempt` is `1` and `/approvals` answers an empty list.
Write the identity, the sha, the run ids and the three fields in the
spec's C1, then delete the throwaway pull request's branch.

## What the workflow checks, in order

| Job | Check | A failure means |
|---|---|---|
| `build` | the tagged commit is an ancestor of `origin/main` | the tag is not on `main`; nothing is built |
| `build` | `python -m build` then `twine check` | the metadata or README would be rejected by PyPI |
| `build` | wheel version == tag without its `v` | `version mismatch: wheel X, tag Y`; nothing is published |
| `wheel-smoke (3.11)`, `(3.13)` | `scripts/wheel_smoke.sh` on the built wheel | the wheel does not install or run outside a checkout |
| `build-and-publish` | trusted publishing from the `pypi` environment | `invalid-publisher` when step 3 above is missing; the version already exists |
| `github-release` | `scripts/release_notes.py <previous v-tag> <tag>` attached to the release | — |
| `pypi-smoke (3.11)`, `(3.13)` | the index serves the version within 10 minutes, then the same smoke installs it from `https://pypi.org/simple` | the upload is not installable from PyPI |

`ci.yml` runs `wheel-build` and `wheel-smoke (3.11)` / `(3.13)` on every PR,
so a change that breaks the wheel is red before it reaches `develop`.
Locally: `scripts/ci_local.sh --wheel`.

## What the smoke proves, and what it does not

`scripts/wheel_smoke.sh` installs the wheel with `pipx` into a fresh `HOME`,
`PIPX_HOME` and `PIPX_BIN_DIR`, with `PYTHONPATH`, `VIRTUAL_ENV` and the
provider variables unset, then, from directories outside any checkout:

- `repoach --version` prints exactly `repoach <expected version>`: the
  version came from the tag through the metadata, not from a literal;
- `repoach --help` exits 0: every CLI module imports from the wheel;
- `repoach doctor` exits 0 in an empty `git init` repository with
  `REPOACH_PROVIDER=ollama` and dummy model names: settings, project
  config, ledger path and provider resolution work with no `.env`, no
  `repoach.toml` and no gateway (`SP-UNIVERSAL-INSTALL`);
- `repoach init --ci gitlab --print` exits 0 and pins
  `repoach==<expected version>`: the shipped templates are in the wheel and
  a wheel install pins itself from PyPI, not from a git checkout.

It does not prove that a review runs: no model is called, no forge is
contacted, and `doctor` needs `gh` on the runner's `PATH` (the forge it
checks is `github`). It does not check that every runtime data file is in
the wheel (`docs/tech_debt.md`).
