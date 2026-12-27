// TikTok series player - Freebuff Sites worker (Cloudflare Workers runtime).
//
// Cookie-only path: no Chromium, no Playwright, no signature.
// TIKTOK_COOKIES (raw Cookie header string) + ACCESS_TOKEN are Worker secrets.
//
// Routes (every route except /healthz needs ACCESS_TOKEN: ?k=<token> once, the HttpOnly
// cookie it sets, or Authorization: Bearer <token>):
//   GET  /                      player page (static asset)
//   GET  /healthz               {"ok":true}, no auth
//   GET  /api/status            {loggedIn, cookies, interactive:false}
//   POST /api/login             409 (hosted mode has no window)
//   GET  /api/resolve?url=      short link -> item detail -> drama detail + episode list
//   GET  /api/play?id=&handle=  playAddr for one episode (episode list first, item detail fallback)
//   GET  /api/episodes?id=      cached episode list for a dramaID
//   GET  /media?u=              stream playAddr with cookies + Referer + Origin, Range passed, 64 MB cap

const TT = "https://www.tiktok.com";
const UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36";
const AUTH_COOKIE = "tsp_auth";
const PLAY_TTL = 25 * 60 * 1000;   // 25 minutes
const EP_TTL = 25 * 60 * 1000;
const EPISODE_PAGE_SIZE = 42;
const MAX_MEDIA_BYTES = 64 * 1024 * 1024;
const MEDIA_HOST_SUFFIXES = [".tiktok.com", ".tiktokcdn.com", ".tiktokv.com"];
const HOSTED_LOGIN_ERROR = "hosted mode: no window to log into; set TIKTOK_COOKIES";
const URL_RE = /https?:\/\/[^\s"'<>]+/;
const SHORT_HOSTS = ["vt.tiktok.com", "vm.tiktok.com", "vt.tiktokv.com"];

// in-memory caches (per isolate; lost when the isolate goes away)
const epCache = new Map();      // dramaID -> {res, ts}
const epIndex = new Map();      // itemId -> {playUrl, downloadUrl, duration, desc, ts, dramaId}
const playCache = new Map();    // itemId -> {itemId, url, candidates, desc, duration, ts, cached}

class HttpError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

// ------------------------------------------------------------------ helpers

function json(obj, status = 200, extra = {}) {
  const headers = new Headers({ "content-type": "application/json; charset=utf-8", "cache-control": "no-store" });
  for (const [k, v] of Object.entries(extra)) headers.append(k, v);
  return new Response(JSON.stringify(obj), { status, headers });
}

function text(body, status = 200) {
  return new Response(body, {
    status,
    headers: { "content-type": "text/plain; charset=utf-8", "cache-control": "no-store" },
  });
}

function cookieHeader(env) {
  let raw = String(env.TIKTOK_COOKIES || "").trim();
  if (/^cookie:/i.test(raw)) raw = raw.slice(raw.indexOf(":") + 1).trim();
  return raw;
}

function parseCookiePairs(raw) {
  const out = [];
  for (const part of String(raw || "").split(";")) {
    const i = part.indexOf("=");
    if (i < 0) continue;
    const name = part.slice(0, i).trim();
    const value = part.slice(i + 1).trim();
    if (name) out.push([name, value]);
  }
  return out;
}

function cookieValue(header, name) {
  for (const [k, v] of parseCookiePairs(header)) if (k === name) return v;
  return "";
}

function loginStatus(env) {
  const pairs = parseCookiePairs(cookieHeader(env));
  const map = new Map(pairs);
  const has = (n) => !!(map.get(n) || "").trim();
  const live = pairs.filter(([, v]) => v !== "").length;
  return { loggedIn: has("sessionid") || has("sid_tt"), cookies: live, interactive: false };
}

async function sha256(str) {
  const buf = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(str));
  return new Uint8Array(buf);
}

// constant-time token compare (hash both sides so the loop length is fixed)
async function tokenOk(given, expected) {
  if (!given || !expected) return false;
  const [a, b] = await Promise.all([sha256(given), sha256(expected)]);
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a[i] ^ b[i];
  return diff === 0;
}

