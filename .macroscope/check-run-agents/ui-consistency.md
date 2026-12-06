---
title: UI Consistency
include:
  - "public/**"
---

# UI consistency review

Review only the changed lines.

- Colours and spacing come from `public/style.css`; no inline styles or new stylesheets.
- Every state (uploading, preparing, needs review, failed, done) shows text, not colour alone.
- Controls are reachable by keyboard and labels match the visible text.
- No external scripts, fonts or trackers: the page is served from Worker assets behind Access.
