# NNTune Ingest Companion

NNTune Ingest Companion is the Access-gated drop box that prepares one FLAC album at a time for NNTune: a Cloudflare Worker (`worker/`, `public/`) in front of a Python preparation container (`container/`), plus the local ingest kit (`kit/`). It runs in `prep-only` mode and has no NNTune DB, KV or KEK bindings.


## What makes NNTune Ingest Companion special?

- **Only the team gets in.** Cloudflare Access is verified on every request, static assets included.
- **Nothing is kept.** Scratch is wiped on every exit path: success, `needs-review`, failure, cancel, expiry and restart.
- **Tags are right.** An album leaves only when `flac -t`, the MusicBrainz match and the final tag checks all pass.
- **Cheap to run.** One shared container that stops when idle; a cost improvement that is worth doing is done now.

## A note from Ricky

I like ambitious ideas, simple systems, and software that feels obvious. Do not preserve complexity just because it already exists. Do not introduce machinery because it looks architecturally impressive. Understand the real constraint, then fight for the smallest model that makes the correct behavior unsurprising.

Channel both "measure twice, cut once" and "yagni". Fight scope creep. Try to honor the dev's intent in both a minimal and realistic fashion.

The rest of this document is meant to help you navigate the codebase and make changes effectively. Think of these instructions less as "hard rules", more as "good defaults". The developer's preferences should be able to override anything here.

Of note: Most NNTune Ingest Companion changes come from AI agents running in T3 Code on a shared machine that also runs other projects' dev servers and agents. Be careful with processes, ports and data that are not yours. When you find a problem, fix its cause instead of working around it, and write code the next agent can read and change safely.

## Terminology

Say operator for a team member using the drop box or the CLI, and we, us or maintainers for Ricky and the agents building the companion.
- Domain terms (batch, track, prepare, scratch, `prep-only`, staging run): [00_glossary.md](docs/internals/00_glossary.md).

## The ways to hurt yourself

1. **Killing by pattern.** Never `pkill -f`, `pgrep | kill`, or `kill` a PID you found by matching a name, path, or worktree string. Your own agent process has this worktree's path in its argv, and this machine runs several other dev servers at once. Kill only a PID you captured at spawn, or the owner of your port from `ss -H -ltnp` after confirming `/proc/<pid>/cwd` is your worktree.
1. **Reaching into NNTune.** Never share a library with NNTune. Publishing goes through NNTune's ingest API as an ordinary client.

## Rules and their checks

When you are corrected, add a check first, then its row.

| Rule | Enforced by |
| ---- | ----------- |
| Access is verified on every request, static assets included | `tests/worker.test.js` |
| Access assertions and cookies never reach the container, and error bodies never carry upstream detail | `tests/worker.test.js` |
| Scratch is wiped before every outcome and on restart, and pipeline tools keep their state in it | `tests/integration.test.js`, `tests/validator_test.py` |
| Cover art comes only from the Cover Art Archive over HTTPS, size-bounded, as a JPEG or PNG of at most 1000 px | `tests/cover_test.py` (`cover-test` image stage) |
| The validator reads a bounded FLAC prefix and rejects malformed metadata | `tests/validator_test.py` |
| The kit's beets import never guesses a match and never clears MusicBrainz IDs | `tests/validator_test.py` |
| Production promotes only a smoke-tested staging run from `main`, and fails closed without a redeployable rollback target | `.github/scripts/release.test.cjs` |
| Bind only the assets and the container, never an NNTune DB, KV or KEK | `ci/wrangler-guard.py` |
| Staging and production differ only in name and route | `ci/wrangler-guard.py` |
| Python images stay on trixie, pinned by digest, and `kit/Dockerfile` uses the tested runtime base | `ci/pqc-tls-guard.sh` |
| `ci/t3-pqc-tls-guard` stays a verbatim copy of the fleet guard | sha256 pin in `ci/pqc-tls-guard.sh` |
| Shell scripts pass shellcheck | `make lint` |
| No audio files are committed | `make lint` |
| Tests never call AcoustID, MusicBrainz or Cover Art Archive | `tests/fixture/sitecustomize.py` |
| The CLI uses only the Python standard library | `make test` runs its test with `python3 -I -S` |
| Headers and error fields the Worker adds are in `docs/api.md` | `tests/worker.test.js` |

Nothing enforces the rest of this file yet: API changes reaching the CLI and the page, validator changes working in both the kit and the container, and the process, port and deploy rules.

## Hit every surface

The most common defect in this repo is a change that works on the path you tested and is missing everywhere else. Before calling user-facing work done, walk this list and say which entries applied:

- **API shape.** A Worker or container API change also lands in [docs/api.md](docs/api.md), the CLI (`scripts/dropbox-client.py`) and the page (`public/app.js`).
- **Validator.** `kit/nntune-validate-flac.py` runs both in the kit and in the container (copied by `Dockerfile`); check both uses.