// returns null (allowed) or a 401 Response
async function checkAuth(request, env, url) {
  const expected = String(env.ACCESS_TOKEN || "").trim();
  if (!expected) return json({ error: "ACCESS_TOKEN is not set on the worker" }, 503);
  const auth = request.headers.get("Authorization") || "";
  if (/^bearer /i.test(auth) && await tokenOk(auth.slice(7).trim(), expected)) {
    return { ok: true, setCookie: "" };
  }
  const k = url.searchParams.get("k") || "";
  if (k && await tokenOk(k, expected)) {
    const secure = url.protocol === "https:" ? "; Secure" : "";
    return {
      ok: true,
      setCookie: `${AUTH_COOKIE}=${k}; Path=/; HttpOnly; SameSite=Lax; Max-Age=31536000${secure}`,
    };
  }
  const c = cookieValue(request.headers.get("Cookie") || "", AUTH_COOKIE);
  if (c && await tokenOk(c, expected)) return { ok: true, setCookie: "" };
  return json({ error: "unauthorized" }, 401);
}

function withSetCookie(res, cookie) {
  if (!cookie) return res;
  const h = new Headers(res.headers);
  h.append("Set-Cookie", cookie);
  return new Response(res.body, { status: res.status, statusText: res.statusText, headers: h });
}

function extractUrl(value) {
  const m = URL_RE.exec(value || "");
  if (!m) throw new HttpError(400, "no url found in the pasted text");
  return m[0].replace(/[),.]+$/, "");
}

function firstUrl(obj) {
  if (typeof obj === "string") return obj;
  if (obj && typeof obj === "object") {
    const list = obj.UrlList || obj.url_list || obj.urlList;
    if (Array.isArray(list) && list.length) return list[0];
    if (typeof obj.url === "string") return obj.url;
  }
  return "";
}

function zoomCover(z) {
  if (z && typeof z === "object") {
    for (const k of ["720", "960", "480", "240"]) if (typeof z[k] === "string" && z[k]) return z[k];
  }
  return "";
}

function coverOf(v) {
  if (!v) return "";
  const direct = firstUrl(v.cover);
  if (direct) return direct;
  const zoom = zoomCover(v.cover);
  if (zoom) return zoom;
  return zoomCover(v.zoomCover) || firstUrl(v.originCover) || firstUrl(v.dynamicCover);
}

function mediaCandidates(v) {
  const out = [];
  const add = (u) => {
    if (typeof u !== "string") return;
    u = u.trim();
    if (u && !out.includes(u)) out.push(u);
  };
  if (!v) return out;
  add(firstUrl(v.playAddr) || (typeof v.playAddr === "string" ? v.playAddr : ""));
  add(firstUrl(v.downloadAddr) || (typeof v.downloadAddr === "string" ? v.downloadAddr : ""));
  for (const b of v.bitrateInfo || []) {
    const p = (b && (b.PlayAddr || b.playAddr)) || {};
    add(firstUrl(p) || (typeof p === "string" ? p : ""));
  }
  return out;
}

function slimEpisode(it) {
  const di = it.dramaInfo || {};
  const dvd = di.DramaVideoData || {};
  const v = it.video || {};
  const cands = mediaCandidates(v);
  return {
    id: String(it.id ?? it.itemId ?? it.awemeId ?? ""),
    number: dvd.EpisodeNumber ?? it.episodeNumber ?? null,
    desc: dvd.TranslatedDescription || it.desc || "",
    duration: v.duration || 0,
    cover: coverOf(v),
    playUrl: cands[0] || "",
    downloadUrl: cands[1] || "",
  };
}

// ------------------------------------------------------------------ TikTok API

function apiHeaders(env, extra = {}) {
  const h = {
    "User-Agent": UA,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.tiktok.com/",
  };
  const cookie = cookieHeader(env);
  if (cookie) h["Cookie"] = cookie;
  return Object.assign(h, extra);
}

