// Local checks for worker/index.js with a mocked fetch (no network, no secrets).
// Run: node test_worker.mjs
import worker from "./worker/index.js";
import assert from "node:assert/strict";
import fs from "node:fs";

// the static player served by the worker must be an exact copy of the UI source
assert.equal(
  fs.readFileSync(new URL("./public/index.html", import.meta.url), "utf8"),
  fs.readFileSync(new URL("./player.html", import.meta.url), "utf8"),
  "public/index.html is stale: run cp player.html public/index.html",
);

const TOKEN = "test-token-123";
const TIKTOK_COOKIES = "sessionid=abc123; sid_tt=abc123; tt_csrf_token=zzz";
const ENV = {
  ACCESS_TOKEN: TOKEN,
  TIKTOK_COOKIES,
  ASSETS: { fetch: async () => new Response("<!doctype html><title>player</title>", { headers: { "content-type": "text/html" } }) },
};

const VIDEO = (n) => `https://v16-webapp-prime.us.tiktok.com/video/tos/useast2a/ep${n}.mp4?x=${n}`;
const calls = [];
const itemDetailIds = [];
let episodeListCalls = 0;

function itemStruct(id, n) {
  return {
    id: String(id),
    desc: `episode ${n}`,
    author: { uniqueId: "bluehourtales_id", id: "author-1" },
    video: { playAddr: VIDEO(n), downloadAddr: `https://v16-webapp-prime.us.tiktok.com/video/tos/download/ep${n}.mp4`, duration: 87500 },
    dramaInfo: {
      dramaID: "7720931134594438150",
      dramaName: "The Unruly Door to Ancient Dynasties",
      numVideos: 165,
      themes: [{ tagVal: "rebirth" }],
      isLimitedFree: true,
      DramaVideoData: { EpisodeNumber: n, TranslatedDescription: `Episode ${n} desc` },
    },
  };
}

globalThis.fetch = async (input, init = {}) => {
  const url = new URL(typeof input === "string" ? input : input.url);
  const headers = {};
  const h = init.headers || {};
  for (const k of Object.keys(h)) headers[k.toLowerCase()] = h[k];
  calls.push({ url: url.toString(), host: url.hostname, path: url.pathname, headers, method: init.method || "GET" });

  if (url.hostname === "vt.tiktok.com") {
    return new Response(null, { status: 302, headers: { location: "https://www.tiktok.com/@bluehourtales_id/video/7720992272694775041?_r=1" } });
  }
  if (url.hostname === "www.tiktok.com" && url.pathname === "/api/item/detail/") {
    const id = url.searchParams.get("itemId");
    itemDetailIds.push(id);
    if (id === "403") return new Response(JSON.stringify({ statusCode: 10201, statusMsg: "waf" }), { status: 403 });
    if (id === "999") {
      return Response.json({
        statusCode: 0,
        itemInfo: { itemStruct: itemStruct("999", 9) },
      });
    }
    const n = id === "7720992272694775041" ? 4 : 2;
    return Response.json({ statusCode: 0, itemInfo: { itemStruct: itemStruct(id, n) } });
  }
  if (url.hostname === "www.tiktok.com" && url.pathname === "/api/drama/detail/") {
    return Response.json({
      statusCode: 0,
      dramaInfo: {
        dramaID: "7720931134594438150", dramaName: "The Unruly Door to Ancient Dynasties",
        description: "A door opens to another age.", numVideos: 165,
        author: { user: { uniqueId: "bluehourtales_id", id: "author-1" } },
        cover: { UrlList: ["https://p16-sign.tiktokcdn.com/cover.jpg"] },
      },
    });
  }
  if (url.hostname === "www.tiktok.com" && url.pathname === "/api/drama/episode/item_list/") {
    episodeListCalls++;
    const list = [];
    for (let n = 1; n <= 165; n++) {
      list.push({
        id: (7720992272694775041n + BigInt(n - 4)).toString(),
        desc: `episode ${n}`,
        video: { playAddr: VIDEO(n), bitrateInfo: [{ PlayAddr: { UrlList: [VIDEO(n)] } }], cover: `https://p16-sign.tiktokcdn.com/cover${n}.jpg`, duration: 87500 + n },
        dramaInfo: { DramaVideoData: { EpisodeNumber: n, TranslatedDescription: `Episode ${n} desc` } },
      });
    }
    return Response.json({ statusCode: 0, itemList: list, hasMore: false, totalEpisodeCount: 165, cursor: "165" });
  }
  if (url.hostname === "v16-webapp-prime.us.tiktok.com") {
    if (url.searchParams.get("big")) {
      return new Response("x", { status: 200, headers: { "content-type": "video/mp4", "content-length": String(64 * 1024 * 1024 + 1) } });
    }
    const bytes = new Uint8Array(2001).fill(7);
    if (headers.range) {
      return new Response(bytes, {
        status: 206,
        headers: {
          "content-type": "video/mp4", "content-range": "bytes 0-2000/8806543",
          "accept-ranges": "bytes", "content-length": "2001", etag: '"abc"',
        },
      });
    }
    return new Response(bytes, { status: 200, headers: { "content-type": "video/mp4", "content-length": "2001", "accept-ranges": "bytes" } });
  }
  throw new Error(`unexpected fetch ${url}`);
};

