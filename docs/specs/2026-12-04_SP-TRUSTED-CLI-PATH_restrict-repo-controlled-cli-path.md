---
id: SP-TRUSTED-CLI-PATH
title: Restrict repository-controlled cli_path for all CLI provider kinds
version: 0.1.0
status: approved
author: agent
created: 2026-12-04
updated: 2026-12-04

owns:
  code: [tests/unit/test_trusted_cli_path.py]
  resources: []

depends_on: [SP-UNIVERSAL-PROVIDERS, SP-DIRECT-ANTIGRAVITY-ROUTE]
provides_to: []

constraints: {}
---

# Restrict repository-controlled cli_path for all CLI provider kinds

## Context

`repoach.toml` is repository content versioned in the project under review.
A pull request under review can modify `repoach.toml` to set `[provider].cli_path`.
Both `claude_code` and `antigravity` run local CLI executables (`claude` and `agy`).
In #361, `antigravity_cli` was hardened against relative paths and paths inside the repository,
because `shutil.which` resolves relative paths against the process `cwd` (often the repository checkout under review),
and self-hosted CI runner checkout paths are predictable.

However, `claude_code` remained vulnerable: `claude_cli` accepted any `[provider].cli_path`
from `repoach.toml`, permitting an untrusted pull request to commit a malicious script at
`./tools/claude` or an absolute path inside the runner checkout and have it executed during
`repoach doctor` or review runs with review credentials.

Issue #362 standardises this trust boundary across all CLI provider kinds.

## Goals

- G1: Enforce a uniform repository-trust policy across all CLI provider kinds (`claude_code`, `antigravity`).
- G2: When `cli_path` comes from `repoach.toml` (`[provider].cli_path`):
  - It MUST be an absolute path: relative paths raise `ProviderConfigError` naming `[provider].cli_path`.
  - It MUST NOT point inside the repository root (`route.root.resolve()`), symlinks followed: paths resolving inside raise `ProviderConfigError` naming `[provider].cli_path`.
- G3: When `cli_path` comes from the operator's environment (`REPOACH_CLAUDE_CODE_CLI_PATH`, `REPOACH_ANTIGRAVITY_CLI_PATH`) or CLI flags, it is trusted: relative paths and paths inside the workspace are permitted if the operator configured them.
- G4: Consolidate CLI resolution in `src/repoach/providers/select.py` via a shared helper `_trusted_cli_path` so `claude_cli` and `antigravity_cli` share the identical security boundary without drift.

## Non-Goals

- NG1: No change to API-based in-process providers (`anthropic`, `gemini`, `openai_compatible`, `gateway`).
- NG2: No change to transport-level execution or session sandboxing.

## Acceptance Criteria

- [x] AC1: `pytest -q tests/unit/test_trusted_cli_path.py::test_claude_cli_refuses_a_relative_toml_cli_path` — `claude_cli` raises `ProviderConfigError` naming `[provider].cli_path` when `repoach.toml` specifies a relative `cli_path`, while the same relative value in `REPOACH_CLAUDE_CODE_CLI_PATH` resolves to that file.
- [x] AC2: `pytest -q tests/unit/test_trusted_cli_path.py::test_claude_cli_refuses_a_toml_cli_path_inside_the_repository` — `claude_cli` raises `ProviderConfigError` naming `[provider].cli_path` and saying it must not point inside the repository when `repoach.toml` specifies an absolute path into `route.root` (or a symlink outside pointing inside).
- [x] AC3: `pytest -q tests/unit/test_trusted_cli_path.py::test_claude_cli_accepts_an_absolute_toml_cli_path_outside_the_repository` — an absolute `[provider].cli_path` outside `route.root` resolves to that executable.
- [x] AC4: `pytest -q tests/unit/test_trusted_cli_path.py::test_antigravity_cli_uses_shared_security_policy` — `antigravity_cli` uses the shared `_trusted_cli_path` policy and rejects relative and inside-repo paths from `repoach.toml`.
