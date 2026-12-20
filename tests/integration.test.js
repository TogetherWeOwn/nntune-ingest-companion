import assert from "node:assert/strict";
import { execFile, execFileSync, spawn } from "node:child_process";
import { createHash, randomUUID } from "node:crypto";
import {
  cp,
  mkdir,
  mkdtemp,
  readFile,
  rm,
  stat,
  symlink,
  writeFile,
} from "node:fs/promises";
import { connect, createServer } from "node:net";
import { tmpdir } from "node:os";
import { createInterface } from "node:readline";
import { promisify } from "node:util";
import { join } from "node:path";
import test from "node:test";
import { chromium } from "playwright";
import { unstable_startWorker } from "wrangler";
import {
  accessFixture,
  audience,
  issuer,
  serviceClientId,
} from "./access-fixture.js";

const chunkBytes = 32 * 1024 * 1024;
const containerCommand = (...args) =>
  execFileSync("docker", args, { encoding: "utf8" }).trim();

async function fixtureFiles(directory) {
  for (const name of [
    "worker",
    "public",
    "container",
    "kit",
    ".dockerignore",
  ]) {
    await cp(name, join(directory, name), { recursive: true });
  }
  await symlink(
    join(process.cwd(), "node_modules"),
    join(directory, "node_modules"),
  );
  await cp("tests/fixture", join(directory, "fixture"), { recursive: true });
  const dockerfile = await readFile("Dockerfile", "utf8");
  await writeFile(
    join(directory, "Dockerfile"),
    dockerfile +
      `
COPY fixture/sitecustomize.py /fixture/sitecustomize.py
ENV PYTHONPATH=/fixture
`,
  );
  const ignore = await readFile(".dockerignore", "utf8");
  await writeFile(
    join(directory, ".dockerignore"),
    ignore + "!fixture/\n!fixture/sitecustomize.py\n",
  );
}

async function fixtureWorker(directory, keys, backend) {
  const config = await readFile("wrangler.toml", "utf8");
  await writeFile(
    join(directory, "wrangler.toml"),
    config.replace('main = "worker/index.js"', 'main = "worker/fixture.js"') +
      `

[env.staging.vars]
ACCESS_ISSUER = "${issuer}"
ACCESS_AUD = "${audience}"
FIXTURE_BACKEND = "${backend}"
`,
  );
  await writeFile(
    join(directory, "worker/fixture.js"),
    `
import { DurableObject } from "cloudflare:workers";
import { createLocalJWKSet } from "jose";
import { createFrontDoor } from "./front-door.js";
export class DropBoxContainer extends DurableObject {
  fetch(request) {
    return fetch(this.env.FIXTURE_BACKEND + new URL(request.url).pathname, request);
  }
}
export default { fetch: createFrontDoor(() => createLocalJWKSet(${JSON.stringify({ keys })})) };
`,
  );
  return unstable_startWorker({
    config: join(directory, "wrangler.toml"),
    env: "staging",
    dev: {
      remote: false,
      enableContainers: false,
      persist: false,
      server: { hostname: "127.0.0.1", port: 0 },
    },
    sendMetrics: false,
  });
}

async function startContainer(id) {
  const child = spawn("docker", ["start", "-a", id], {
    stdio: ["ignore", "pipe", "inherit"],
  });
  await new Promise((resolve, reject) => {
    const lines = createInterface({ input: child.stdout });
    const timer = setTimeout(() => {
      lines.close();
      reject(new Error("Timed out starting the Docker fixture."));
    }, 45_000);
    lines.once("line", (line) => {
      clearTimeout(timer);
      lines.close();
      if (line === "Drop box ready.") resolve();
      else reject(new Error(line));
    });
    child.once("error", reject);
    child.once("exit", (code) => {
      clearTimeout(timer);
      reject(new Error(`Docker fixture stopped with exit code ${code}.`));
    });
  });
}

