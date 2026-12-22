const UPSTREAM_ORIGIN = "https://api.ffbb.com";
const ALLOWED_PREFIXES = ["/items/", "/assets/", "/json/", "/server/"];
const DEFAULT_UA = "FFBB/2.4.1 (Linux; U; Android 14; com.ffbb.ffbb; Build/2412)";
const UPSTREAM_TIMEOUT_MS = 12000;

function edgeCacheTtlSeconds(pathname) {
  if (pathname.startsWith("/items/configuration")) {
    return 0;
  }
  if (pathname.startsWith("/assets/")) {
    return 86400;
  }
  if (pathname.startsWith("/json/lives")) {
    return 15;
  }
  if (
    pathname.startsWith("/items/ffbbserver_salles") ||
    pathname.startsWith("/items/ffbbserver_saisons") ||
    pathname.startsWith("/items/ffbbserver_competitions")
  ) {
    return 600;
  }
  if (pathname.startsWith("/items/")) {
    return 60;
  }
  return 30;
}

function edgeCacheTtlByStatus(pathname) {
  const ttl = edgeCacheTtlSeconds(pathname);
  if (pathname.startsWith("/assets/")) {
    return { "200-299": ttl, 404: 300, "400-599": 0 };
  }
  return { "200-299": ttl, "400-599": 0 };
}

function timingSafeEqual(a, b) {
  if (!a || !b || a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) {
    diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  }
  return diff === 0;
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);

    if (url.pathname === "/health") {
      return new Response(
        JSON.stringify({ status: "ok", worker: "ffbb-directus-proxy" }),
        {
          status: 200,
          headers: {
            "content-type": "application/json",
            "cache-control": "no-store",
          },
        }
      );
    }

    if (request.method !== "GET" && request.method !== "HEAD") {
      return new Response(JSON.stringify({ error: "Method Not Allowed" }), {
        status: 405,
        headers: { "content-type": "application/json" },
      });
    }

    const expectedSecret = env.PROXY_SECRET || "";
    const providedSecret = request.headers.get("x-ffbb-proxy-secret") || "";
    if (!expectedSecret || !timingSafeEqual(providedSecret, expectedSecret)) {
      return new Response(JSON.stringify({ error: "Unauthorized" }), {
        status: 401,
        headers: { "content-type": "application/json" },
      });
    }

    if (!ALLOWED_PREFIXES.some((prefix) => url.pathname.startsWith(prefix))) {
      return new Response(JSON.stringify({ error: "Path Not Allowed" }), {
        status: 403,
        headers: { "content-type": "application/json" },
      });
    }

    const ttl = edgeCacheTtlSeconds(url.pathname);
    const cacheKey = new Request(
      "https://ffbb-directus-cache.internal" + url.pathname + url.search,
      { method: "GET" }
    );

    if (request.method === "GET" && ttl > 0 && typeof caches !== "undefined") {
      const cached = await caches.default.match(cacheKey);
      if (cached) {
        const hitHeaders = new Headers(cached.headers);
        hitHeaders.set("x-proxy-by", "ffbb-directus-worker");
        hitHeaders.set("x-worker-cache-status", "HIT");
        return new Response(cached.body, {
          status: cached.status,
          statusText: cached.statusText,
          headers: hitHeaders,
        });
      }
    }

    const upstreamUrl = UPSTREAM_ORIGIN + url.pathname + url.search;
    const upstreamHeaders = new Headers();
    upstreamHeaders.set(
      "user-agent",
      request.headers.get("user-agent") || DEFAULT_UA
    );
    upstreamHeaders.set(
      "accept",
      request.headers.get("accept") || "application/json, text/plain, */*"
    );
    upstreamHeaders.set(
      "accept-language",
      request.headers.get("accept-language") ||
        "fr-FR,fr;q=0.9,en-US;q=0.8,en;q=0.7"
    );
    upstreamHeaders.set("referer", "https://competitions.ffbb.com/");
    upstreamHeaders.set("origin", "https://competitions.ffbb.com");

    const auth = request.headers.get("authorization");
    if (auth) upstreamHeaders.set("authorization", auth);
    const ifNoneMatch = request.headers.get("if-none-match");
    if (ifNoneMatch) upstreamHeaders.set("if-none-match", ifNoneMatch);
    const ifModifiedSince = request.headers.get("if-modified-since");
    if (ifModifiedSince)
      upstreamHeaders.set("if-modified-since", ifModifiedSince);

    const fetchInit = {
      method: request.method,
      headers: upstreamHeaders,
      redirect: "follow",
      signal: AbortSignal.timeout(UPSTREAM_TIMEOUT_MS),
    };
    if (request.method === "GET" && ttl > 0) {
      fetchInit.cf = {
        cacheEverything: true,
        cacheTtlByStatus: edgeCacheTtlByStatus(url.pathname),
      };
    }

    let upstreamResp;
    try {
      upstreamResp = await fetch(upstreamUrl, fetchInit);
    } catch (err) {
      const isTimeout = err && err.name === "TimeoutError";
      return new Response(
        JSON.stringify({
          error: isTimeout ? "Gateway Timeout" : "Bad Gateway",
          upstream: "api.ffbb.com",
        }),
        {
          status: isTimeout ? 504 : 502,
          headers: {
            "content-type": "application/json",
            "cache-control": "no-store",
            "x-proxy-by": "ffbb-directus-worker",
          },
        }
      );
    }

    const respHeaders = new Headers();
    for (const h of [
      "content-type",
      "cache-control",
      "etag",
      "last-modified",
      "content-disposition",
      "retry-after",
      "cf-cache-status",
      "age",
    ]) {
      const val = upstreamResp.headers.get(h);
      if (val) respHeaders.set(h, val);
    }
    respHeaders.set("x-proxy-by", "ffbb-directus-worker");
    respHeaders.set("x-upstream-status", String(upstreamResp.status));

    const effectiveCacheTtl =
      upstreamResp.status >= 200 && upstreamResp.status < 300
        ? ttl
        : upstreamResp.status === 404 && url.pathname.startsWith("/assets/")
          ? 300
          : 0;

    if (
      request.method === "GET" &&
      effectiveCacheTtl > 0 &&
      typeof caches !== "undefined"
    ) {
      respHeaders.set("x-worker-cache-status", "MISS");
      const clientResp = new Response(upstreamResp.body, {
        status: upstreamResp.status,
        statusText: upstreamResp.statusText,
        headers: respHeaders,
      });
      const cacheClone = clientResp.clone();
      const cacheHeaders = new Headers(cacheClone.headers);
      cacheHeaders.set("cache-control", `public, max-age=${effectiveCacheTtl}`);
      cacheHeaders.delete("set-cookie");
      cacheHeaders.delete("vary");
      const cacheEntry = new Response(cacheClone.body, {
        status: cacheClone.status,
        statusText: cacheClone.statusText,
        headers: cacheHeaders,
      });
      if (ctx && typeof ctx.waitUntil === "function") {
        ctx.waitUntil(caches.default.put(cacheKey, cacheEntry));
      } else {
        await caches.default.put(cacheKey, cacheEntry);
      }
      return clientResp;
    }

    respHeaders.set(
      "x-worker-cache-status",
      upstreamResp.headers.get("cf-cache-status") || "BYPASS"
    );

    return new Response(upstreamResp.body, {
      status: upstreamResp.status,
      statusText: upstreamResp.statusText,
      headers: respHeaders,
    });
  },
};