const BASE = "https://tiktok-series-player-7hnfnd.freebuff.site";
const req = (path, opts = {}) => {
  const headers = new Headers(opts.headers || {});
  return new Request(new URL(path, BASE).toString(), { method: opts.method || "GET", headers });
};
const call = (path, opts = {}) => worker.fetch(req(path, opts), opts.env || ENV);
const auth = { Authorization: `Bearer ${TOKEN}` };

// --- auth gate / healthz ---------------------------------------------------
{
  let r = await call("/healthz");
  assert.equal(r.status, 200);
  assert.deepEqual(await r.json(), { ok: true });
  r = await call("/api/status");
  assert.equal(r.status, 401);
  assert.deepEqual(await r.json(), { error: "unauthorized" });
  r = await call("/media?u=" + encodeURIComponent(VIDEO(1)));
  assert.equal(r.status, 401);
  r = await call("/api/status", { headers: { Authorization: "Bearer wrong" } });
  assert.equal(r.status, 401);
  r = await call("/api/status", { headers: { Cookie: "tsp_auth=wrong" } });
  assert.equal(r.status, 401);
  // ?k= sets the HttpOnly cookie once and serves the page
  r = await call("/?k=" + TOKEN);
  assert.equal(r.status, 200);
  const sc = r.headers.get("set-cookie") || "";
  assert.match(sc, /^tsp_auth=test-token-123; Path=\/; HttpOnly; SameSite=Lax; Max-Age=31536000; Secure$/);
  assert.match(await r.text(), /player/);
  // cookie works
  r = await call("/api/status", { headers: { Cookie: `tsp_auth=${TOKEN}` } });
  assert.equal(r.status, 200);
  const st = await r.json();
  assert.deepEqual(st, { loggedIn: true, cookies: 3, interactive: false });
  // no ACCESS_TOKEN secret -> fail closed
  r = await call("/api/status", { env: { TIKTOK_COOKIES, ASSETS: ENV.ASSETS } });
  assert.equal(r.status, 503);
  r = await call("/healthz", { env: { ASSETS: ENV.ASSETS } });
  assert.equal(r.status, 200);
  // not logged in when sessionid/sid_tt missing
  r = await call("/api/status", { headers: auth, env: { ACCESS_TOKEN: TOKEN, TIKTOK_COOKIES: "tt_chain_token=x; foo=bar" } });
  assert.equal((await r.json()).loggedIn, false);
}

