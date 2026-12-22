const UPSTREAM_ORIGIN = "https://api.ffbb.com";
const ALLOWED_PREFIXES = ["/items/", "/assets/", "/json/", "/server/"];
const DEFAULT_UA = "FFBB/2.4.1 (Linux; U; Android 14; com.ffbb.ffbb; Build/2412)";
const UPSTREAM_TIMEOUT_MS = 12000;

function edgeCacheTtlByStatus(pathname) {
  if (pathname.startsWith("/assets/")) {
    return { "200-299": 86400, 404: 300, "400-599": 0 };
  }
  if (pathname.startsWith("/json/lives")) {
    return { "200-299": 15, "400-599": 0 };
  }
  if (
    pathname.startsWith("/items/ffbbserver_salles") ||
    pathname.startsWith("/items/ffbbserver_saisons") ||
    pathname.startsWith("/items/ffbbserver_competitions")
  ) {
    return { "200-299": 600, "400-599": 0 };
  }
  if (pathname.startsWith("/items/")) {
    return { "200-299": 60, "400-599": 0 };
  }
  return { "200-299": 30, "400-599": 0 };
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
  async fetch(request, env) {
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
    if (request.method === "GET") {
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
    respHeaders.set(
      "x-worker-cache-status",
      upstreamResp.headers.get("cf-cache-status") || "NONE"
    );

    return new Response(upstreamResp.body, {
      status: upstreamResp.status,
      statusText: upstreamResp.statusText,
      headers: respHeaders,
    });
  },
};
