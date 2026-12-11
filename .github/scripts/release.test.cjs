const assert = require("node:assert/strict");
const { spawnSync } = require("node:child_process");
const {
  chmodSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} = require("node:fs");
const { tmpdir } = require("node:os");
const { join } = require("node:path");
const { test } = require("node:test");

const workflow = readFileSync(
  join(__dirname, "..", "workflows", "release.yml"),
  "utf8",
);
const proven = [
  "Build and push candidate",
  "Wait for the container rollout",
  "Prepare a synthetic album in the container",
];
const repo = "repos/o/r";
const staged = "a".repeat(40);
const main = "b".repeat(40);
const runs = `${repo}/actions/workflows/release.yml/runs?branch=main&event=workflow_dispatch&status=success&per_page=100`;

function runName(target, stagingRun) {
  const name = /^run-name: (.*)$/m
    .exec(workflow)[1]
    .replace("${{ inputs.target }}", target)
    .replace(
      /\$\{\{ inputs\.staging_run && format\('([^']*)', inputs\.staging_run\) \|\| '' \}\}/,
      (_, format) => (stagingRun ? format.replace("{0}", stagingRun) : ""),
    );
  assert.doesNotMatch(name, /\$\{\{/, "runName() must render run-name");
  return name;
}

function resolver() {
  const lines = workflow
    .split("      - name: Resolve the release commit\n")[1]
    .split("\n");
  const start = lines.indexOf("        run: |") + 1;
  const end = lines.findIndex(
    (line, i) => i >= start && line !== "" && !line.startsWith(" ".repeat(10)),
  );
  return lines
    .slice(start, end)
    .map((line) => line.slice(10))
    .join("\n");
}

const shell = /^ {4}defaults:\n {6}run:\n {8}shell: bash$/m.test(workflow)
  ? ["--noprofile", "--norc", "-eo", "pipefail"]
  : ["-e"];

function days(n) {
  return new Date(Date.now() + n * 864e5).toISOString().replace(/\.\d+Z$/, "Z");
}

function stagingRun(steps = proven.map((name) => [name, "success"])) {
  const run = {
    path: ".github/workflows/release.yml",
    head_branch: "main",
    event: "workflow_dispatch",
    conclusion: "success",
    head_sha: staged,
  };
  const jobs = {
    total_count: 1,
    jobs: [
      { steps: steps.map(([name, conclusion]) => ({ name, conclusion })) },
    ],
  };
  return {
    [`${repo}/actions/runs/200`]: run,
    [`${repo}/actions/runs/200/attempts/1`]: run,
    [`${repo}/actions/runs/200/jobs`]: jobs,
    [`${repo}/actions/runs/200/attempts/1/jobs`]: jobs,
  };
}

function resolve({ api = {}, env = {} } = {}) {
  const dir = mkdtempSync(join(tmpdir(), "release-test-"));
  try {
    const responses = {
      ...stagingRun(),
      [`${repo}/compare/${staged}...${main}`]: { status: "ahead" },
      [`${repo}/actions/runs/200/artifacts`]: {
        artifacts: [{ id: 7, name: "dropbox-staging-image", expired: false }],
      },
      [`${repo}/actions/artifacts/7/zip`]: "zip",
      [runs]: {
        workflow_runs: [
          { display_title: runName("staging") },
          { display_title: runName("production", "100") },
        ],
      },
      [`${repo}/actions/runs/100/artifacts`]: {
        artifacts: [
          {
            name: "dropbox-staging-image",
            expired: false,
            expires_at: days(30),
          },
        ],
      },
      ...api,
    };
    writeFileSync(join(dir, "api.json"), JSON.stringify(responses));
    writeFileSync(
      join(dir, "gh"),
      `#!/usr/bin/env node
const body = require(${JSON.stringify(join(dir, "api.json"))})[process.argv[3]];
if (process.argv[2] !== "api" || body == null) {
  console.error("gh: Not Found (HTTP 404)");
  process.exit(1);
}
process.stdout.write(typeof body === "string" ? body : JSON.stringify(body));
`,
    );
    writeFileSync(
      join(dir, "unzip"),
      `#!/bin/sh\necho registry.example/dropbox@sha256:${"c".repeat(64)}\n`,
    );
    chmodSync(join(dir, "gh"), 0o755);
    chmodSync(join(dir, "unzip"), 0o755);
    writeFileSync(join(dir, "resolve.sh"), resolver());
    const result = spawnSync("bash", [...shell, join(dir, "resolve.sh")], {
      encoding: "utf8",
      env: {
        PATH: `${dir}:${process.env.PATH}`,
        TARGET: "production",
        GITHUB_RUN_ATTEMPT: "1",
        STAGING_RUN: "200",
        OFFLINE_ROLLBACK_OK: "false",
        GITHUB_REPOSITORY: "o/r",
        GITHUB_SHA: main,
        RUNNER_TEMP: dir,
        GITHUB_OUTPUT: join(dir, "output"),
        GITHUB_STEP_SUMMARY: join(dir, "summary"),
        ...env,
      },
    });
    const read = (file) => {
      try {
        return readFileSync(join(dir, file), "utf8");
      } catch {
        return "";
      }
    };
    return {
      status: result.status,
      stderr: result.stderr,
      output: read("output"),
      summary: read("summary"),
      image: read("dropbox-image"),
    };
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

test("release: production promotes a proven staging run and names its rollback", () => {
  const release = resolve();
  assert.equal(release.status, 0, release.stderr);
  assert.equal(release.output, `sha=${staged}\n`);
  assert.match(release.image, /@sha256:[0-9a-f]{64}$/m);
  assert.match(release.summary, /staging_run=100 /);
});

test("release: a re-run is refused", () => {
  assert.notEqual(resolve({ env: { GITHUB_RUN_ATTEMPT: "2" } }).status, 0);
});

test("release: production refuses a staging run it cannot trust", () => {
  const unproven = Object.fromEntries(
    proven.map((step) => [
      `${step} did not pass`,
      stagingRun(
        proven.map((name) => [name, name === step ? "skipped" : "success"]),
      ),
    ]),
  );
  const cases = {
    ...unproven,
    "only a later attempt passed": {
      [`${repo}/actions/runs/200/attempts/1`]: {
        ...stagingRun()[`${repo}/actions/runs/200`],
        conclusion: "failure",
      },
    },
    "the staged commit is not on main": {
      [`${repo}/compare/${staged}...${main}`]: { status: "diverged" },
    },
    "two image records": {
      [`${repo}/actions/runs/200/artifacts`]: {
        artifacts: [7, 8].map((id) => ({
          id,
          name: "dropbox-staging-image",
          expired: false,
        })),
      },
    },
    "an expired image record": {
      [`${repo}/actions/runs/200/artifacts`]: {
        artifacts: [{ id: 7, name: "dropbox-staging-image", expired: true }],
      },
    },
  };
  for (const [name, api] of Object.entries(cases)) {
    assert.notEqual(resolve({ api }).status, 0, name);
  }
});

test("release: production fails closed without a rollback target", () => {
  const noRelease = { [runs]: { workflow_runs: [] } };
  const expiring = {
    [`${repo}/actions/runs/100/artifacts`]: {
      artifacts: [
        {
          name: "dropbox-staging-image",
          expired: false,
          expires_at: days(0.5),
        },
      ],
    },
  };
  const unreadable = { [`${repo}/actions/runs/100/artifacts`]: null };
  const offline = { OFFLINE_ROLLBACK_OK: "true" };

  assert.notEqual(resolve({ api: noRelease, env: offline }).status, 0);
  assert.notEqual(resolve({ api: expiring }).status, 0);
  assert.notEqual(resolve({ api: unreadable, env: offline }).status, 0);
  const accepted = resolve({ api: expiring, env: offline });
  assert.equal(accepted.status, 0, accepted.stderr);
  assert.match(accepted.summary, /offline rollback/);
});
