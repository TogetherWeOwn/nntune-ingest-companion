---
title: Test Signal
model: gpt-6-1-terra
reasoning: medium
input: incremental
tools:
  - browse_code
  - modify_pr
# An explicit include overrides ignore.md, which skips test files for every other check.
include:
  - "tests/**"
exclude:
  - ".repos/**"
requires:
  - Check
maxBudgetPerRun: 1
maxBudgetPerPR: 5
conclusion: neutral
---

# Test signal review

Review only the tests this pull request adds or grows. Tests it moves, renames, or deletes are not findings. Read `docs/internals/15_testing.md` (`## What to test`) first and hold new tests to it.

A new test earns permanent CI cost only when **both** hold:

1. It catches a realistic regression that syntax checks, shellcheck, the PQC TLS guard, and existing tests miss.
2. Normal users would hit it and we would drop work to hotfix it — **or** it guards a high-consequence area (security/permissions/secrets, data loss/corruption, protocol correctness, migrations, or a documented perf/budget guard) or a new module's core behavior.

Flag and ask to delete, trim, fold, or move down a layer:

- **Project edges**: Access verification and batch ownership, scratch wiping before every outcome, chunk ordering and SHA-256 checks, and the release workflow's promotion checks.

Leave `All clear` when nothing above applies.

Post each finding as a brief inline comment on the new test with one concrete fix. Ask only for fewer or smaller tests, never for more coverage.

When there are no findings, make the entire final response exactly `All clear` on one line with nothing else.