// Sits between the Worker and the container so a test can cut or delay one request.
async function faultProxy(port) {
  let fault;
  const sockets = new Set();
  const proxy = createServer((worker) => {
    const container = connect(port, "127.0.0.1");
    for (const socket of [worker, container]) {
      sockets.add(socket);
      socket.on("error", () => {});
      socket.on("close", () => sockets.delete(socket));
    }
    let held;
    worker.on("data", (data) => {
      if (!held && fault?.request.test(data.toString("latin1", 0, 200)))
        held = Buffer.alloc(0);
      if (!held) return container.write(data);
      held = Buffer.concat([held, data]);
      const body = held.indexOf("\r\n\r\n") + 4;
      if (body < 4 || body === held.length || !fault) return;
      const { whole, released, arrived, ended } = fault;
      const head = held.toString("latin1", 0, body);
      const [, length] = /content-length: (\d+)/i.exec(head);
      if (whole && held.length < body + +length) return;
      fault = undefined;
      container.on("close", ended);
      arrived?.();
      if (!whole) container.write(held.subarray(0, -1));
      void released.then(() => {
        if (whole) return container.write(held);
        container.end();
        worker.destroy();
      });
    });
    container.on("data", (data) => worker.write(data));
    container.on("end", () => worker.end());
    // The client may leave while the test still holds its request open.
    worker.on("end", () => held || container.end());
  });
  await new Promise((resolve) => proxy.listen(0, "127.0.0.1", resolve));
  return {
    origin: "http://127.0.0.1:" + proxy.address().port,
    // Resolves once the container has finished with the request that was cut.
    cutNext: (request, released = Promise.resolve()) =>
      new Promise((ended) => {
        fault = { request, released, ended };
      }),
    // Keeps a complete request back until the test releases it.
    delayNext: (request) => {
      const delayed = {};
      const released = new Promise((resolve) => (delayed.release = resolve));
      delayed.arrived = new Promise((arrived) => {
        delayed.ended = new Promise((ended) => {
          fault = { request, whole: true, released, arrived, ended };
        });
      });
      return delayed;
    },
    close: () => {
      for (const socket of sockets) socket.destroy();
      proxy.close();
    },
  };
}

// The CLI accepts only HTTPS origins, and Access adds the assertion at the edge.
const cliUpload = `
import importlib.util, sys
spec = importlib.util.spec_from_file_location("cli", "scripts/dropbox-client.py")
cli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cli)
origin, assertion, client_id, release, folder = sys.argv[1:]
client = cli.Client("https://drop.example", client_id, "test-fixture-secret", 8)
client.url = origin
client.headers.update({"Origin": origin, "Cf-Access-Jwt-Assertion": assertion})
cli.Client = lambda *_: client
sys.exit(cli.main(["--json", "upload", folder, "--mb-release-id", release]))
`;

async function dropNestedFolder(page, file) {
  await page.evaluate(() => {
    const input = document.createElement("input");
    input.type = "file";
    input.id = "fixture-file";
    document.body.append(input);
  });
  await page.locator("#fixture-file").setInputFiles(file);
  await page.evaluate(() => {
    const input = document.getElementById("fixture-file");
    const leaf = (fullPath) => ({
      isFile: true,
      fullPath,
      file: (get) => get(input.files[0]),
    });
    const directory = (...children) => ({
      isDirectory: true,
      createReader: () => {
        let pending = children;
        return {
          readEntries: (read) => {
            read(pending);
            pending = [];
          },
        };
      },
    });
    const drop = new Event("drop", { bubbles: true, cancelable: true });
    Object.defineProperty(drop, "dataTransfer", {
      value: {
        files: [],
        items: [
          {
            webkitGetAsEntry: () =>
              directory(
                directory(
                  leaf("/Album/Disc 1/noise.flac"),
                  leaf("/Album/Disc 1/._noise.flac"),
                ),
                directory(leaf("/Album/__MACOSX/noise.flac")),
              ),
          },
        ],
      },
    });
    document.getElementById("drop").dispatchEvent(drop);
  });
}