// --- resolve ---------------------------------------------------------------
let resolved;
{
  const r = await call("/api/resolve?url=" + encodeURIComponent("https://vt.tiktok.com/ZStNyHvkD/"), { headers: auth });
  assert.equal(r.status, 200);
  resolved = await r.json();
  assert.equal(resolved.drama.dramaId, "7720931134594438150");
  assert.equal(resolved.drama.name, "The Unruly Door to Ancient Dynasties");
  assert.equal(resolved.drama.description, "A door opens to another age.");
  assert.equal(resolved.drama.numVideos, 165);
  assert.equal(resolved.drama.handle, "bluehourtales_id");
  assert.equal(resolved.episodes.length, 165);
  assert.equal(resolved.episodes[0].number, 1);
  assert.equal(resolved.episodes[0].cover, "https://p16-sign.tiktokcdn.com/cover1.jpg");
  assert.equal(resolved.episodes[0].playUrl, VIDEO(1));
  assert.equal(resolved.episodes[164].number, 165);
  assert.equal(resolved.total, 165);
  assert.equal(resolved.current.itemId, "7720992272694775041");
  assert.equal(resolved.current.number, 4);
  assert.equal(resolved.current.playUrl, VIDEO(4));
  // every TikTok call carried the Cookie header, the episode list carried the measured params
  const ttCalls = calls.filter((c) => c.host === "www.tiktok.com");
  assert.ok(ttCalls.length >= 3);
  for (const c of ttCalls) {
    assert.equal(c.headers.cookie, TIKTOK_COOKIES, `cookie missing on ${c.url}`);
    assert.equal(c.headers.referer, "https://www.tiktok.com/");
  }
  const el = calls.filter((c) => c.path === "/api/drama/episode/item_list/");
  assert.equal(el.length, 1);
  const p = new URL(el[0].url).searchParams;
  assert.equal(p.get("aid"), "1988");
  assert.equal(p.get("dramaID"), "7720931134594438150");
  assert.equal(p.get("cursor"), "0");
  assert.equal(p.get("count"), "42");
  assert.equal(p.get("language"), "en");
  const det = calls.filter((c) => c.path === "/api/item/detail/");
  assert.equal(det.length, 1, "resolve does one item detail call");
  const dp = new URL(det[0].url).searchParams;
  assert.equal(dp.get("aid"), "1988");
  assert.equal(dp.get("itemId"), "7720992272694775041");
  assert.equal(dp.get("language"), "en");
  assert.equal(dp.get("region"), "US");
  assert.equal(dp.get("storeRegion"), "US");
  assert.equal(calls.filter((c) => c.path === "/api/drama/detail/").length, 1);
}

// --- play from the episode list: no /api/item/detail call -----------------
{
  const before = itemDetailIds.length;
  let r = await call("/api/play?id=7720992272694775039&handle=bluehourtales_id", { headers: auth });
  assert.equal(r.status, 200);
  let j = await r.json();
  assert.equal(j.url, VIDEO(2));
  assert.equal(j.candidates[0], VIDEO(2));
  assert.equal(itemDetailIds.length, before, "episode-list playAddr must not call item/detail");
  // second call is a cache hit, still no item detail
  r = await call("/api/play?id=7720992272694775039&handle=bluehourtales_id", { headers: auth });
  j = await r.json();
  assert.equal(j.cached, true);
  assert.equal(itemDetailIds.length, before);
  // force=1 bypasses the cache and uses the item detail fallback
  r = await call("/api/play?id=7720992272694775041&handle=bluehourtales_id&force=1", { headers: auth });
  assert.equal(r.status, 200);
  j = await r.json();
  assert.equal(j.cached, false);
  assert.equal(j.url, VIDEO(4));
  assert.equal(itemDetailIds.length, before + 1);
}

// --- play fallback for an unknown id --------------------------------------
{
  const before = itemDetailIds.length;
  let r = await call("/api/play?id=999&handle=x", { headers: auth });
  assert.equal(r.status, 200);
  let j = await r.json();
  assert.equal(j.url, VIDEO(9));
  assert.equal(j.cached, false);
  assert.equal(itemDetailIds.length, before + 1);
  r = await call("/api/play?id=999&handle=x", { headers: auth });
  j = await r.json();
  assert.equal(j.cached, true);
  assert.equal(itemDetailIds.length, before + 1);
}

