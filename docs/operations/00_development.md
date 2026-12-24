# Development

## First checkout

Use Node 24, Python 3.11 or later, Docker, `ffmpeg`, `flac`, `metaflac` and `shellcheck`.

```sh
make setup
npx playwright install chromium
make check build
```

`make check build` runs what CI runs. The [Makefile](../../Makefile) lists the commands behind each target, and [15_testing.md](../internals/15_testing.md) says what each suite covers and what only staging can check.

The ingest kit runs on its own; see [kit/README.md](../../kit/README.md).

## Check a local submission

The `cover-test` image stage also runs the [synthetic submission tests](../../tests/submission_test.py). Run `docker build --target cover-test --progress=plain .` with the build dependencies available. The tests supply local provider responses and compare decoded audio at each position.

For a synthetic rehearsal, check that every source file explicitly identifies its edition (`MUSICBRAINZ_ALBUMID`), recording (`MUSICBRAINZ_TRACKID`), disc (`DISCNUMBER`) and position on the disc (`TRACKNUMBER`). Even on a single disc, local submission requires `DISCNUMBER=1` in the file. If the tags also declare disc or track totals, they must match the release. The kit can default the manifest’s disc number to 1 when the tag is absent.

Keep a trusted version 1 kit manifest from that checked source. Pass the source directory, that manifest and a separate local outbox to [`submit_local`](../../container/submission.py) under the fixture providers. After interruption, repeat the call with the original manifest. Regenerating it from changed files would lose the evidence needed to detect a swap. If the album was refused before any track was prepared, correct the source and pass a new manifest. Resume checks cached copies for damage and prepares them again if the provider tags or artwork have changed. Only the completed release directory counts as a submission. `submit_local` marks its working files for one list of source files in one outbox, and cleanup deletes only files with that mark. It keeps the files of any other submission or earlier version. The mark depends on the outbox path and on `.lock`. If you move the outbox or delete `.lock` before an album is delivered, the next call prepares the album again and keeps the old files. If `.lock` is a link or holds other data, the call refuses the album and changes nothing. Check that no other call is running, move `.lock` out of the outbox and repeat the call. If `.<release>.pending` or a `.<release>.*.work` folder stays in the outbox after delivery, check its files before you delete it. If a call refuses the album because of a file in `.<release>.pending`, move that folder out of the outbox and repeat the call. Keep the outbox on a Linux file system that supports `O_TMPFILE`, such as ext4, XFS, Btrfs or tmpfs. The HTTP service stays in `prep-only` mode and wipes scratch as usual.

Before you go back to a version of `submit_local` without these marks, move every `.<release>.pending` folder out of the outbox and keep the whole folder. The older version refuses an album if the folder has two prepared copies of one track, and it deletes the whole folder after a delivery. You can move the folder back when you return to this version.

## Let the pull request workflows start

**PR Vouch** and **PR Limits** run on `pull_request_target`. GitHub [blocks that event in public repositories by default](https://docs.github.com/en/actions/reference/security/securely-using-pull_request_target#default-policy-for-pull_request_target). This repository therefore needs one active Actions policy for each file. The policies are repository settings, so a checkout does not contain them. A repository admin manages them under **Settings > Actions > Policies**.

| Policy | Workflow path | Allowed events |
| --- | --- | --- |
| `39646` | `.github/workflows/pr-vouch.yml` | `pull_request_target`, `issue_comment`, `push` |
| `39647` | `.github/workflows/pr-limits.yml` | `pull_request_target`, `schedule`, `workflow_dispatch` |

Each list must match the `on:` block of its file, because the policy blocks every event that it does not list. When you add a trigger or rename one of these files, update its policy too. Keep each policy on its one file so that no other workflow gains `pull_request_target`.

### Diagnose a run with zero jobs

A blocked run ends in `startup_failure` with zero jobs and no log. The required `Check` job still passes, because CI runs on `pull_request`. Look for the blocked runs directly:

```sh
gh run list --workflow pr-vouch.yml --event pull_request_target --limit 5
gh run list --workflow pr-limits.yml --event pull_request_target --limit 5
gh api 'repos/{owner}/{repo}/actions/runs/<run-id>/jobs' --jq .total_count
```

`gh run view` blames "a workflow file issue" for these runs. Open the run page in a browser instead. If the page says "GitHub restricts `pull_request_target` on public repositories by default", no active policy allows the event for that file. Compare the policies with the table:

```sh
gh api 'repos/{owner}/{repo}/actions/policies/39646' --jq '{enforcement, conditions, rules}'
gh api 'repos/{owner}/{repo}/actions/policies/39647' --jq '{enforcement, conditions, rules}'
```

### Verify on a new pull request

After you correct a policy, open a new pull request. GitHub rejects a re-run of a `startup_failure` run. A push to an existing pull request starts only PR Vouch, because PR Limits listens for `opened` and `reopened`. A scheduled run or a `/recheck-vouch` comment uses a different event and proves nothing about `pull_request_target`.

On the new pull request, check these results:

- **PR Vouch** passes `Collect PR targets` and `Label PR <number>`, and the pull request has one `vouch:` label.
- **PR Limits** passes `Open PR limit` and skips `Conflict and close windows`.
