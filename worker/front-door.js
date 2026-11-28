import { createRemoteJWKSet, jwtVerify } from "jose";

const maxChunk = 32 * 1024 * 1024;
const batchRoute = /^\/api\/batches\/[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}(?:\/(tracks)\/([0-9]{1,3})|\/(prepare))?$/;
let accessKeys;

export function isInitialChunk(request) {
  const route = new URL(request.url).pathname.match(batchRoute);
  return request.method === "PUT" && route?.[2] === "0" && request.headers.get("X-Chunk-Offset") === "0";
}

function protect(response) {
  const headers = new Headers(response.headers);
  headers.set("Cache-Control", "private, no-store");
  headers.set("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'");
  headers.set("Referrer-Policy", "no-referrer");
  headers.set("X-Content-Type-Options", "nosniff");
  return new Response(response.body, { status: response.status, headers });
}

const error = (reason, status) => protect(Response.json({ reason }, { status }));

async function accessSubject(request, env, getKeys) {
  const issuer = env.ACCESS_ISSUER;
  const token = request.headers.get("Cf-Access-Jwt-Assertion");
  if (!issuer || !/^https:\/\/[a-z0-9-]+\.cloudflareaccess\.com$/.test(issuer)
      || !env.ACCESS_AUD || !token || token.length > 8192) return null;

  if (!accessKeys || accessKeys.issuer !== issuer || accessKeys.getKeys !== getKeys) {
    accessKeys = { issuer, getKeys, keys: getKeys(new URL(issuer + "/cdn-cgi/access/certs")) };
  }
  const { payload } = await jwtVerify(token, accessKeys.keys, {
    issuer, audience: env.ACCESS_AUD, algorithms: ["RS256"],
    requiredClaims: ["exp", "iat", "sub", "type"],
  });
  return payload.type === "app" && /^[a-zA-Z0-9_-]{1,128}$/.test(payload.sub) ? payload.sub : null;
}

export function createFrontDoor(getKeys = createRemoteJWKSet) {
  return async (request, env) => {
    const subject = await accessSubject(request, env, getKeys).catch(() => null);
    if (!subject) return error("A valid Cloudflare Access login is required.", 403);
    const url = new URL(request.url);
    if (url.pathname !== "/api" && !url.pathname.startsWith("/api/")) {
      if (!["GET", "HEAD"].includes(request.method)) return error("Method not allowed.", 405);
      return protect(await env.ASSETS.fetch(request));
    }

    const route = url.pathname.match(batchRoute);
    if (!route) return error("Unknown API route.", 404);
    const [, tracks, index, prepare] = route;
    const method = tracks ? "PUT" : prepare ? "POST" : "DELETE";
    if (request.method !== method) return error("Method not allowed.", 405);
    if (request.headers.get("Origin") !== url.origin) return error("A same-origin request is required.", 403);

    const headers = new Headers({ "X-Dropbox-Subject": subject });
    const length = request.headers.get("Content-Length");
    if (method !== "DELETE") {
      const limit = tracks ? maxChunk : 1024;
      if (!length || !/^[1-9][0-9]{0,7}$/.test(length) || +length > limit) {
        return error(`Request body must be between 1 and ${limit} bytes.`, 413);
      }
      headers.set("Content-Length", length);
    }
    if (tracks) {
      const hash = request.headers.get("X-Chunk-SHA256");
      const offset = request.headers.get("X-Chunk-Offset");
      const size = request.headers.get("X-Track-Size");
      if (!/^[a-f0-9]{64}$/.test(hash ?? "") || !/^(0|[1-9][0-9]{0,9})$/.test(offset ?? "")
          || !/^[1-9][0-9]{0,9}$/.test(size ?? "") || +index >= 256) {
        return error("Invalid upload chunk headers.", 400);
      }
      headers.set("X-Chunk-SHA256", hash);
      headers.set("X-Chunk-Offset", offset);
      headers.set("X-Track-Size", size);
    }
    headers.set("Content-Type", tracks ? "application/octet-stream" : "application/json");

    // Forward only the upload protocol. Access assertions and cookies stop at the edge.
    const upstream = new Request(url.origin + url.pathname, {
      method, headers, body: method === "DELETE" ? null : request.body, duplex: "half",
      signal: request.signal,
    });
    try {
      return protect(await env.DROPBOX.getByName("dropbox").fetch(upstream));
    } catch {
      return error("The drop-box container is unavailable. Retry the album.", 503);
    }
  };
}
