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

- Every Worker route, static assets included, verifies the Access JWT before doing anything else.
- Every exit path of a preparation wipes the album scratch directory and the beets DB.
- No NNTune DB, KV or KEK binding, and no code shared with NNTune.
- A Worker or container API change updates `docs/api.md`, `scripts/dropbox-client.py` and `public/app.js` together.
- `Dockerfile` and `kit/Dockerfile` keep the same Python base; the validator change works in both the kit and the container.
- The `staging` and `production` blocks in `wrangler.toml` stay in step.
- Tests use generated FLACs and fixture responses only.