- **Docs.** Check whether the change makes existing guidance inaccurate. Follow [Documentation](#documentation).

## Dev servers and test data

See [00_development.md](docs/operations/00_development.md) for setup, local tests and the Docker image. Agent-specific rules:

- **Never deploy.** Releases are dispatched by a maintainer from `main` ([release runbook](docs/operations/03_release.md)); do not run `wrangler deploy` without `--dry-run`.
- **Process lifecycle:** Start dev servers, and builds from your own shell so they exit with your session—never detach with `systemd-run`, `nohup`, `setsid`, or `tmux` unless asked. Stop background tasks with your harness's own stop.
- **Ports:** other projects' dev servers share this machine. Check a port is free with `ss -H -ltnp` before you bind it, and never take one another process holds.
- **Extra checkouts:** Put `git worktree add` next to this worktree, not in `/tmp`, and remove it when done.

## Verifying

- Before you push, run `make fmt lint typecheck` and the narrowest `make test` target that covers what you touched. **Do not run repo-wide or full-matrix checks** unless asked—CI owns the full suite.
- Iterate with `node --test tests/<file>.test.js` or `python3 tests/<file>_test.py` and `make typecheck`.
- Proof of a fix is not automatically a permanent test: commit a new test only when it clears the keep bar in [15_testing.md](docs/internals/15_testing.md) (zero new tests is valid, and almost never add a new standalone test file for a single bug fix). Follow [15_testing.md](docs/internals/15_testing.md).
- Give user-visible user-facing changes one integrated pass in a real client: `test-dropbox` (primary agent only; subagents do not launch dev servers). Inspect the rendered result and walk the flow as a user using the feature—checking layout, visual hierarchy, and ergonomics—and fix anything rough until you are satisfied before handing back. Report the integration test output and, when a staging release ran, its smoke result.

## Pull requests

- Never make a PR unless the developer explicitly asks you to do so.
- Conventional commit titles, plain language: `fix(dropbox): keep the review timer after a retry`.
- Body: the problem in a sentence or two, then how you fixed it. In Verification, list your proof (including ephemeral repro output or captures); `Tests kept: none` is normal when a fix does not clear the keep bar. End with the model and harness that did the work.
- UI changes need before/after images; motion or timing needs a short video. Upload PR evidence to GitHub—never commit PR-only screenshots or assets.
- One request is one PR. Split only when asked. Outside contributions follow [CONTRIBUTING.md](CONTRIBUTING.md#one-problem).
- When babysitting: watch the PR with your forge tooling and end your turn. Do not poll or sleep. Verify each bot finding against the source, fix real ones, dismiss false positives with a written reason. Stay quiet when nothing is new; stop when bots are green on the latest commit.

## Documentation

Most code changes do not need an internal documentation change. Agents can read the code.

- `docs/internals/` is for architectural decisions and their reasons, constraints that span components, and implementation traps that are hard to discover from the source. Before adding a paragraph, ask what a maintainer would get wrong without it. If reading the relevant code answers the question, leave it out.
- Do not document every feature, enumerate fields, methods, constants, timeouts, or migration numbers, narrate control flow, maintain file catalogs, or append PR summaries. Anything that can drift will drift; types, tests, and code already record the implementation. The glossary defines shared vocabulary; it is not a feature index.
- Use an internal doc when the reasoning crosses boundaries or needs context the code cannot carry well. Link to the relevant source instead of copying it.
- When a documented decision or constraint changes, rewrite or remove the affected text. Do not append another account of the new behavior. A new internal page needs a distinct, durable reason to exist.
- `docs/user/` helps users accomplish tasks in the shipped product's voice, without implementation details or contributor tooling. Focus on what a feature does, how to start, and anything unintuitive—not descriptions of buttons, layouts, or UI tweaks.
- `docs/operations/` holds maintainer setup, release, and debugging runbooks. Keep end-user server instructions in `docs/user/`.

## Plans and work artifacts

- Do not commit implementation plans, research notes, or agent scratch files (keep temporary material outside the worktree).
- Track active maintainer work in its GitHub issue or project item; external proposals belong in Ideas discussions. A merged PR is the implementation record.

## Where code lives

- `worker/front-door.js` verifies Access, routes `/api/*` and serves assets; `worker/index.js` only defines `DropBoxContainer`.
- `scripts/dropbox-client.py` is the operators' service-token CLI, not dev tooling.


### Internal docs by area

Read the matching doc before changing code in that area; code review enforces them.

| Area | Read first |
| ---- | ---------- |
| Architecture | [00_glossary.md](docs/internals/00_glossary.md), [01_architecture.md](docs/internals/01_architecture.md) |
| Worker and API | [docs/api.md](docs/api.md) |
| Release and rollback | [03_release.md](docs/operations/03_release.md) |
| Testing | [15_testing.md](docs/internals/15_testing.md) |

## Taste

- Complexity belongs in the container's preparation steps. The Worker verifies Access, routes and streams; it never inspects audio.
- Inferred types over annotations where the language allows it. Escape hatches around the type system are the enemy.
- Security matters, but do not over-index on dev-mode or maintainer-only features. Read [SECURITY.md](SECURITY.md) before auditing or triaging reports.
- If a rule here fights the task in front of you, say so loudly and get a human sign-off before breaking it.
