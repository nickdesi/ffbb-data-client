const UPSTREAM_ORIGINS = ["https://api.ffbb.com", "https://api.ffbb.app"];
const ALLOWED_PREFIXES = ["/items/", "/assets/", "/json/", "/server/"];
const DEFAULT_UA = "FFBB/2.4.1 (Linux; U; Android 14; com.ffbb.ffbb; Build/2412)";
const UPSTREAM_TIMEOUT_MS = 12000;
const WAF_403_NEGATIVE_CACHE_SECONDS = 60;

function edgeCacheTtlSeconds(pathname) {
  if (pathname.startsWith("/items/configuration")) {
    return 60;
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
    return 180;
  }
  return 30;
}

function buildNormalizedCacheKey(url) {
  const params = new URLSearchParams(url.searchParams);
  params.delete("_");
  params.delete("t");
  params.delete("cachebuster");
  params.sort();
  const qs = params.toString();
  return new Request(
    "https://ffbb-directus-cache.internal" + url.pathname + (qs ? "?" + qs : ""),
    { method: "GET" }
  );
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
    const cacheKey = buildNormalizedCacheKey(url);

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

    const auth = request.headers.get("authorization");
    if (auth) upstreamHeaders.set("authorization", auth);
    const ifNoneMatch = request.headers.get("if-none-match");
    if (ifNoneMatch) upstreamHeaders.set("if-none-match", ifNoneMatch);
    const ifModifiedSince = request.headers.get("if-modified-since");
    if (ifModifiedSince)
      upstreamHeaders.set("if-modified-since", ifModifiedSince);

    let upstreamResp = null;
    let usedOrigin = UPSTREAM_ORIGINS[0];
    let lastErr = null;
    for (const origin of UPSTREAM_ORIGINS) {
      usedOrigin = origin;
      const upstreamUrl = origin + url.pathname + url.search;
      try {
        const resp = await fetch(upstreamUrl, {
          method: request.method,
          headers: upstreamHeaders,
          redirect: "follow",
          signal: AbortSignal.timeout(UPSTREAM_TIMEOUT_MS),
        });
        const ct = (resp.headers.get("content-type") || "").toLowerCase();
        if (resp.status === 403 && ct.includes("text/html")) {
          upstreamResp = resp;
          continue;
        }
        upstreamResp = resp;
        break;
      } catch (err) {
        lastErr = err;
      }
    }

    if (!upstreamResp) {
      const isTimeout = lastErr && lastErr.name === "TimeoutError";
      return new Response(
        JSON.stringify({
          error: isTimeout ? "Gateway Timeout" : "Bad Gateway",
          upstream: usedOrigin,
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

    const upstreamCt = (
      upstreamResp.headers.get("content-type") || ""
    ).toLowerCase();
    const isWafHtml403 =
      upstreamResp.status === 403 && upstreamCt.includes("text/html");

    const effectiveCacheTtl =
      upstreamResp.status >= 200 && upstreamResp.status < 300
        ? ttl
        : upstreamResp.status === 404 && url.pathname.startsWith("/assets/")
          ? 300
          : isWafHtml403
            ? WAF_403_NEGATIVE_CACHE_SECONDS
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
