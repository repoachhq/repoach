# Contributing to Repoach

Repoach is built by writing specs, not by sending unsolicited diffs.
This guide is itself a governed spec — `SP-CONTRIBUTING`, registered
in `docs/specs/` and listed by `repoach arch graph` — so a change to
it goes through the same review as a change to code.

## Five steps to a merged contribution

1. Install from a clone: `pip install -e ".[dev]"` (Python 3.11+). `pipx install repoach` will replace this once `SP-PYPI-RELEASE` ships — today the `repoach` name on PyPI is a reservation, not a working release.
2. Run the tests: `pytest -q tests/unit` — 3062 tests, measured at 6m16s on 2026-10-21.
3. Pick an open [`good first spec`](https://github.com/repoachhq/repoach/issues?q=is%3Aopen+is%3Aissue+label%3A%22good+first+spec%22) issue, or write your own spec in `docs/specs/`.
4. Write or update the spec the change implements, then the code and its tests.
5. Open the PR against `develop`. Same-repository PRs from an allow-listed actor run the bench automatically; on a PR from a fork, a maintainer comments `/repoach review` to run the bench by hand.

## What a contribution is

A contribution is a spec plus the diff that satisfies it — an issue,
a doc fix, or code. The spec is what the bench reviews against: the
`Acceptance Criteria` section of a `docs/specs/<date>_<SP-ID>_<slug>.md`
file becomes the evidence a PR has to produce. A one-line doc fix
with no behavioral claim does not need a new spec; anything that
changes behavior does.

## The spec-first rule

Substantive changes start as a spec, not as a diff. Browse
`docs/specs/` for the shape (`docs/specs/_TEMPLATE.md` is the
template `SP-SPEC-TEMPLATE` defines); `repoach plan <SP-ID>` and
`repoach develop <SP-ID>` are how the factory itself builds from one.
A spec's frontmatter declares `owns` (the files and resources it is
responsible for) and `depends_on` (the other specs it needs); `repoach
arch check` derives the dependency graph from every spec's frontmatter
and fails a PR whose diff crosses an undeclared boundary — ownership
is enforced, not just documented.

## The three gates a PR passes

The merge gate is a pure function of three facts, re-verified at the
exact commit it is about to merge — never trusted from an earlier run:

| Gate | What it means |
|---|---|
| CI green | Every required check (lint, `pytest tests/unit`, `pytest tests/integration`, the matrix) is green at head. |
| Zero open blocking findings | The bot review team (Architect / Sentinel / Tester / Scribe) found nothing a refuter could not disprove, re-checked at head. |
| Spec coverage | Every acceptance criterion the PR claims to satisfy has a real, present test — not a claim taken on trust. |

There is no human override in the normal path: a PR that cannot
produce these three facts does not merge, bot-authored or human-authored.

## Adding a language: one row, one verifier, one test

Language support is data, not a special case. `docs/languages.md` is
the one table a reader checks; `src/repoach/gates/languages.py`'s
`LANGUAGE_TABLE` is what the gate actually runs. Adding a language is:

1. One row in `docs/languages.md` (`language | detected by | lint | test | verifier | status | maintainer`).
2. One `LanguageSpec` entry in `LANGUAGE_TABLE` (extensions, shebangs, the verifier names, the test-selector form) — the language is detected from this row alone.
3. One verifier: a `CommandVerifier` (binary + argv template) when an existing external tool can judge the language's files, or a `FunctionVerifier` in `src/repoach/gates/verifiers.py` when the check needs in-process logic (the TypeScript family is the worked example).
4. Tests for that verifier against a small fixture repository (a passing file, a failing one), the same shape as the existing Python and TypeScript tests.

A language with no verifier available yet ships with `verifier: none`
and `status: experimental` in the table — an honest gap, not a silent
pass. See `docs/languages.md` for the languages with a landed verifier.

## Running the gates locally

```bash
scripts/ci_local.sh          # full parity with CI: lint + unit + integration
scripts/ci_local.sh --fast   # lint only
scripts/ci_local.sh --tests  # pytest tests/unit only
```

Install the git hooks once so the fast gate runs before every commit,
the commit message is cleaned and judged, and every push is gated:

```bash
git config core.hooksPath .githooks
```

## Commits, branches and PRs

- `main` is release-only; every PR targets `develop`.
- Branch names: `<type>/<slug>`, `<type>` being a commit type the `commit-msg` hook accepts (`feat`, `fix`, `perf`, `refactor`, `docs`, `test`, `build`, `ci`, `chore`, `style`, `revert`).
- `develop` and `main` are protected server-side by GitHub rulesets (pull requests only, no force-push, threads resolved; `develop` also requires the `gate` and both `Test suite` checks).
- Commit messages are [Conventional Commits](https://www.conventionalcommits.org/), imperative, lowercase, no trailing period, 72 characters max (`feat(scope): subject`), in English.
- No AI attribution of any kind in a commit message or PR description — no `Co-Authored-By` trailer naming a model, no "Generated by" line. A human `Co-Authored-By` for a human co-author is fine. Enforced three times: `.githooks/commit-msg` strips such lines before the commit lands, the squash merge (`repoach review merge`, `scripts/safe_merge.sh`) strips them from the squash body, and CI (`scripts/lint_no_ai_attribution.py`) fails a PR whose commits, title or description still carry one.
- One concern per PR. The review bench re-reads the whole diff, so small is cheaper for everyone, including you.

## What reviewers will hold you to

- The diff matches a spec's acceptance criteria, or is a genuinely minor fix with no spec needed.
- Tests are real: a truthful boundary fake (a fake HTTP transport, a fake CLI executable) is fine; monkeypatching Repoach's own behavior to make a test pass is not.
- Zero inline comments and no `# noqa` in `src/`, `tests/`, `scripts/` — substantive *why* goes in a docstring, well-named identifiers carry the *what*. Checked by `scripts/lint_no_inline_comments.py`.
- No silent `except` — every caught exception is logged or re-raised. Checked by `scripts/lint_no_silent_except.py`.

## Where decisions live

- Product and architecture decisions that are still open live as
  `Owner decisions needed` and `Open Questions` sections inside the
  relevant spec in `docs/specs/` — not in this file, not in an issue
  comment, not in chat history.
- The weekly "first ten users" ritual and its owner-held slot are in
  [`docs/community.md`](docs/community.md).
- The enforcement contact for the [Code of Conduct](CODE_OF_CONDUCT.md)
  is named there, not here.

> **Note on forks:** the self-hosted runner is reserved for
> same-repository pull requests from an actor on the allowlist
> (`vars.REPOACH_ALLOWED_ACTORS`). On a PR from a fork, `CI` and
> `ShellCheck` wait for a maintainer's approval of the workflow run
> (the `all_external_contributors` policy), then run on GitHub-hosted
> `ubuntu-latest`, so their checks report a real result; a PR touching
> `.github/**` is refused by the fork gate
> ([docs/security_posture.md](docs/security_posture.md)). The review
> bench on a fork PR runs only when a maintainer comments
> `/repoach review` (any other comment is a no-op); it works in
> data-only mode, with no auto-fix and no bot auto-merge. A maintainer
> then merges explicitly via `scripts/safe_merge.sh` once CI, review
> and gate are green. Nothing is wrong with your PR in any of these
> cases.

## License

By contributing, you agree that your contributions are licensed under
the [MIT License](LICENSE).