async function ttGet(env, path, params) {
  const url = new URL(path, TT);
  for (const [k, v] of Object.entries(params || {})) {
    if (v !== undefined && v !== null) url.searchParams.set(k, String(v));
  }
  let res;
  try {
    res = await fetch(url.toString(), { headers: apiHeaders(env) });
  } catch (e) {
    return { status: 0, json: null, text: "", error: String(e) };
  }
  const raw = await res.text();
  let data = null;
  try { data = JSON.parse(raw); } catch (e) { /* not json */ }
  return { status: res.status, json: data, text: raw };
}

function apiFail(what, r, extra = "") {
  const msg = (r.json && (r.json.statusMsg || r.json.status_msg)) || "";
  return new HttpError(422,
    `${what} answered http ${r.status}${r.json && r.json.statusCode !== undefined ? " statusCode " + r.json.statusCode : ""}` +
    `${msg ? " (" + msg + ")" : ""}${extra ? " - " + extra : ""}`);
}

async function itemDetail(env, itemId) {
  return ttGet(env, "/api/item/detail/", {
    aid: "1988", itemId, language: "en", region: "US", storeRegion: "US",
  });
}

async function dramaDetail(env, dramaId) {
  return ttGet(env, "/api/drama/detail/", {
    aid: "1988", dramaID: dramaId, language: "en", region: "US", storeRegion: "US",
  });
}

async function episodeList(env, dramaId) {
  const now = Date.now();
  const hit = epCache.get(dramaId);
  if (hit && now - hit.ts < EP_TTL) return hit.res;

  const episodes = [];
  let cursor = "0";
  let total = null;
  for (let page = 0; page < 30; page++) {
    const r = await ttGet(env, "/api/drama/episode/item_list/", {
      aid: "1988", dramaID: dramaId, cursor, count: EPISODE_PAGE_SIZE, language: "en", coverFormat: "2",
    });
    if (r.status !== 200 || !r.json || r.json.statusCode !== 0) {
      throw apiFail("episode list", r, cookieHeader(env) ? "" : "TIKTOK_COOKIES is empty");
    }
    const j = r.json;
    total = j.totalEpisodeCount || total;
    for (const it of j.itemList || []) {
      const ep = slimEpisode(it);
      if (ep.playUrl) {
        epIndex.set(ep.id, {
          playUrl: ep.playUrl, downloadUrl: ep.downloadUrl, duration: ep.duration,
          desc: ep.desc, ts: Date.now(), dramaId,
        });
      }
      episodes.push(ep);
    }
    if (!j.hasMore) break;
    const next = String(j.cursor ?? cursor);
    if (next === cursor) break;
    cursor = next;
  }
  const res = { episodes, total };
  epCache.set(dramaId, { res, ts: Date.now() });
  return res;
}

// ------------------------------------------------------------------ link resolve

async function expandShortLink(urlStr, env) {
  let cur = urlStr;
  const headers = { "User-Agent": UA, "Accept": "*/*" };
  const cookie = cookieHeader(env);
  if (cookie) headers["Cookie"] = cookie;
  for (let hop = 0; hop < 5; hop++) {
    const u = new URL(cur);
    const isShort = SHORT_HOSTS.some((h) => u.hostname === h || u.hostname.endsWith("." + h)) || u.pathname.includes("/t/");
    if (!isShort) return cur;
    let r;
    try {
      r = await fetch(cur, { headers, redirect: "manual" });
    } catch (e) {
      throw new HttpError(422, `short link fetch failed: ${e}`);
    }
    const loc = r.headers.get("location");
    if (loc) {
      cur = new URL(loc, cur).toString();
      continue;
    }
    // no Location header: let the runtime follow redirects and report the final url
    try {
      const r2 = await fetch(cur, { headers, redirect: "follow" });
      if (r2.url) return r2.url;
    } catch (e) { /* ignore */ }
    return cur;
  }
  return cur;
}

