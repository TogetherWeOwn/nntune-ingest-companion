---
title: Project Conventions
model: gpt-6-1-sol
reasoning: low
input: incremental
tools:
  - browse_code
  - modify_pr
include:
  - "worker/**"
  - "public/**"
  - "container/**"
  - "kit/**"
  - "scripts/**"
exclude:
  - "tests/**"
requires:
  - Check
maxBudgetPerRun: 5
maxBudgetPerPR: 25
conclusion: neutral
showToolCalls: true
---

# Project conventions review

TODO(owner): the conventions a reviewer agent must enforce, one bullet each.