// --- play 403: retry once 2 s later, then the WAF message -----------------
{
  const before = itemDetailIds.length;
  const t0 = Date.now();
  const r = await call("/api/play?id=403&handle=x", { headers: auth });
  const ms = Date.now() - t0;
  assert.equal(r.status, 422);
  const j = await r.json();
  assert.match(j.error, /http 403/);
  assert.match(j.error, /wait a minute and retry/);
  assert.equal(itemDetailIds.length - before, 2);
  assert.ok(ms >= 1900, `retry should wait ~2 s, waited ${ms}`);
}

// --- media proxy -----------------------------------------------------------
{
  calls.length = 0;
  let r = await call("/media?u=" + encodeURIComponent(VIDEO(4)), { headers: Object.assign({ Range: "bytes=0-2000" }, auth) });
  assert.equal(r.status, 206);
  assert.equal(r.headers.get("content-type"), "video/mp4");
  assert.equal(r.headers.get("content-range"), "bytes 0-2000/8806543");
  assert.equal(r.headers.get("accept-ranges"), "bytes");
  assert.equal(r.headers.get("cache-control"), "no-store");
  assert.equal((await r.arrayBuffer()).byteLength, 2001);
  const up = calls.find((c) => c.host === "v16-webapp-prime.us.tiktok.com");
  assert.equal(up.headers.cookie, TIKTOK_COOKIES);
  assert.equal(up.headers.referer, "https://www.tiktok.com/");
  assert.equal(up.headers.origin, "https://www.tiktok.com");
  assert.equal(up.headers.range, "bytes=0-2000");

  // no Range -> 200, no content-range
  r = await call("/media?u=" + encodeURIComponent(VIDEO(4)), { headers: auth });
  assert.equal(r.status, 200);
  assert.equal(r.headers.get("content-range"), null);
  assert.equal(r.headers.get("content-length"), "2001");

  // > 64 MB -> 413
  r = await call("/media?u=" + encodeURIComponent(VIDEO(4) + "&big=1"), { headers: auth });
  assert.equal(r.status, 413);
  assert.match((await r.json()).error, /64 MB/);

  // host allowlist
  r = await call("/media?u=" + encodeURIComponent("https://evil.example.com/a.mp4"), { headers: auth });
  assert.equal(r.status, 400);
  r = await call("/media?u=" + encodeURIComponent("https://v16-webapp-prime.us.tiktok.com.evil.com/a.mp4"), { headers: auth });
  assert.equal(r.status, 400);
  r = await call("/media?u=" + encodeURIComponent("https://www.tiktok.com/"), { headers: auth });
  // www.tiktok.com IS allowed (suffix .tiktok.com), the mock does not serve it -> 502
  assert.ok([400, 502].includes(r.status));
}

// --- misc routes -----------------------------------------------------------
{
  let r = await call("/api/login", { method: "POST", headers: auth });
  assert.equal(r.status, 409);
  assert.equal((await r.json()).error, "hosted mode: no window to log into; set TIKTOK_COOKIES");
  r = await call("/api/cookies", { headers: auth });
  assert.equal(r.status, 404);
  r = await call("/nope", { headers: auth });
  assert.equal(r.status, 404);
  r = await call("/api/resolve?url=", { headers: auth });
  assert.equal(r.status, 400);
  r = await call("/api/play", { headers: auth });
  assert.equal(r.status, 400);
  r = await call("/api/resolve?url=" + encodeURIComponent("hello world"), { headers: auth });
  assert.equal(r.status, 400);
  r = await call("/api/resolve?url=" + encodeURIComponent("https://www.tiktok.com/@x/video/1"), { headers: auth });
  assert.equal(r.status, 200); // mocked detail for id 1 returns ep 2
}

console.log("ALL WORKER TESTS PASSED");