function parseVideoUrl(urlStr) {
  let u;
  try { u = new URL(urlStr); } catch (e) { throw new HttpError(400, `not a TikTok video url: ${urlStr}`); }
  const host = u.hostname.toLowerCase();
  if (!(host === "tiktok.com" || host.endsWith(".tiktok.com"))) {
    throw new HttpError(400, `not a TikTok url: ${urlStr}`);
  }
  const m = /\/@([A-Za-z0-9._]+)\/(?:video|photo)\/(\d+)/.exec(u.pathname);
  if (m) return { handle: m[1], itemId: m[2] };
  const m2 = /\/(?:video|photo)\/(\d+)/.exec(u.pathname);
  if (m2) return { handle: "", itemId: m2[1] };
  throw new HttpError(400, `not a TikTok video url: ${urlStr}`);
}

async function resolveLink(env, pasted) {
  const raw = extractUrl(pasted);
  const expanded = await expandShortLink(raw, env);
  const { handle, itemId } = parseVideoUrl(expanded);

  const r = await itemDetail(env, itemId);
  if (r.status !== 200 || !r.json || r.json.statusCode !== 0) {
    throw apiFail("item detail", r, cookieHeader(env) ? "" : "TIKTOK_COOKIES is empty");
  }
  const item = (r.json.itemInfo && r.json.itemInfo.itemStruct) || {};
  if (!item || !Object.keys(item).length) {
    throw new HttpError(422, "item detail returned no item data - wait a minute and retry");
  }
  const drama = item.dramaInfo || {};
  if (!drama.dramaID) {
    throw new HttpError(422, "this video is not part of a TikTok short drama / series");
  }
  const dvd = drama.DramaVideoData || {};
  const video = item.video || {};
  const detail = await dramaDetail(env, drama.dramaID).catch(() => null);
  const dd = (detail && detail.json && detail.json.statusCode === 0 && detail.json.dramaInfo) || {};
  const author = (dd.author && dd.author.user) || {};
  const curCands = mediaCandidates(video);
  if (curCands[0]) {
    epIndex.set(String(itemId), {
      playUrl: curCands[0], downloadUrl: curCands[1] || "", duration: video.duration || 0,
      desc: dvd.TranslatedDescription || item.desc || "", ts: Date.now(), dramaId: String(drama.dramaID),
    });
  }

  const eps = await episodeList(env, String(drama.dramaID));
  const episodes = eps.episodes.slice().sort((a, b) => (Number(a.number) || 0) - (Number(b.number) || 0));

  return {
    drama: {
      dramaId: String(drama.dramaID),
      name: drama.dramaName || dd.dramaName || "",
      description: dd.description || drama.description || "",
      numVideos: dd.numVideos || drama.numVideos || 0,
      themes: (drama.themes || []).map((t) => t && t.tagVal).filter(Boolean),
      isLimitedFree: !!(dd.isLimitedFree || drama.isLimitedFree),
      cover: firstUrl(dd.cover) || zoomCover(dd.zoomCover) || firstUrl(drama.cover) || zoomCover(drama.zoomCover) || "",
      handle: author.uniqueId || (item.author && item.author.uniqueId) || handle || "",
      authorUid: drama.authorUID || author.id || "",
    },
    episodes,
    current: {
      itemId: String(itemId),
      number: dvd.EpisodeNumber ?? null,
      desc: dvd.TranslatedDescription || item.desc || "",
      playUrl: curCands[0] || "",
    },
    total: eps.total || episodes.length,
  };
}

// ------------------------------------------------------------------ play url

function playResult(itemId, url, candidates, meta, cached) {
  const rec = {
    itemId, url, candidates: candidates.length ? candidates : [url],
    desc: (meta && meta.desc) || "", duration: (meta && meta.duration) || 0,
    ts: Date.now(), cached: !!cached,
  };
  playCache.set(itemId, rec);
  const out = Object.assign({}, rec, { cached: !!cached });
  return out;
}

