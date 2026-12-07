# Language support

`SP-UNIVERSAL-GATES` drives this from one data table,
`LANGUAGE_TABLE` in `src/repoach/gates/languages.py`: a language is
detected by extension (or, for an extension-less file, by shebang),
and its files are judged by the verifiers its row names. This page
lists only the languages that have a verifier landed; a language can
be detected by the gate before it reaches this table — see
`CONTRIBUTING.md`'s "Adding a language" section for what landing one
takes.

| language | detected by | lint | test | verifier | status | maintainer |
| --- | --- | --- | --- | --- | --- | --- |
| Python | `.py` | ruff | pytest | `python_syntax`, `python_imports`, `python_house_lint`, `python_docstring` | stable | @jwfaye |
| Go | `.go` | `go vet` | `go test` | `go_vet` | experimental | — |
| Rust | `.rs` | `cargo check` | `cargo test` | `cargo_check` | experimental | — |
| TypeScript | `.ts`, `.tsx`, `.mts`, `.cts` | eslint | vitest | `tsc`, `eslint`, `ts_imports`, `jsdoc` | stable | @jwfaye |

`cargo_check` does not run Cargo by default. `cargo check` compiles and
runs the build scripts and procedural macros of the crate and of every
dependency, so on a reviewed change it executes code the change's
author chose. Without an opt-in the verifier reports `not_applicable`
with that reason and starts nothing. A project opts in by declaring the
command under `[gates].verifier_commands` in `repoach.toml`:

```toml
[gates.verifier_commands]
cargo_check = "cargo check --workspace"
```

An empty string is not an opt-in: the verifier stays skipped.
An opted-in failure blocks the gate unless `cargo_check` is also listed
in `[gates].advisory_verifiers`. `doctor --gates` shows whether the
opt-in is set. The opt-in is read from the `repoach.toml` of the tree
being verified, so verify only a tree whose configuration you are ready
to execute. Promised `cargo test <name>` selectors run the project's
tests, like every other test selector.

Under each declared Python, Go, Rust, Verilog, C or Shell row,
`doctor --gates` prints a `<tool>_install=` line for each standard tool of
that language that is absent from `PATH`.

Every verifier run is capped by `[gates].verifier_timeout_s` (default 600,
always `min` with `[commands].timeout_s`). The project-scoped verifiers
(`go_vet`, `cargo_check`) use the distinct ceiling
`[gates].verifier_timeout_project_scoped_s` (recommended 1800) when
declared, and fall back to `verifier_timeout_s` when the key is absent.

A language proposed with no linter available ships with `lint: none`
and `status: experimental`.
