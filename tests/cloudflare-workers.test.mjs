import test from "node:test";
import assert from "node:assert/strict";

import cron, { resolveConfig, dispatchMonitor } from "../cloudflare_cron_worker.js";
import ogp, { resolveDest, handle } from "../cloudflare_ogp_redirect_worker.js";

// ---------- cron worker ----------

test("cron: token 未設定は problems に出て dispatch しない", async () => {
  const cfg = resolveConfig({});
  assert.equal(cfg.repo, "mnaoki20081106-afk/X-Bunseki");
  assert.equal(cfg.ref, "main");
  assert.match(cfg.problems.join(" "), /GITHUB_TOKEN/);

  let called = false;
  const r = await dispatchMonitor({}, async () => { called = true; return new Response(null, { status: 204 }); });
  assert.equal(called, false);
  assert.equal(r.ok, false);
});

test("cron: dispatch は monitor.yml に ref 付きで POST し 204 を成功扱い", async () => {
  let seen;
  const r = await dispatchMonitor(
    { GITHUB_TOKEN: "tok", GITHUB_REPO: "o/r", GITHUB_REF: "main" },
    async (url, init) => { seen = { url, init }; return new Response(null, { status: 204 }); }
  );
  assert.equal(r.ok, true);
  assert.equal(seen.url, "https://api.github.com/repos/o/r/actions/workflows/monitor.yml/dispatches");
  assert.equal(seen.init.method, "POST");
  assert.equal(seen.init.headers.Authorization, "Bearer tok");
  assert.deepEqual(JSON.parse(seen.init.body), { ref: "main" });
});

test("cron: GitHub がエラーを返したら ok=false と本文を返す", async () => {
  const r = await dispatchMonitor(
    { GITHUB_TOKEN: "tok" },
    async () => new Response('{"message":"Bad credentials"}', { status: 401 })
  );
  assert.equal(r.ok, false);
  assert.equal(r.status, 401);
  assert.match(r.reason, /Bad credentials/);
});

test("cron: fetch ハンドラは設定状況を返し、token なしは 503", async () => {
  const res = await cron.fetch(new Request("https://w.example/"), {});
  assert.equal(res.status, 503);
  const body = await res.json();
  assert.equal(body.token_configured, false);

  const ok = await cron.fetch(new Request("https://w.example/"), { GITHUB_TOKEN: "x" });
  assert.equal(ok.status, 200);
});

test("cron: /run は RUN_SECRET 一致時のみ起動", async () => {
  const denied = await cron.fetch(new Request("https://w.example/run", { method: "POST" }), { RUN_SECRET: "s" });
  assert.equal(denied.status, 401);
});

// ---------- redirect worker ----------

const DEST = "https://example.com/item/1";
const mkReq = (u = DEST) =>
  new Request(`https://x-go.example/?u=${encodeURIComponent(u)}`);

test("redirect: u にそのまま 302", async () => {
  const res = await handle(mkReq());
  assert.equal(res.status, 302);
  assert.equal(res.headers.get("Location"), DEST);
  assert.equal(res.headers.get("Cache-Control"), "no-store");
});

test("redirect: u は http/https のみ、未指定は 400", () => {
  assert.match(resolveDest(new URLSearchParams({ u: "javascript:alert(1)" })).error, /http\/https/);
  assert.match(resolveDest(new URLSearchParams({})).error, /u /);
  assert.ok(resolveDest(new URLSearchParams({ u: "https://shop.example/x" })).dest);
});

test("redirect: 不正パラメータは 400、/ 以外は 404", async () => {
  const bad = await handle(new Request("https://x-go.example/?u=nope"));
  assert.equal(bad.status, 400);
  const nf = await handle(new Request("https://x-go.example/other"));
  assert.equal(nf.status, 404);
  assert.equal(typeof ogp.fetch, "function");
});