async function resolvePlay(env, itemId, handle, force) {
  const now = Date.now();
  const cached = playCache.get(itemId);
  if (cached && !force && now - cached.ts < PLAY_TTL) {
    return Object.assign({}, cached, { cached: true });
  }

  // 1. the episode list already carries video.playAddr: no /api/item/detail call needed
  if (!force) {
    const hit = epIndex.get(itemId);
    if (hit && hit.playUrl && now - hit.ts < PLAY_TTL) {
      return playResult(itemId, hit.playUrl, [hit.playUrl, hit.downloadUrl].filter(Boolean),
        { desc: hit.desc, duration: hit.duration }, true);
    }
  }

  // 2. fallback: /api/item/detail/ for this one item; one retry 2 s later on failure
  let last = null;
  for (let attempt = 1; attempt <= 2; attempt++) {
    const r = await itemDetail(env, itemId);
    if (r.status === 200 && r.json && r.json.statusCode === 0) {
      const item = (r.json.itemInfo && r.json.itemInfo.itemStruct) || {};
      const v = item.video || {};
      const cands = mediaCandidates(v);
      if (cands.length) {
        const dvd = ((item.dramaInfo || {}).DramaVideoData) || {};
        return playResult(itemId, cands[0], cands,
          { desc: dvd.TranslatedDescription || item.desc || "", duration: v.duration || 0 }, false);
      }
      last = { status: r.status, json: r.json, text: r.text };
    } else {
      last = r;
    }
    if (attempt === 1) await new Promise((res) => setTimeout(res, 2000));
  }

  const status = last ? last.status : 0;
  const msg = (last && last.json && (last.json.statusMsg || last.json.status_msg)) || "";
  const code = last && last.json && last.json.statusCode !== undefined ? ` statusCode ${last.json.statusCode}` : "";
  throw new HttpError(422,
    `item detail answered http ${status} with no play url${code}${msg ? " (" + msg + ")" : ""}` +
    ` - TikTok WAF / rate limit or empty TIKTOK_COOKIES; wait a minute and retry`);
}

// ------------------------------------------------------------------ media proxy

function mediaAllowed(target) {
  let u;
  try { u = new URL(target); } catch (e) { return false; }
  if (u.protocol !== "https:" && u.protocol !== "http:") return false;
  const host = u.hostname.toLowerCase();
  return MEDIA_HOST_SUFFIXES.some((s) => host === s.slice(1) || host.endsWith(s));
}

function cappedStream(src, max) {
  const reader = src.getReader();
  let sent = 0;
  let done = false;
  return new ReadableStream({
    async pull(controller) {
      if (done) return;
      let step;
      try { step = await reader.read(); } catch (e) { done = true; controller.error(e); return; }
      if (step.done) { done = true; controller.close(); return; }
      const chunk = step.value instanceof Uint8Array ? step.value : new Uint8Array(step.value);
      const room = max - sent;
      if (room <= 0) {
        done = true;
        try { await reader.cancel(); } catch (e) { /* ignore */ }
        controller.close();
        return;
      }
      const out = chunk.byteLength > room ? chunk.subarray(0, room) : chunk;
      sent += out.byteLength;
      controller.enqueue(out);
      if (sent >= max || chunk.byteLength > room) {
        done = true;
        try { await reader.cancel(); } catch (e) { /* ignore */ }
        controller.close();
      }
    },
    async cancel(reason) {
      done = true;
      try { await reader.cancel(reason); } catch (e) { /* ignore */ }
    },
  });
}

