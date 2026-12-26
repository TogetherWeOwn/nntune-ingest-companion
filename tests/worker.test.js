import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { createLocalJWKSet } from "jose";
import {
  createFrontDoor,
  isContainerProbe,
  isInitialChunk,
} from "../worker/front-door.js";
import {
  accessFixture,
  audience,
  issuer,
  serviceClientId,
} from "./access-fixture.js";

const origin = "https://drop.example";
const chunk = "/api/batches/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee/tracks/0";
const { keys, sign, signService } = await accessFixture();
const valid = await sign();
const service = await signService();
const chunkHeaders = {
  "Content-Length": "3",
  "X-Chunk-Offset": "0",
  "X-Track-Size": "3",
  "X-Chunk-SHA256": "f".repeat(64),
  "X-Dropbox-Subject": "spoofed",
};
const put = { method: "PUT", body: "abc" };

function setup(
  upstream = async (req) => {
    assert.equal(req.headers.get("X-Dropbox-Subject"), "fixture-user");
    assert.equal(req.headers.get("Content-Length"), "3");
    assert.equal(await req.text(), "abc");
    return Response.json({ received: 3 });
  },
) {
  const calls = { assets: 0, container: 0 };
  const env = {
    ACCESS_ISSUER: issuer,
    ACCESS_AUD: audience,
    ASSETS: {
      fetch: async () => {
        calls.assets++;
        return new Response("Asset");
      },
    },
    DROPBOX: {
      getByName: (name) => {
        assert.equal(name, "dropbox");
        calls.container++;
        return {
          fetch: async (req) => {
            assert.equal(req.headers.get("Cookie"), null);
            assert.equal(req.headers.get("Cf-Access-Jwt-Assertion"), null);
            assert.equal(req.headers.get("CF-Access-Client-Id"), null);
            assert.equal(req.headers.get("CF-Access-Client-Secret"), null);
            assert.equal(req.headers.get("Origin"), null);
            return upstream(req);
          },
        };
      },
    },
  };
  const handle = createFrontDoor((url) => {
    assert.equal(url.href, issuer + "/cdn-cgi/access/certs");
    return createLocalJWKSet({ keys });
  });
  const send = (path, headers = {}, init = {}) =>
    handle(new Request(origin + path, { ...init, headers }), env);
  return { calls, env, send };
}

test("Access rejects missing, forged and wrong-scope assertions on assets and uploads", async () => {
  const { calls, send, env } = setup();
  const other = await accessFixture();
  const assertions = [
    null,
    await other.sign(),
    await sign({ iss: "https://other.cloudflareaccess.com" }),
    await sign({ aud: "another-app" }),
    await sign({ exp: 1 }),
    await sign({ type: "org" }),
    await signService({ iat: undefined }),
    await signService({ iat: "today" }),
    await signService({ iat: Math.floor(Date.now() / 1000) + 60 }),
    await signService({ common_name: undefined }),
    await signService({ common_name: "" }),
    await signService({ common_name: "a:b" }),
    await signService({ common_name: "abc\r\nX-Bad: yes" }),
    await signService({ common_name: "a".repeat(129) }),
    await signService({ common_name: [serviceClientId] }),
    await signService({ sub: undefined }),
    await signService({ sub: ["fixture-user"] }),
    await other.signService(),
  ];
  for (const assertion of assertions) {
    const headers = assertion ? { "Cf-Access-Jwt-Assertion": assertion } : {};
    assert.equal((await send("/app.js", headers)).status, 403);
    assert.equal(
      (await send(chunk, headers, { method: "PUT", body: "abc" })).status,
      403,
    );
  }
  delete env.ACCESS_AUD;
  assert.equal(
    (await send("/", { "Cf-Access-Jwt-Assertion": valid })).status,
    403,
  );
  assert.deepEqual(calls, { assets: 0, container: 0 });
});

test("Authenticated static assets stay on the Worker", async () => {
  const { calls, send, env } = setup();
  const response = await send("/", { "Cf-Access-Jwt-Assertion": valid });
  assert.equal(await response.text(), "Asset");
  assert.equal(response.headers.get("Cache-Control"), "private, no-store");
  assert.deepEqual(calls, { assets: 1, container: 0 });

  env.ASSETS.fetch = async () =>
    new Response("<h1>internal details</h1>", {
      status: 404,
      headers: { "Content-Type": "text/html" },
    });
  const missing = await send("/missing", { "Cf-Access-Jwt-Assertion": valid });
  assert.equal(missing.status, 404);
  assert.equal(missing.headers.get("Content-Type"), "application/json");
  assert.doesNotMatch(await missing.text(), /internal details/);
});

