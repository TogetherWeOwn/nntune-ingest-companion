import { createRemoteJWKSet, jwtVerify } from "jose";

const maxChunk = 32 * 1024 * 1024;
const batchRoute =
  /^\/api\/batches\/[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}(?:\/(tracks)\/([0-9]{1,3})|\/(prepare))?$/;
const infoRoute = "/api/info";
const accessCookie = /(?:^|[;,])\s*CF_Authorization\s*(?:=|[;,]|$)/;
const capabilities = {
  status: "ok",
  apiVersion: 1,
  mode: "prep-only",
  limits: {
    chunkBytes: maxChunk,
    trackBytes: 1024 ** 3,
    batchBytes: 2 * 1024 ** 3,
    tracks: 256,
    activeBatches: 1,
  },
  prepareFormats: ["application/x-ndjson", "application/json"],
};
let accessKeys;

export function isInitialChunk(request) {
  const route = new URL(request.url).pathname.match(batchRoute);
  return (
    request.method === "PUT" &&
    route?.[2] === "0" &&
    request.headers.get("X-Chunk-Offset") === "0"
  );
}

export function isContainerProbe(request) {
  return (
    request.method === "GET" && new URL(request.url).pathname === infoRoute
  );
}

async function finalize(response, request, requestId) {
  const headers = new Headers(response.headers);
  headers.set("X-Request-Id", requestId);
  headers.set("Cache-Control", "private, no-store");
  headers.set(
    "Content-Security-Policy",
    "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
  );
  headers.set("Referrer-Policy", "no-referrer");
  headers.set("X-Content-Type-Options", "nosniff");
  const { status } = response;
  if (status < 400) return new Response(response.body, { status, headers });
  if (request.method === "HEAD") {
    await response.body?.cancel().catch(() => {});
    return new Response(null, { status, headers });
  }

  // The Worker and container produce small, structured API errors. Replace
  // asset errors with a fixed message and preserve the status and retry hints.
  let detail;
  if (headers.get("Content-Type")?.startsWith("application/json")) {
    detail = await response.json().catch(() => null);
  } else {
    await response.body?.cancel().catch(() => {});
  }
  const reason =
    typeof detail?.reason === "string"
      ? detail.reason
      : "The drop-box request failed.";
  headers.delete("Content-Length");
  headers.delete("Content-Encoding");
  headers.set("Content-Type", "application/json");
  return Response.json(
    {
      ...detail,
      reason: `${reason} (reference ${requestId})`,
      request_id: requestId,
    },
    { status, headers },
  );
}

const error = (status, code, reason, retryAfter) =>
  Response.json(
    { code, reason },
    {
      status,
      headers: retryAfter ? { "Retry-After": String(retryAfter) } : {},
    },
  );

async function accessIdentity(request, env, getKeys) {
  const issuer = env.ACCESS_ISSUER;
  const token = request.headers.get("Cf-Access-Jwt-Assertion");
  if (
    !issuer ||
    !/^https:\/\/[a-z0-9-]+\.cloudflareaccess\.com$/.test(issuer) ||
    !env.ACCESS_AUD ||
    !token ||
    token.length > 8192
  )
    return null;

  if (
    !accessKeys ||
    accessKeys.issuer !== issuer ||
    accessKeys.getKeys !== getKeys
  ) {
    accessKeys = {
      issuer,
      getKeys,
      keys: getKeys(new URL(issuer + "/cdn-cgi/access/certs")),
    };
  }
  const { payload } = await jwtVerify(token, accessKeys.keys, {
    issuer,
    audience: env.ACCESS_AUD,
    algorithms: ["RS256"],
    requiredClaims: ["exp", "iat", "sub", "type"],
  });
  if (
    payload.type !== "app" ||
    !Number.isFinite(payload.iat) ||
    payload.iat < 0 ||
    payload.iat > Math.floor(Date.now() / 1000) ||
    payload.iat >= payload.exp
  )
    return null;
  if (
    typeof payload.sub === "string" &&
    /^[a-zA-Z0-9_-]{1,128}$/.test(payload.sub)
  ) {
    return { subject: payload.sub, service: false };
  }
  if (
    payload.sub === "" &&
    typeof payload.common_name === "string" &&
    /^[a-zA-Z0-9._-]{1,128}$/.test(payload.common_name)
  ) {
    return { subject: `service:${payload.common_name}`, service: true };
  }
  return null;
}

function needsOrigin(request, identity) {
  return (
    !identity.service ||
    accessCookie.test(request.headers.get("Cookie") ?? "") ||
    request.headers.has("Origin")
  );
}

function wantsJson(request, url) {
  return (
    url.searchParams.get("format") === "json" ||
    request.headers
      .get("Accept")
      ?.split(",")
      .some((range) => {
        const [type, ...parameters] = range
          .toLowerCase()
          .split(";")
          .map((part) => part.trim());
        return (
          type === "application/json" &&
          !parameters.some((param) => /^q\s*=\s*0(?:\.0*)?$/.test(param))
        );
      })
  );
}