async function proxyMedia(request, env, target) {
  if (!target) return json({ error: "missing u" }, 400);
  if (!mediaAllowed(target)) return json({ error: "only tiktok media hosts" }, 400);

  const headers = {
    "User-Agent": UA,
    "Accept": "*/*",
    "Accept-Encoding": "identity",
    "Referer": "https://www.tiktok.com/",
    "Origin": "https://www.tiktok.com",
  };
  const cookie = cookieHeader(env);
  if (cookie) headers["Cookie"] = cookie;
  const range = request.headers.get("Range");
  if (range) headers["Range"] = range;

  let up;
  try {
    up = await fetch(target, { method: "GET", headers, redirect: "follow" });
  } catch (e) {
    return json({ error: `media fetch failed: ${e}` }, 502);
  }

  const lenRaw = up.headers.get("content-length");
  const len = lenRaw !== null && /^\d+$/.test(lenRaw.trim()) ? Number(lenRaw) : NaN;

  if (up.status === 200 && Number.isFinite(len) && len > MAX_MEDIA_BYTES) {
    try { if (up.body) await up.body.cancel(); } catch (e) { /* ignore */ }
    return json({ error: "media response is larger than 64 MB" }, 413);
  }

  const outHeaders = new Headers();
  for (const name of ["content-type", "content-range", "accept-ranges", "etag", "last-modified"]) {
    const v = up.headers.get(name);
    if (v) outHeaders.set(name, v);
  }
  outHeaders.set("cache-control", "no-store");

  let body = null;
  if (up.body && up.status !== 204 && up.status !== 304) {
    if (Number.isFinite(len) && len <= MAX_MEDIA_BYTES) {
      outHeaders.set("content-length", String(len));
      body = up.body;
    } else {
      body = cappedStream(up.body, MAX_MEDIA_BYTES);   // unknown length: cap while streaming
    }
  }
  return new Response(body, { status: up.status, statusText: up.statusText, headers: outHeaders });
}

// ------------------------------------------------------------------ fetch handler

async function route(request, env) {
  const url = new URL(request.url);
  const path = url.pathname;
  const method = request.method.toUpperCase();

  if (path === "/healthz" && (method === "GET" || method === "HEAD")) {
    return json({ ok: true });
  }

  const auth = await checkAuth(request, env, url);
  if (auth instanceof Response) return auth;
  const setCookie = auth.setCookie || "";

  try {
    if (method !== "GET" && method !== "HEAD" && method !== "POST") {
      return json({ error: "method not allowed" }, 405);
    }

    if (method === "POST") {
      if (path === "/api/login") return json({ error: HOSTED_LOGIN_ERROR }, 409);
      return json({ error: "not found" }, 404);
    }

    if (path === "/" || path === "/index.html") {
      if (!env.ASSETS) return json({ error: "player asset is not bound" }, 500);
      const assetUrl = new URL("/index.html", url);
      const res = await env.ASSETS.fetch(new Request(assetUrl.toString(), { method: "GET" }));
      const out = new Response(res.body, { status: res.status, headers: res.headers });
      out.headers.set("cache-control", "no-store");
      return withSetCookie(out, setCookie);
    }

    let res;
    if (path === "/api/status") {
      res = json(loginStatus(env));
    } else if (path === "/api/resolve") {
      const pasted = url.searchParams.get("url") || "";
      if (!pasted.trim()) return json({ error: "missing url" }, 400);
      res = json(await resolveLink(env, pasted));
    } else if (path === "/api/play") {
      const itemId = url.searchParams.get("id") || "";
      const handle = url.searchParams.get("handle") || "";
      const force = ["1", "true"].includes((url.searchParams.get("force") || "").toLowerCase());
      if (!itemId) return json({ error: "missing id" }, 400);
      res = json(await resolvePlay(env, itemId, handle, force));
    } else if (path === "/api/episodes") {
      const dramaId = url.searchParams.get("id") || "";
      if (!dramaId) return json({ error: "missing id" }, 400);
      res = json(await episodeList(env, dramaId));
    } else if (path === "/media") {
      res = await proxyMedia(request, env, url.searchParams.get("u") || "");
    } else if (path === "/api/cookies") {
      res = json({ error: "not found" }, 404);
    } else if (path === "/api/login") {
      res = json({ error: HOSTED_LOGIN_ERROR }, 409);
    } else {
      res = json({ error: "not found" }, 404);
    }
    return withSetCookie(res, setCookie);
  } catch (e) {
    if (e instanceof HttpError) return json({ error: e.message }, e.status);
    const name = (e && e.name) || "Error";
    const msg = (e && e.message) || String(e);
    return json({ error: `${name}: ${msg}` }, 500);
  }
}

export default {
  async fetch(request, env) {
    return route(request, env);
  },
};
