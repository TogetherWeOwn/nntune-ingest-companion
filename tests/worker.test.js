import assert from "node:assert/strict";
import test from "node:test";
import { createLocalJWKSet } from "jose";
import { createFrontDoor, isInitialChunk } from "../worker/front-door.js";
import { accessFixture, audience, issuer } from "./access-fixture.js";

const origin = "https://drop.example";
const chunk = "/api/batches/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee/tracks/0";
const { keys, sign } = await accessFixture();
const valid = await sign();

function setup() {
  const calls = { assets: 0, container: 0 };
  const env = {
    ACCESS_ISSUER: issuer,
    ACCESS_AUD: audience,
    ASSETS: { fetch: async () => {
      calls.assets++;
      return new Response("Asset");
    } },
    DROPBOX: { getByName: (name) => {
      assert.equal(name, "dropbox");
      calls.container++;
      return { fetch: async (req) => {
        assert.equal(req.headers.get("Cookie"), null);
        assert.equal(req.headers.get("Cf-Access-Jwt-Assertion"), null);
        assert.equal(req.headers.get("X-Dropbox-Subject"), "fixture-user");
        assert.equal(req.headers.get("Content-Length"), "3");
        assert.equal(await req.text(), "abc");
        return Response.json({ received: 3 });
      } };
    } },
  };
  const handle = createFrontDoor((url) => {
    assert.equal(url.href, issuer + "/cdn-cgi/access/certs");
    return createLocalJWKSet({ keys });
  });
  const send = (path, headers = {}, init = {}) => handle(new Request(origin + path, { ...init, headers }), env);
  return { calls, env, send };
}

test("Access rejects missing, forged and wrong-scope assertions on assets and uploads", async () => {
  const { calls, send, env } = setup();
  const other = await accessFixture();
  const assertions = [
    null, await other.sign(), await sign({ iss: "https://other.cloudflareaccess.com" }),
    await sign({ aud: "another-app" }), await sign({ exp: 1 }), await sign({ type: "org" }),
  ];
  for (const assertion of assertions) {
    const headers = assertion ? { "Cf-Access-Jwt-Assertion": assertion } : {};
    assert.equal((await send("/app.js", headers)).status, 403);
    assert.equal((await send(chunk, headers, { method: "PUT", body: "abc" })).status, 403);
  }
  delete env.ACCESS_AUD;
  assert.equal((await send("/", { "Cf-Access-Jwt-Assertion": valid })).status, 403);
  assert.deepEqual(calls, { assets: 0, container: 0 });
});

test("Authenticated static assets stay on the Worker", async () => {
  const { calls, send } = setup();
  const response = await send("/", { "Cf-Access-Jwt-Assertion": valid });
  assert.equal(await response.text(), "Asset");
  assert.equal(response.headers.get("Cache-Control"), "private, no-store");
  assert.deepEqual(calls, { assets: 1, container: 0 });
});

test("Upload routing rejects oversized, malformed and cross-origin chunks", async () => {
  const { calls, send } = setup();
  const headers = {
    "Cf-Access-Jwt-Assertion": valid, Cookie: "CF_Authorization=fixture",
    Origin: origin, "Content-Length": "3", "X-Chunk-Offset": "0", "X-Track-Size": "3",
    "X-Chunk-SHA256": "f".repeat(64), "X-Dropbox-Subject": "spoofed",
  };
  const put = { method: "PUT", body: "abc" };
  assert.equal((await send(chunk, { ...headers, Origin: "https://elsewhere.example" }, put)).status, 403);
  assert.equal((await send(chunk, { ...headers, "Content-Length": "33554433" }, put)).status, 413);
  assert.equal((await send(chunk, { ...headers, "X-Chunk-SHA256": "bad" }, put)).status, 400);
  assert.equal((await send(chunk, headers)).status, 405);
  assert.equal((await send("/api/internal", headers)).status, 404);
  assert.equal(calls.container, 0);
  assert.deepEqual(await (await send(chunk, headers, put)).json(), { received: 3 });
  assert.equal(calls.container, 1);
});

test("Only the first chunk of the first track qualifies for a cold start", () => {
  const makeRequest = (path, offset, method = "PUT") => new Request(origin + path, {
    method, headers: { "X-Chunk-Offset": offset },
  });
  assert.equal(isInitialChunk(makeRequest(chunk, "0")), true);
  assert.equal(isInitialChunk(makeRequest(chunk, "33554432")), false);
  assert.equal(isInitialChunk(makeRequest(chunk.replace(/0$/, "1"), "0")), false);
  assert.equal(isInitialChunk(makeRequest(chunk, "0", "DELETE")), false);
});