async function containerResponse(request, env, probe) {
  try {
    const response = await env.DROPBOX.getByName("dropbox").fetch(request);
    if (probe && response.ok) {
      // Consume the response so the SDK can release its in-flight request.
      await response.arrayBuffer();
      return Response.json({ ...capabilities, container: "ready" });
    }
    // Startup and proxy errors from the SDK are plain text and may include internal details.
    const json = response.headers
      .get("Content-Type")
      ?.startsWith("application/json");
    const sdkError =
      response.status === 429 || (response.status >= 500 && !json);
    const missingRetryHint =
      response.status === 503 && !response.headers.has("Retry-After");
    if (!sdkError && !missingRetryHint) return response;
    await response.body?.cancel();
  } catch {
    // The binding can also fail before returning an HTTP response.
  }
  return error(
    503,
    "container_unavailable",
    "The drop-box container is starting or unavailable. Retry shortly.",
    5,
  );
}

export function createFrontDoor(getKeys = createRemoteJWKSet) {
  async function dispatch(request, env, url, api, route) {
    const identity = await accessIdentity(request, env, getKeys).catch(
      () => null,
    );
    if (!identity)
      return error(
        403,
        "access_required",
        "A valid Cloudflare Access assertion is required.",
      );
    if (!api) {
      if (!["GET", "HEAD"].includes(request.method))
        return error(405, "method_not_allowed", "Method not allowed.");
      return env.ASSETS.fetch(request);
    }

    const probe = url.pathname === infoRoute;
    if (!probe && !route)
      return error(404, "unknown_route", "Unknown API route.");
    const [, tracks, index, prepare] = route ?? [];
    const method = probe ? "GET" : tracks ? "PUT" : prepare ? "POST" : "DELETE";
    if (request.method !== method)
      return error(405, "method_not_allowed", "Method not allowed.");
    if (probe && url.searchParams.get("wake") !== "1")
      return Response.json(capabilities);
    if (
      needsOrigin(request, identity) &&
      request.headers.get("Origin") !== url.origin
    ) {
      return error(
        403,
        "origin_required",
        "A same-origin request is required.",
      );
    }

    const headers = new Headers({ "X-Dropbox-Subject": identity.subject });
    const length = request.headers.get("Content-Length");
    if (tracks || prepare) {
      const limit = tracks ? maxChunk : 1024;
      if (!length || !/^[1-9][0-9]{0,7}$/.test(length) || +length > limit) {
        return error(
          413,
          "invalid_body_length",
          `Request body must be between 1 and ${limit} bytes.`,
        );
      }
      headers.set("Content-Length", length);
      headers.set(
        "Content-Type",
        tracks ? "application/octet-stream" : "application/json",
      );
    }
    if (tracks) {
      const hash = request.headers.get("X-Chunk-SHA256");
      const offset = request.headers.get("X-Chunk-Offset");
      const size = request.headers.get("X-Track-Size");
      if (
        !/^[a-f0-9]{64}$/.test(hash ?? "") ||
        !/^(0|[1-9][0-9]{0,9})$/.test(offset ?? "") ||
        !/^[1-9][0-9]{0,9}$/.test(size ?? "") ||
        +index >= 256
      ) {
        return error(
          400,
          "invalid_chunk_headers",
          "Invalid upload chunk headers.",
        );
      }
      headers.set("X-Chunk-SHA256", hash);
      headers.set("X-Chunk-Offset", offset);
      headers.set("X-Track-Size", size);
    }
    if (prepare && wantsJson(request, url))
      headers.set("Accept", "application/json");

    // Forward only the upload protocol. Access assertions and cookies stop at the edge.
    const upstream = new Request(url.origin + url.pathname, {
      method,
      headers,
      body: tracks || prepare ? request.body : null,
      duplex: "half",
      signal: request.signal,
    });
    return containerResponse(upstream, env, probe);
  }

  return async (request, env) => {
    const started = Date.now();
    const traceId = crypto.randomUUID().replaceAll("-", "");
    const requestId = traceId.slice(0, 16);
    const url = new URL(request.url);
    const api = url.pathname === "/api" || url.pathname.startsWith("/api/");
    const batch = url.pathname.match(batchRoute);
    let route = "unknown";
    if (!api) route = "asset";
    else if (url.pathname === infoRoute) route = infoRoute;
    else if (batch?.[1]) route = "/api/batches/{id}/tracks/{index}";
    else if (batch?.[3]) route = "/api/batches/{id}/prepare";
    else if (batch) route = "/api/batches/{id}";
    const result = await dispatch(request, env, url, api, batch).catch(() =>
      error(
        500,
        "internal_error",
        "The drop box could not finish the request.",
      ),
    );
    const response = await finalize(result, request, requestId);
    const end = Date.now();
    const { status } = response;
    console.log({
      ts: new Date(end).toISOString(),
      level: status >= 500 ? "error" : status >= 400 ? "warn" : "info",
      worker: "dropbox",
      trace_id: traceId,
      event: "dropbox.request.served",
      fields: {
        request_id: requestId,
        route,
        build_sha: env.BUILD_SHA ?? "unknown",
        duration_ms: end - started,
        status_code: status,
        error_class:
          status >= 500
            ? "server_error"
            : status >= 400
              ? "client_error"
              : null,
      },
    });
    return response;
  };
}
