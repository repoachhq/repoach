---
id: SP-SAFE-MERGE-FORK-ISOLATION
version: 0.1
status: approved
author: you
created: 2026-12-11
updated: 2026-12-11
title: "Safe merge fork isolation — data-only review, match-head-commit, no delete-branch"

owns:
  code:
    - scripts/safe_merge.sh
    - tests/unit/test_safe_merge_fork.py
  resources: []

depends_on:
  - SP-SAFE-MERGE-NAMES-AN-ALREADY-MERGED-PR
  - SP-CONVENTIONS-GATE
---

## Summary

Explicit safe refusal for forks pending trusted runtime, strict Boolean JSON, coherent snapshots/head pinning same-repo. Real acceptance selectors in tests/unit/test_safe_merge_fork.py.

## Failure scenarios

- Untrusted fork detected -> Refusal of merge
- Inconsistent JSON format -> Refusal of merge
- Snapshot mismatch -> Refusal of merge

## Architecture Impact

- Adds dependency: SP-SAFE-MERGE-FORK-ISOLATION -> SP-SAFE-MERGE-NAMES-AN-ALREADY-MERGED-PR (Ensures naming conventions are followed)
- Adds dependency: SP-SAFE-MERGE-FORK-ISOLATION -> SP-CONVENTIONS-GATE (Ensures adherence to architectural conventions)
