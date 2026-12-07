---
id: SP-DOCTOR-INSTALL-HINTS
title: Install hints for missing tools in doctor
version: 0.3
status: approved
author: agent
created: 2026-11-29
updated: 2026-12-06

owns:
  code: []
  resources: []

depends_on: [SP-UNIVERSAL-GATES]
provides_to: []

constraints: {}
---

# Install hints for missing tools in doctor

## Intent

Help developers install the tools needed to run the checks of any declared language by printing actionable guidance in `repoach doctor --gates`.

## Context

Doctor already uses lockfiles to suggest Node dependency installation. It reports the configured languages even when a language has no registered verifier. See [#226](https://github.com/repoachhq/repoach/issues/226), which asks for a hint next to every missing-binary row, not only Node's.

## Goals

- G1: Show installation guidance for the missing standard tool of every language family keyed in the hint table (`_TOOLCHAIN_INSTALL_HINTS`, ordered like `LANGUAGE_TABLE`): Python (`ruff`, `pytest`), Go (`go`), Rust (`cargo`), Verilog (`verilator`), C (`gcc`), Shell (`bash`, `shellcheck`) alongside their declared language rows.
- G2: Show guidance only when the relevant executable is absent on `PATH`.

## Non-Goals

Installing software automatically or changing the verifier outcomes.

## Assumptions

The documented toolchain is the standard one for the declared language. A project can install the tool with its own package manager.

## Interface

`repoach doctor --gates` prints an install hint below the declared language row for each missing standard tool.

## Behavior

### Nominal

For each declared language, check its standard executables on `PATH` and print a hint for each absent executable. TypeScript/JavaScript verifier binaries (`tsc`, `eslint`) resolve through `node_modules/.bin`, so they stay covered by the lockfile-based Node hint instead of a `PATH` entry.

### Edge cases

Omit hints for tools already on `PATH` and languages the project did not declare. Keep Node’s existing lockfile-based hint.

### Failure scenarios

Doctor succeeds when tools are missing and reports the information as guidance.

## Architecture Impact

This spec extends the verifier and language contracts owned by SP-UNIVERSAL-GATES.

## Acceptance Criteria

- [ ] AC1: Doctor shows hints for absent Python, Go, and Rust tools and omits hints for tools found on PATH. `tests/unit/test_doctor_node_install_hint.py::test_doctor_gates_hints_for_missing_toolchains`
- [ ] AC2: Doctor omits hints for languages the project did not declare. `tests/unit/test_doctor_node_install_hint.py::test_doctor_gates_omits_hints_for_undeclared_languages`
- [ ] AC3: The existing Node install hint still uses the package lockfile. `tests/unit/test_doctor_node_install_hint.py::test_doctor_gates_prints_one_install_line`
- [ ] AC4: Doctor shows hints for absent Shell, C, and Verilog tools (`bash`, `shellcheck`, `gcc`, `verilator`) and omits them once on `PATH`. `tests/unit/test_doctor_node_install_hint.py::test_doctor_gates_hints_for_missing_shell_c_verilog_tools`
- [ ] AC5: The hint table pins one `(binary, install hint)` pair per standard tool of each language family when `PATH` is empty. `tests/unit/test_doctor_node_install_hint.py::test_missing_toolchain_install_hints_pins_every_language_family`

## Open Questions
