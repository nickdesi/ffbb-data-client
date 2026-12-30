import assert from "node:assert/strict";
import test from "node:test";

import worker from "./worker.js";

test("returns an upstream WAF denial without contacting another origin", async (t) => {
  const fetch = t.mock.method(globalThis, "fetch", async () =>
    new Response("<html>Denied</html>", {
      status: 403,
      headers: { "content-type": "text/html" },
    })
  );

  const response = await worker.fetch(
    new Request("https://proxy.example/items/test", {
      headers: { "x-ffbb-proxy-secret": "test-only" },
    }),
    { PROXY_SECRET: "test-only" },
    {}
  );

  assert.equal(response.status, 403);
  assert.equal(fetch.mock.callCount(), 1);
});