test("Dropbox responses share their reference with the request log", async (t) => {
  const log = t.mock.method(console, "log", () => {});
  const { send, env } = setup(() =>
    Response.json(
      { code: "batch_active", reason: "Another batch is active" },
      {
        status: 409,
        headers: { "Retry-After": "5" },
      },
    ),
  );
  env.BUILD_SHA = "9".repeat(40);
  const auth = { "Cf-Access-Jwt-Assertion": valid, Origin: origin };
  const responses = [
    await send("/api/info", auth),
    await send("/api/unknown?private=synthetic-secret", auth),
    await send(
      chunk,
      { ...auth, ...chunkHeaders, "X-Request-Id": "f".repeat(16) },
      put,
    ),
    await send("/", {}, { method: "HEAD" }),
  ];
  const refs = responses.map((response) =>
    response.headers.get("X-Request-Id"),
  );
  assert.ok(refs.every((id) => /^[a-f0-9]{16}$/.test(id)));
  assert.equal(new Set(refs).size, refs.length);
  assert.notEqual(refs[2], "f".repeat(16));
  assert.deepEqual(
    responses.map((response) => response.status),
    [200, 404, 409, 403],
  );
  const bodies = [await responses[0].json()];
  assert.equal(bodies[0].request_id, undefined);
  for (const index of [1, 2]) {
    const body = await responses[index].json();
    assert.equal(body.request_id, refs[index]);
    assert.ok(body.reason.endsWith(`(reference ${refs[index]})`));
    bodies.push(body);
  }
  assert.equal(responses[2].headers.get("Retry-After"), "5");
  const standard = new Set([
    "cache-control",
    "content-length",
    "content-security-policy",
    "content-type",
    "referrer-policy",
    "x-content-type-options",
  ]);
  const apiDoc = await readFile(
    new URL("../docs/api.md", import.meta.url),
    "utf8",
  );
  const surface = new Set([
    ...responses.flatMap((response) => [...response.headers.keys()]),
    ...bodies.flatMap(Object.keys),
  ]);
  assert.deepEqual(
    [...surface].filter(
      (name) =>
        !standard.has(name) &&
        !apiDoc.toLowerCase().includes(`\`${name.toLowerCase()}\``),
    ),
    [],
    "docs/api.md must name every header and field the Worker returns",
  );
  assert.equal(responses[3].body, null);
  const records = log.mock.calls.map((call) => call.arguments[0]);
  assert.deepEqual(
    records.map((record) => record.fields.request_id),
    refs,
  );
  assert.deepEqual(
    records.map((record) => record.fields.route),
    ["/api/info", "unknown", "/api/batches/{id}/tracks/{index}", "asset"],
  );
  assert.ok(
    records.every((record) => record.fields.build_sha === env.BUILD_SHA),
  );
  assert.doesNotMatch(
    JSON.stringify(records),
    /synthetic-secret|aaaaaaaa-bbbb/,
  );
});

test("Upload routing rejects oversized, malformed and cross-origin chunks", async () => {
  const { calls, send } = setup();
  const headers = {
    "Cf-Access-Jwt-Assertion": valid,
    Cookie: "CF_Authorization=fixture",
    Origin: origin,
    ...chunkHeaders,
  };
  assert.equal(
    (
      await send(
        chunk,
        { ...headers, Origin: "https://elsewhere.example" },
        put,
      )
    ).status,
    403,
  );
  assert.equal(
    (await send(chunk, { ...headers, "Content-Length": "33554433" }, put))
      .status,
    413,
  );
  assert.equal(
    (await send(chunk, { ...headers, "X-Chunk-SHA256": "bad" }, put)).status,
    400,
  );
  assert.equal((await send(chunk, headers)).status, 405);
  assert.equal((await send("/api/internal", headers)).status, 404);
  assert.equal(calls.container, 0);
  assert.deepEqual(await (await send(chunk, headers, put)).json(), {
    received: 3,
  });
  assert.equal(calls.container, 1);
});

test("Verified service assertions without an Access cookie can script the API without Origin", async () => {
  const { calls, send } = setup(async (request) => {
    assert.equal(
      request.headers.get("X-Dropbox-Subject"),
      `service:${serviceClientId}`,
    );
    assert.equal(await request.text(), "abc");
    return Response.json({ received: 3 });
  });
  const raw = {
    ...chunkHeaders,
    "CF-Access-Client-Id": serviceClientId,
    "CF-Access-Client-Secret": "fixture-secret",
  };
  const headers = { ...raw, "Cf-Access-Jwt-Assertion": service };
  assert.equal((await send(chunk, raw, put)).status, 403);
  assert.equal(
    (await send(chunk, { ...raw, "Cf-Access-Jwt-Assertion": valid }, put))
      .status,
    403,
  );
  for (const Cookie of [
    "CF_Authorization=fixture",
    "a=1; CF_Authorization =",
    "a=1, CF_Authorization=x",
  ]) {
    for (const originHeader of [
      {},
      { Origin: "null" },
      { Origin: "https://elsewhere.example" },
    ]) {
      const response = await send(
        chunk,
        { ...headers, Cookie, ...originHeader },
        put,
      );
      assert.equal(response.status, 403);
      assert.equal((await response.json()).code, "origin_required");
    }
  }
  assert.equal(calls.container, 0);
  for (const auth of [
    headers,
    { ...chunkHeaders, "Cf-Access-Jwt-Assertion": service },
    { ...headers, Cookie: "CF_Authorization=fixture", Origin: origin },
  ]) {
    assert.deepEqual(await (await send(chunk, auth, put)).json(), {
      received: 3,
    });
  }
  assert.equal(calls.container, 3);
});