test(
  "Browser and service-token clients can prepare, review, retry and wipe a chunked album",
  { timeout: 300_000 },
  async () => {
    const root = await mkdtemp(join(tmpdir(), "nntune-dropbox-test-"));
    let worker;
    let browser;
    let dockerId;
    let proxy;
    const image = "nntune-dropbox-fixture:" + randomUUID();
    try {
      const { keys, sign, signService } = await accessFixture();
      await fixtureFiles(root);
      await promisify(execFile)("docker", ["build", "-q", "-t", image, root], {
        timeout: 90_000,
      });
      dockerId = containerCommand(
        "create",
        "-p",
        "127.0.0.1::8080",
        "-e",
        "ACOUSTID_API_KEY=fixture-app",
        image,
      );
      await startContainer(dockerId);
      const [, port] = containerCommand("port", dockerId, "8080/tcp").split(
        ":",
      );
      proxy = await faultProxy(+port);
      worker = await fixtureWorker(root, keys, proxy.origin);
      const origin = (await worker.url).origin;
      assert.equal((await fetch(origin + "/app.js")).status, 403);
      const token = await sign();
      browser = await chromium.launch();
      const page = await browser.newPage({
        extraHTTPHeaders: { "Cf-Access-Jwt-Assertion": token },
      });
      await page
        .context()
        .addCookies([
          { name: "CF_Authorization", value: "fixture", url: origin },
        ]);
      await page.goto(origin);
      await page.getByRole("heading", { name: "NNTune Drop Box" }).waitFor();

      const synthetic = join(root, "synthetic");
      await mkdir(synthetic);
      const file = join(synthetic, "noise.flac");
      execFileSync("ffmpeg", [
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        "anoisesrc=a=0.99:r=96000:d=132:s=123",
        "-c:a",
        "flac",
        "-compression_level",
        "0",
        "-sample_fmt",
        "s32",
        "-bits_per_raw_sample",
        "24",
        file,
      ]);
      execFileSync("metaflac", [
        "--set-tag=ALBUM=Synthetic Signals",
        "--set-tag=TITLE=Noise Study",
        "--set-tag=ARTIST=Alice",
        "--set-tag=artist=Bob",
        "--set-tag=ARTIST=Alice",
        "--set-tag=ALBUMARTIST=Alice",
        "--set-tag=ALBUMARTIST=Bob",
        "--set-tag=TRACKNUMBER=1",
        "--set-tag=TRACKNUMBER=1",
        file,
      ]);
      const size = (await stat(file)).size;
      assert.ok(size > chunkBytes && size < 2 * chunkBytes);

      const chunkRequests = [];
      page.on("request", (request) => {
        if (request.method() === "PUT") chunkRequests.push(request);
      });
      const status = page.getByRole("status");
      const prepareAlbum = page.getByRole("button", { name: "Prepare album" });
      await dropNestedFolder(page, file);
      await status.getByText(/1 track selected/).waitFor();
      assert.equal(
        chunkRequests.length,
        0,
        "selecting files does not start an upload",
      );
      await prepareAlbum.focus();
      await page.keyboard.press("Enter");
      await status
        .getByText("This album needs review.")
        .waitFor({ timeout: 60_000 })
        .catch(async (error) => {
          throw new Error(await status.textContent(), { cause: error });
        });
      assert.match(
        await page.locator("#review-reason").textContent(),
        /similar match scores/,
      );
      const bar = page.getByRole("progressbar", {
        name: "Album/Disc 1/noise.flac",
      });
      assert.equal(await bar.getAttribute("value"), String(size));
      const scratch = () =>
        containerCommand("exec", dockerId, "ls", "-A", "/scratch");
      assert.equal(scratch(), "", "review result follows scratch wipe");

      await page
        .getByRole("button", { name: /Use Synthetic Signals/ })
        .nth(1)
        .click();
      await status.getByText("Prepared 1 track.").waitFor({ timeout: 45_000 });
      await page.getByRole("heading", { name: "Synthetic Signals" }).waitFor();
      await page.getByText(/Cover art embedded/).waitFor();
      assert.equal(
        scratch(),
        "",
        "successful retry wipes staged FLAC and beets.db",
      );
      const bytes = await readFile(file);
      assert.equal(chunkRequests.length, 4);
      for (const [index, request] of chunkRequests.entries()) {
        const offset = (index % 2) * chunkBytes;
        const body = bytes.subarray(offset, offset + chunkBytes);
        const headers = await request.allHeaders();
        assert.equal(+headers["content-length"], body.length);
        assert.equal(+headers["x-chunk-offset"], offset);
        assert.equal(
          headers["x-chunk-sha256"],
          createHash("sha256").update(body).digest("hex"),
        );
      }
      const logs = containerCommand("logs", dockerId);
      assert.match(logs, /Synthetic fpcalc fingerprint/);
      assert.match(
        logs,
        /Prepared FLAC retained artist frames, MBIDs and cover art/,
      );

      const assertion = await signService();
      const scriptHeaders = {
        "Cf-Access-Jwt-Assertion": assertion,
        "CF-Access-Client-Id": serviceClientId,
        "CF-Access-Client-Secret": "test-fixture-secret",
      };
      const script = (path, method = "GET", body, headers = {}) =>
        fetch(origin + path, {
          method,
          body,
          headers: { ...scriptHeaders, ...headers },
        });
      const statusInfo = await script("/api/info");
      assert.equal(statusInfo.status, 200);
      assert.equal((await statusInfo.json()).container, undefined);
      assert.equal(
        (await (await script("/api/info?wake=1")).json()).container,
        "ready",
      );

      const put = (batch, offset) => {
        const body = bytes.subarray(offset, offset + chunkBytes);
        return script(`${batch}/tracks/0`, "PUT", body, {
          "X-Chunk-Offset": String(offset),
          "X-Track-Size": String(size),
          "X-Chunk-SHA256": createHash("sha256").update(body).digest("hex"),
        });
      };
      const scriptBatch = () => "/api/batches/" + randomUUID();
      const cancelled = scriptBatch();
      const denied = await script(
        `${cancelled}/tracks/0`,
        "PUT",
        Buffer.from("abc"),
        {
          Cookie: "CF_Authorization=fixture",
          "X-Chunk-Offset": "0",
          "X-Track-Size": "3",
          "X-Chunk-SHA256": createHash("sha256").update("abc").digest("hex"),
        },
      );
      assert.equal(denied.status, 403);
      assert.equal((await denied.json()).code, "origin_required");
      assert.deepEqual(await (await put(cancelled, 0)).json(), {
        received: chunkBytes,
      });
      const busy = await put(scriptBatch(), 0);
      assert.equal(busy.status, 409);
      assert.equal(busy.headers.get("Retry-After"), "5");
      assert.equal((await busy.json()).code, "batch_active");
      assert.deepEqual(await (await script(cancelled, "DELETE")).json(), {
        status: "cancelled",
        closed: true,
      });
      assert.equal(scratch(), "");

      async function scriptPrepare(release) {
        const batch = scriptBatch();
        for (const offset of [0, chunkBytes]) {
          assert.deepEqual(await (await put(batch, offset)).json(), {
            received: Math.min(offset + chunkBytes, size),
          });
        }
        const prepare = await script(
          `${batch}/prepare${release ? "?format=json" : ""}`,
          "POST",
          JSON.stringify({ trackCount: 1, mb_release_id: release }),
          release ? {} : { Accept: "application/json" },
        );
        assert.equal(prepare.status, 200);
        assert.equal(prepare.headers.get("Content-Type"), "application/json");
        const result = await prepare.json();
        assert.equal(scratch(), "", "JSON result follows scratch wipe");
        return result;
      }
      const review = await scriptPrepare();
      assert.equal(review.status, "needs-review");
      assert.match(review.reason, /similar match scores/);
      assert.equal(review.candidates.length, 2);
      for (const candidate of review.candidates) {
        assert.deepEqual(Object.keys(candidate).sort(), [
          "artist",
          "edition",
          "id",
          "title",
          "tracks",
        ]);
      }
      const chosen = review.candidates[1].id;
      const prepared = await scriptPrepare(chosen);
      assert.equal(prepared.status, "prepared");
      assert.equal(prepared.release.id, chosen);
      assert.equal(prepared.trackCount, 1);
      assert.equal(prepared.coverEmbedded, true);

      const repeated = "12345678-ffff-4444-8888-123456789012";
      const echo = join(root, "echo");
      const lastDisc = join(root, "last-disc");
      await mkdir(echo);
      await mkdir(lastDisc);
      const discs = [1, 2].map((disc) => join(echo, `${disc}.flac`));
      const identities = discs.map((path, index) => {
        const disc = index + 1;
        execFileSync("ffmpeg", [
          ...["-v", "error", "-f", "lavfi"],
          ...["-i", `sine=f=${440 * disc}:r=44100:d=1`, path],
        ]);
        execFileSync("metaflac", [
          "--set-tag=ALBUM=Synthetic Signals",
          "--set-tag=TITLE=Echo",
          "--set-tag=ARTIST=Alice",
          `--set-tag=DISCNUMBER=${disc}/2`,
          "--set-tag=TRACKNUMBER=1/1",
          path,
        ]);
        const audio = execFileSync("metaflac", ["--show-md5sum", path], {
          encoding: "utf8",
        }).trim();
        return `Prepared ${repeated} ${disc} 1 12345678-cccc-4444-8888-12345678901${disc + 1} ${audio}`;
      });
      await cp(discs[1], join(lastDisc, "2.flac"));
      const sources = await Promise.all(discs.map((path) => readFile(path)));
      const staged = () =>
        execFileSync("docker", [
          ...["exec", dockerId, "sh", "-c", "cat /scratch/*/*.flac"],
        ]);
      const submitted = () =>
        containerCommand("logs", dockerId)
          .split("\n")
          .filter((line) => line.startsWith(`Prepared ${repeated}`));
      const runCli = (folder) =>
        promisify(execFile)("python3", [
          ...["-I", "-S", "-c", cliUpload, origin, assertion],
          ...[serviceClientId, repeated, folder],
        ]);
      const cliAlbum = async (folder) => {
        // The exit code is not 0 when an album needs review.
        const { stdout } = await runCli(folder).catch((error) => error);
        return JSON.parse(stdout).albums[0];
      };

      for (const request of [/^PUT \S+\/tracks\/1 /, /^POST \S+\/prepare /]) {
        const accepted = Buffer.concat(
          request.source.startsWith("^PUT") ? sources.slice(0, 1) : sources,
        );
        const before = submitted().length;
        let cut = proxy.cutNext(request);
        const resuming = cliAlbum(echo);
        await cut;
        assert.ok(
          staged().equals(accepted),
          "only accepted tracks stay staged",
        );
        const resumed = await resuming;
        assert.equal(resumed.status, "prepared", JSON.stringify(resumed));
        assert.deepEqual(submitted().slice(before).sort(), identities);

        await page.locator("#files").setInputFiles(discs);
        await prepareAlbum.click();
        await status.getByText("This album needs review.").waitFor();
        cut = proxy.cutNext(request);
        chunkRequests.length = 0;
        await page.locator("#release-id").fill(repeated);
        await page.locator("#release-id").press("Enter");
        await cut;
        assert.ok(
          staged().equals(accepted),
          "only accepted tracks stay staged",
        );
        await status
          .getByText("Prepared 2 tracks.")
          .waitFor({ timeout: 45_000 });
        assert.deepEqual(
          chunkRequests.map((sent) => sent.url().split("/").at(-1)),
          request.source.startsWith("^PUT") ? ["0", "1", "1"] : ["0", "1"],
          "only the interrupted track is sent again",
        );
        assert.deepEqual(
          submitted()
            .slice(before + 2)
            .sort(),
          identities,
        );
        assert.equal(scratch(), "");
      }
      const cut = proxy.cutNext(/^PUT \S+\/tracks\/1 /);
      await page.locator("#files").setInputFiles(discs);
      await prepareAlbum.click();
      await status.getByText("The upload was interrupted.").waitFor();
      await cut;
      assert.ok(
        staged().equals(sources[0]),
        "the accepted track is still staged",
      );
      const cancelAlbum = page.getByRole("button", { name: "Cancel album" });
      await cancelAlbum.click();
      await status.getByText("Album cancelled.").waitFor();
      assert.equal(scratch(), "", "cancelling an interrupted upload wipes it");

      let release;
      const ended = proxy.cutNext(
        /^PUT \S+\/tracks\/1 /,
        new Promise((resolve) => (release = resolve)),
      );
      await page.locator("#files").setInputFiles(discs);
      await prepareAlbum.click();
      // Any other request is busy once the container is reading the held chunk.
      while ((await script(scriptBatch(), "DELETE")).status !== 409);
      const reply = page.waitForResponse(
        (response) => response.request().method() === "DELETE",
      );
      await cancelAlbum.click();
      assert.equal((await reply).status(), 409);
      assert.equal(
        await status.textContent(),
        "Cancelling album. Deleting the uploaded audio…",
      );
      assert.ok(staged().subarray(0, sources[0].length).equals(sources[0]));
      release();
      await ended;
      await status.getByText("Album cancelled.").waitFor();
      assert.equal(
        scratch(),
        "",
        "a confirmed cancel follows the scratch wipe",
      );

      const stopCli = () => {
        const running = runCli(echo);
        return async () => {
          running.child.kill("SIGINT");
          const { code, stdout } = await running.catch((error) => error);
          const result = JSON.parse(stdout);
          assert.equal(code, 130);
          assert.equal(result.status, "cancelled");
          assert.equal(result.cleanup, "unconfirmed", stdout);
          assert.match(result.cleanupReason, /may still arrive/);
        };
      };
      const stopPage = async () => {
        await page.locator("#files").setInputFiles(discs);
        await prepareAlbum.click();
        return async () => {
          await cancelAlbum.click();
          await status.getByText(/not confirmed.*may still arrive/).waitFor();
        };
      };
      for (const startUpload of [stopCli, stopPage]) {
        const first = proxy.delayNext(/^PUT \S+\/tracks\/0 /);
        const stop = await startUpload();
        await first.arrived;
        await stop();
        first.release();
        await first.ended;
        assert.equal(scratch(), "", "the container refuses a late first chunk");
      }

      const unconfirmed = status.getByText("may still be in the drop box");
      const stillStaged = async () => {
        await page.unrouteAll();
        assert.doesNotMatch(await status.textContent(), /Album cancelled/);
        assert.ok(staged().equals(sources[0]), "the audio was not deleted");
        const [batch] = chunkRequests.at(-1).url().split("/tracks/");
        const wiped = await page.request.delete(batch, {
          headers: { Origin: origin },
        });
        assert.equal((await wiped.json()).status, "cancelled");
      };
      const failure = "The second track failed. (reference fixture)";
      for (const [respond, cause] of [
        [(route) => route.abort(), "The drop box did not answer."],
        [
          (route) =>
            route.fulfill({ status: 500, json: { reason: "Broken." } }),
          "Broken.",
        ],
        ...[200, 410].map((code) => [
          (route) => route.fulfill({ status: code, json: {} }),
          "The drop box sent an unexpected reply.",
        ]),
      ]) {
        await page.route("**/tracks/1", (route) =>
          route.fulfill({ status: 500, json: { reason: failure } }),
        );
        await page.route("**/api/batches/*", respond);
        await page.locator("#files").setInputFiles(discs);
        await prepareAlbum.click();
        await unconfirmed.waitFor();
        const text = await status.textContent();
        assert.ok(text.startsWith(failure) && text.endsWith(cause), text);
        await stillStaged();
      }

      // A 410 is proof only when the first chunk got a definite reply.
      for (const [track, code, outcome] of [
        ["0", 500, "The first part got no reply and may still arrive."],
        ["0", 409, failure],
        ["1", 500, failure],
      ]) {
        await page.route(`**/tracks/${track}`, (route) =>
          route.fulfill({
            status: code,
            json: { code: "fixture", reason: failure },
          }),
        );
        await page.route("**/api/batches/*", (route) =>
          route.fulfill({
            status: 410,
            headers: { "Retry-After": "120" },
            json: { code: "batch_expired", reason: "Gone." },
          }),
        );
        await page.locator("#files").setInputFiles(discs);
        await prepareAlbum.click();
        await cancelAlbum.waitFor({ state: "hidden" });
        await status.getByText(/^(?!.*Deleting)/).waitFor();
        const text = await status.textContent();
        assert.ok(text.startsWith(failure) && text.endsWith(outcome), text);
        assert.equal(await unconfirmed.isVisible(), outcome !== failure);
        await page.unrouteAll();
        const [batch] = chunkRequests.at(-1).url().split("/tracks/");
        await page.request.delete(batch, { headers: { Origin: origin } });
        assert.equal(scratch(), "");
      }

      let attempts = 0;
      await page.route("**/tracks/1", () => {});
      await page.route("**/api/batches/*", (route) => {
        attempts += 1;
        return route.fulfill({
          status: 409,
          // The second wait would outlast the time that the page allows.
          headers: { "Retry-After": attempts === 1 ? "1" : "120" },
          json: { code: "request_busy", reason: "Still busy." },
        });
      });
      const second = page.waitForRequest("**/tracks/1");
      await page.locator("#files").setInputFiles(discs);
      await prepareAlbum.click();
      await second;
      await cancelAlbum.click();
      await unconfirmed.waitFor();
      assert.match(
        await status.textContent(),
        /^Cancellation is not confirmed\..*Still busy\.$/,
      );
      assert.equal(attempts, 2, "the page waits as long as it is asked to");
      await stillStaged();
      assert.deepEqual(
        await Promise.all(discs.map((path) => readFile(path))),
        sources,
      );
      const incomplete = await cliAlbum(lastDisc);
      assert.equal(incomplete.status, "needs-review");
      assert.match(incomplete.reason, /1 release track\(s\) missing/);

      const wrong = await page.request.put(
        origin + "/api/batches/" + randomUUID() + "/tracks/0",
        {
          data: Buffer.from("bad"),
          headers: {
            Origin: origin,
            "X-Chunk-Offset": "0",
            "X-Track-Size": "3",
            "X-Chunk-SHA256": "0".repeat(64),
          },
        },
      );
      assert.equal(wrong.status(), 422);
      assert.equal((await wrong.json()).code, "checksum_mismatch");
      assert.equal(scratch(), "", "a bad checksum wipes the partial album");
      await page.locator("#files").setInputFiles({
        name: "broken.flac",
        mimeType: "audio/flac",
        buffer: Buffer.from("fLaCbroken"),
      });
      await prepareAlbum.click();
      await status.getByText(/failed flac -t integrity verification/).waitFor();
      assert.equal(scratch(), "", "failed integrity check wipes scratch");
    } finally {
      await browser?.close();
      await worker?.dispose();
      proxy?.close();
      if (dockerId) containerCommand("rm", "-f", dockerId);
      await promisify(execFile)("docker", ["image", "rm", image]).catch(
        () => {},
      );
      await rm(root, { recursive: true, force: true });
    }
  },
);