test("Info stays at the edge unless an authorized caller explicitly wakes the container", async () => {
  const { calls, send } = setup(async (request) => {
    assert.equal(isContainerProbe(request), true);
    assert.equal(new URL(request.url).search, "");
    assert.equal(request.body, null);
    return Response.json({ status: "ready" });
  });
  const headers = {
    "Cf-Access-Jwt-Assertion": valid,
    Cookie: "CF_Authorization=fixture",
  };
  assert.equal((await send("/api/info")).status, 403);
  assert.equal(
    (await send("/api/info", headers, { method: "POST" })).status,
    405,
  );
  const edge = await send("/api/info", headers);
  assert.equal(edge.headers.get("Cache-Control"), "private, no-store");
  const capabilities = await edge.json();
  assert.equal(capabilities.apiVersion, 1);
  assert.equal(capabilities.limits.chunkBytes, 32 * 1024 * 1024);
  assert.equal(capabilities.container, undefined);
  assert.equal((await send("/api/info?wake=1", headers)).status, 403);
  assert.equal(calls.container, 0);
  const ready = { ...capabilities, container: "ready" };
  assert.deepEqual(
    await (
      await send("/api/info?wake=1", { "Cf-Access-Jwt-Assertion": service })
    ).json(),
    ready,
  );
  assert.deepEqual(
    await (
      await send("/api/info?wake=1", { ...headers, Origin: origin })
    ).json(),
    ready,
  );
  assert.equal(calls.container, 2);
});

test("Prepare forwards only negotiated JSON and the validated protocol", async () => {
  const expected = [null, "application/json", "application/json", null];
  const { send } = setup(async (request) => {
    assert.equal(request.headers.get("Accept"), expected.shift());
    assert.equal(new URL(request.url).search, "");
    assert.deepEqual(await request.json(), { trackCount: 1 });
    return Response.json({ status: "prepared" });
  });
  const path = chunk.replace(/tracks\/0$/, "prepare");
  const headers = {
    "Cf-Access-Jwt-Assertion": service,
    "Content-Length": "16",
  };
  const post = { method: "POST", body: '{"trackCount":1}' };
  for (const [suffix, extra] of [
    ["", {}],
    ["?format=json", {}],
    ["", { Accept: "text/plain, application/json; q=0.8" }],
    ["", { Accept: "application/json;q=0.0" }],
  ]) {
    assert.equal(
      (await send(path + suffix, { ...headers, ...extra }, post)).status,
      200,
    );
  }
  assert.equal(expected.length, 0);
});

test("Container startup, proxy and capacity failures have a stable retry response", async () => {
  const headers = { ...chunkHeaders, "Cf-Access-Jwt-Assertion": service };
  for (const fail of [
    () => {
      throw new Error("internal details");
    },
    ...[429, 500, 503].map(
      (status) => () => new Response("internal details", { status }),
    ),
  ]) {
    const { send } = setup(fail);
    const response = await send(chunk, headers, put);
    assert.equal(response.status, 503);
    assert.equal(response.headers.get("Retry-After"), "5");
    const result = await response.json();
    assert.equal(result.code, "container_unavailable");
    assert.doesNotMatch(result.reason, /internal details/);
  }
  const { send } = setup(() =>
    Response.json(
      { code: "batch_active", reason: "Another batch is active" },
      {
        status: 409,
        headers: { "Retry-After": "5" },
      },
    ),
  );
  const busy = await send(chunk, headers, put);
  assert.equal(busy.status, 409);
  assert.equal(busy.headers.get("Retry-After"), "5");
  assert.equal((await busy.json()).code, "batch_active");
});

test("Only the first chunk of the first track qualifies for a cold start", () => {
  const makeRequest = (path, offset, method = "PUT") =>
    new Request(origin + path, {
      method,
      headers: { "X-Chunk-Offset": offset },
    });
  assert.equal(isInitialChunk(makeRequest(chunk, "0")), true);
  assert.equal(isInitialChunk(makeRequest(chunk, "1")), false);
  assert.equal(isInitialChunk(makeRequest(chunk, "33554432")), false);
  assert.equal(
    isInitialChunk(makeRequest(chunk.replace(/0$/, "1"), "0")),
    false,
  );
  assert.equal(isInitialChunk(makeRequest(chunk, "0", "DELETE")), false);
});
