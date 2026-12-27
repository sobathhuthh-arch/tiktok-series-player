"""TikTok Series resolver.

Two data sources, on purpose:

  1. plain HTTP (unsigned)  -> /api/drama/detail/ and /api/drama/episode/item_list/
                               metadata + episode order. Works logged out.

  2. a logged-in browser (Playwright, persistent profile in ./browser_profile)
                             -> episode play URLs. TikTok only hands the media URL to a
                                signed session, so the browser does the signing and we read
                                the result back out.

Every browser call runs on one worker thread: Playwright's sync API belongs to the thread that
created it.
"""
from __future__ import annotations

import json
import os
import pathlib
import queue
import re
import threading
import time
import urllib.parse
from concurrent.futures import Future

import requests

ROOT = pathlib.Path(__file__).resolve().parent
# Local: ./browser_profile. Hosted: point this at the volume, e.g. /data/browser_profile.
PROFILE_DIR = pathlib.Path(os.environ.get("BROWSER_PROFILE_DIR") or (ROOT / "browser_profile"))

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36")

API = "https://www.tiktok.com"
BASE_PARAMS = {"aid": "1988", "language": "en", "region": "US", "storeRegion": "US",
               "clientABVersions": ""}

PLAY_TTL = 25 * 60          # seconds a resolved media URL stays fresh
EPISODE_PAGE_SIZE = 42


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


# No screen (container / hosted Linux without X): run Chromium headless.
# On Windows and desktop Linux the headed window stays, so the user can log in.
HEADLESS = _env_flag("HEADLESS") or (os.name == "posix" and not os.environ.get("DISPLAY"))


def parse_cookie_env(raw: str) -> list[dict]:
    """Read TIKTOK_COOKIES for hosted login.

    Accepts a Cookie header string ('a=b; c=d') or a JSON list of Playwright cookies.
    """
    raw = (raw or "").strip()
    if raw.lower().startswith("cookie:"):
        raw = raw.split(":", 1)[1].strip()
    if not raw:
        return []
    if raw.startswith("["):
        try:
            items = json.loads(raw)
        except Exception:
            return []
        out = []
        for it in items:
            if isinstance(it, dict) and it.get("name"):
                out.append({
                    "name": str(it["name"]), "value": str(it.get("value", "")),
                    "domain": it.get("domain") or ".tiktok.com",
                    "path": it.get("path") or "/",
                })
        return out
    out = []
    for part in raw.split(";"):
        if "=" not in part:
            continue
        name, value = part.split("=", 1)
        name, value = name.strip(), value.strip()
        if name:
            out.append({"name": name, "value": value, "domain": ".tiktok.com", "path": "/"})
    return out

REHYDRATION_RE = re.compile(
    r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">(.*?)</script>',
    re.S)
URL_RE = re.compile(r"https?://[^\s\"'<>]+")


class ResolveError(RuntimeError):
    pass


class HostedModeError(ResolveError):
    """Raised when a browser-window login is asked for on a headless (hosted) server."""


HOSTED_LOGIN_ERROR = "hosted mode: no window to log into; set TIKTOK_COOKIES"


def _is_closed_error(exc: BaseException) -> bool:
    """True when the browser window was closed underneath us (or the page went away)."""
    s = str(exc).lower()
    return ("has been closed" in s or "target closed" in s or "targetclosed" in s
            or "browser has been closed" in s)


# --------------------------------------------------------------------------- plain HTTP

def _session() -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "User-Agent": UA,
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.tiktok.com/",
    })
    return s


_http = _session()


def extract_url(text: str) -> str:
    m = URL_RE.search(text or "")
    if not m:
        raise ResolveError("no url found in the pasted text")
    return m.group(0).rstrip("),.")


def expand_short_link(url: str) -> str:
    """vt.tiktok.com / vm.tiktok.com / tiktok.com/t/ -> canonical video url."""
    host = urllib.parse.urlparse(url).netloc.lower()
    if not any(h in host for h in ("vt.tiktok.com", "vm.tiktok.com", "vt.tiktokv.com")):
        if "/t/" not in url:
            return url
    r = _http.get(url, allow_redirects=False, timeout=20)
    loc = r.headers.get("Location")
    if loc:
        return loc
    r = _http.get(url, allow_redirects=True, timeout=20)
    return r.url


def parse_video_url(url: str) -> tuple[str, str]:
    """canonical url -> (handle, item_id)"""
    m = re.search(r"/@([A-Za-z0-9._]+)/(?:video|photo)/(\d+)", url)
    if not m:
        raise ResolveError(f"not a TikTok video url: {url}")
    return m.group(1), m.group(2)


def drama_detail(drama_id: str) -> dict:
    r = _http.get(f"{API}/api/drama/detail/", params={**BASE_PARAMS, "dramaID": drama_id},
                  timeout=25)
    j = r.json()
    if j.get("statusCode") != 0:
        raise ResolveError(f"drama detail failed: {j.get('statusMsg') or j.get('statusCode')}")
    return j.get("dramaInfo") or {}


def episode_list_unsigned(drama_id: str) -> dict:
    """Episode list without a browser. Covers come back empty, everything else is fine."""
    episodes: list[dict] = []
    cursor = "0"
    total = None
    for _ in range(30):
        r = _http.get(f"{API}/api/drama/episode/item_list/",
                      params={**BASE_PARAMS, "dramaID": drama_id, "cursor": cursor,
                              "count": EPISODE_PAGE_SIZE, "coverFormat": "2"}, timeout=25)
        j = r.json()
        if j.get("statusCode") != 0:
            raise ResolveError(f"episode list failed: {j.get('statusMsg') or j.get('statusCode')}")
        total = j.get("totalEpisodeCount") or total
        for it in j.get("itemList") or []:
            episodes.append(slim_episode(it))
        if not j.get("hasMore"):
            break
        cursor = str(j.get("cursor") or cursor)
    return {"episodes": episodes, "total": total}


def slim_episode(it: dict) -> dict:
    di = it.get("dramaInfo") or {}
    dvd = di.get("DramaVideoData") or {}
    v = it.get("video") or {}
    return {
        "id": it.get("id"),
        "number": dvd.get("EpisodeNumber"),
        "desc": dvd.get("TranslatedDescription") or it.get("desc") or "",
        "duration": v.get("duration") or 0,
        "cover": v.get("cover") or "",
        "stats": it.get("stats") or {},
    }


def first_url(obj) -> str:
    if isinstance(obj, dict):
        urls = obj.get("UrlList") or obj.get("url_list") or []
        if urls:
            return urls[0]
    if isinstance(obj, str):
        return obj
    return ""


def zoom_cover(z) -> str:
    if isinstance(z, dict):
        for k in ("720", "960", "480", "240"):
            if z.get(k):
                return z[k]
    return ""


# --------------------------------------------------------------------------- browser

class BrowserService:
    """One persistent Chromium profile; every browser call runs on its own thread."""

    def __init__(self) -> None:
        self._q: "queue.Queue" = queue.Queue()
        self._play_cache: dict[str, dict] = {}
        self._thread = threading.Thread(target=self._run, name="tiktok-browser", daemon=True)
        self._thread.start()

    # ---- plumbing ---------------------------------------------------------
    def _launch(self) -> None:
        PROFILE_DIR.mkdir(parents=True, exist_ok=True)
        args = [
            "--autoplay-policy=no-user-gesture-required",
            "--mute-audio",
            "--disable-blink-features=AutomationControlled",
            "--disable-dev-shm-usage",
        ]
        if HEADLESS or (hasattr(os, "geteuid") and os.geteuid() == 0):
            args.append("--no-sandbox")
        self._ctx = self._pw.chromium.launch_persistent_context(
            str(PROFILE_DIR),
            headless=HEADLESS,
            locale="en-US",
            viewport={"width": 1280, "height": 900},
            user_agent=UA,
            args=args,
        )
        injected = parse_cookie_env(os.environ.get("TIKTOK_COOKIES", ""))
        if injected:
            try:
                self._ctx.add_cookies(injected)
            except Exception as exc:  # noqa: BLE001
                print(f"[resolver] could not set TIKTOK_COOKIES: {exc}", flush=True)
        self._page = self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()
        self._page.set_default_timeout(45000)

    def _run(self) -> None:
        from playwright.sync_api import sync_playwright

        self._pw = sync_playwright().start()
        self._launch()
        while True:
            fn, args, fut = self._q.get()
            if fut.set_running_or_notify_cancel() is False:
                continue
            try:
                fut.set_result(fn(*args))
            except Exception as exc:  # noqa: BLE001 - surfaced to caller
                fut.set_exception(exc)
                if _is_closed_error(exc):
                    # the user closed the window: bring it back so the next call works
                    try:
                        self._launch()
                    except Exception:  # noqa: BLE001
                        pass

    def call(self, fn, *args):
        for attempt in (0, 1):
            fut: Future = Future()
            self._q.put((fn, args, fut))
            try:
                return fut.result(timeout=240)
            except Exception as exc:
                if attempt == 0 and _is_closed_error(exc):
                    continue
                raise

    # ---- page helpers -----------------------------------------------------
    def _goto(self, url: str, wait_s: float = 3.5, tolerate: bool = False) -> int:
        """Navigate and return the document response status (0 when unknown)."""
        status = {"code": 0}

        def on_resp(resp):
            try:
                if resp.request.resource_type == "document" and resp.frame == self._page.main_frame:
                    status["code"] = resp.status
            except Exception:
                pass

        self._page.on("response", on_resp)
        try:
            self._page.goto(url, wait_until="domcontentloaded", timeout=60000)
        except Exception:
            if not tolerate:
                raise
        finally:
            try:
                self._page.remove_listener("response", on_resp)
            except Exception:
                pass
        self._page.wait_for_timeout(int(wait_s * 1000))
        return status["code"]

    def _ssr(self) -> dict:
        html = self._page.content()
        m = REHYDRATION_RE.search(html)
        if not m:
            return {}
        try:
            data = json.loads(m.group(1))
        except Exception:
            return {}
        return ((data.get("__DEFAULT_SCOPE__") or {}).get("webapp.video-detail") or {})

    def _perf_media_urls(self) -> list[str]:
        try:
            urls = self._page.evaluate(
                """() => performance.getEntriesByType('resource').map(e => e.name)
                         .filter(n => n.includes('webapp') && n.includes('/video/tos/'))""")
        except Exception:
            return []
        out, seen = [], set()
        for u in urls:
            base = u.split("?")[0]
            if base in seen:
                continue
            seen.add(base)
            out.append(u)
        return out


    # ---- public API (runs on the browser thread) --------------------------
    def status(self) -> dict:
        now = time.time()
        cookies = {}
        for c in self._ctx.cookies():
            exp = c.get("expires", -1)
            if exp and exp > 0 and exp < now:
                continue  # expired cookie does not count as logged in
            if not (c.get("value") or ""):
                continue
            cookies[c["name"]] = c
        logged = "sessionid" in cookies or "sid_tt" in cookies
        return {"loggedIn": bool(logged), "url": self._page.url, "cookies": len(cookies),
                "interactive": not HEADLESS}

    def open_login(self) -> dict:
        if HEADLESS:
            raise HostedModeError(HOSTED_LOGIN_ERROR)
        self._goto("https://www.tiktok.com/login", wait_s=2.0, tolerate=True)
        try:
            self._page.bring_to_front()
        except Exception:
            pass
        return {"url": self._page.url}

    def shot(self, path: str) -> dict:
        """Screenshot the browser page - used to debug what the login window is showing."""
        self._page.screenshot(path=path)
        return {"path": path, "url": self._page.url, "title": self._page.title()}

    def open(self, url: str, shot_path: str = "") -> dict:
        """Debug helper: navigate, wait, report what the page offers."""
        status = self._goto(url, wait_s=8.0, tolerate=True)
        if shot_path:
            try:
                self._page.screenshot(path=shot_path)
            except Exception:
                pass
        try:
            perf = self._page.evaluate(
                """() => performance.getEntriesByType('resource').map(e => e.name)
                         .filter(n => !n.includes('ttwstatic') && !n.includes('tiktokcdn.com/tos-alisg-avt'))""")
        except Exception:
            perf = []
        seen, sample = set(), []
        for u in perf:
            key = u.split("?")[0]
            if key in seen:
                continue
            seen.add(key)
            sample.append(u[:300])
        return {
            "status": status,
            "url": self._page.url,
            "title": self._page.title(),
            "media": self._perf_media_urls(),
            "perf": sample[:60],
            "html_len": len(self._page.content()),
        }

    def page_fetch(self, path: str) -> str:
        """Debug helper: fetch a tiktok api path from inside the page (signed by the SDK)."""
        return self._page.evaluate(
            """async (u) => {
                const r = await fetch(u, {credentials: 'include'});
                return await r.text();
            }""", path)

    def probe_url(self, url: str) -> dict:
        """Debug: range-fetch a url from inside the page and report what came back."""
        raw = self._page.evaluate(
            """async (u) => {
                try {
                    const r = await fetch(u, {credentials: 'include', headers: {Range: 'bytes=0-1023'}});
                    const b = await r.arrayBuffer();
                    return JSON.stringify({status: r.status, len: b.byteLength,
                        ct: r.headers.get('content-type'), cr: r.headers.get('content-range')});
                } catch (e) { return JSON.stringify({error: String(e)}); }
            }""", url)
        try:
            return json.loads(raw)
        except Exception:
            return {"raw": raw[:500]}

    def cookie_header_for(self, url: str) -> str:
        """Cookie header string with the context cookies that apply to this url's host.

        The media CDN 403s anonymous requests, so /media sends these cookies with the
        request. The server then streams the body with `requests`, not through Playwright."""
        host = (urllib.parse.urlparse(url).hostname or "").lower()
        now = time.time()
        parts: list[str] = []
        for c in self._ctx.cookies():
            exp = c.get("expires", -1)
            if exp and exp > 0 and exp < now:
                continue
            value = c.get("value") or ""
            if not value:
                continue
            dom = (c.get("domain") or "").lstrip(".").lower()
            if dom and not (host == dom or host.endswith("." + dom)):
                continue
            parts.append(f"{c['name']}={value}")
        return "; ".join(parts)

    def all_cookie_header(self) -> str:
        """All live tiktok.com cookies as one Cookie header string (for TIKTOK_COOKIES)."""
        now = time.time()
        parts: list[str] = []
        seen: set[str] = set()
        for c in self._ctx.cookies():
            dom = (c.get("domain") or "").lstrip(".").lower()
            if not (dom == "tiktok.com" or dom.endswith(".tiktok.com")):
                continue
            exp = c.get("expires", -1)
            if exp and exp > 0 and exp < now:
                continue
            value = c.get("value") or ""
            name = c.get("name") or ""
            if not name or not value or name in seen:
                continue
            seen.add(name)
            parts.append(f"{name}={value}")
        return "; ".join(parts)

    def resolve(self, url: str) -> dict:
        """Load the episode page and read the drama block out of the SSR payload."""
        status = self._goto(url, wait_s=4.0, tolerate=True)
        vd = self._ssr()
        item = (((vd.get("itemInfo") or {}).get("itemStruct")) or {})
        if not item:
            raise ResolveError(
                f"page did not expose item data (http {status}: login wall, WAF or layout change)")
        drama = item.get("dramaInfo") or {}
        if not drama:
            raise ResolveError("this video is not part of a TikTok short drama / series")
        dvd = drama.get("DramaVideoData") or {}
        video = item.get("video") or {}
        return {
            "dramaId": drama.get("dramaID"),
            "dramaName": drama.get("dramaName"),
            "description": drama.get("description") or "",
            "numVideos": drama.get("numVideos"),
            "themes": [t.get("tagVal") for t in (drama.get("themes") or []) if t.get("tagVal")],
            "isLimitedFree": drama.get("isLimitedFree"),
            "cover": first_url(drama.get("cover")) or zoom_cover(drama.get("zoomCover")),
            "itemId": item.get("id"),
            "episodeNumber": dvd.get("EpisodeNumber"),
            "episodeDesc": dvd.get("TranslatedDescription") or item.get("desc") or "",
            "author": (item.get("author") or {}).get("uniqueId"),
            "authorUid": drama.get("authorUID"),
            "playUrl": video.get("playAddr") or "",
            "downloadUrl": video.get("downloadAddr") or "",
        }


    def episodes_signed(self, drama_id: str) -> dict:
        """Episode list fetched from inside the page: the page's own SDK signs the call, and
        this variant comes back with covers."""
        episodes: list[dict] = []
        cursor = "0"
        total = None
        for _ in range(30):
            raw = self._page.evaluate(
                """async ({dramaID, cursor, count}) => {
                    const u = `/api/drama/episode/item_list/?aid=1988&dramaID=${dramaID}`
                        + `&cursor=${cursor}&count=${count}&language=en&coverFormat=2`;
                    const r = await fetch(u, {credentials: 'include'});
                    return await r.text();
                }""",
                {"dramaID": drama_id, "cursor": cursor, "count": EPISODE_PAGE_SIZE})
            try:
                j = json.loads(raw)
            except Exception:
                raise ResolveError("signed episode list returned non-json")
            if j.get("statusCode") != 0:
                raise ResolveError(f"signed episode list failed: {j.get('statusMsg')}")
            total = j.get("totalEpisodeCount") or total
            for it in j.get("itemList") or []:
                episodes.append(slim_episode(it))
            if not j.get("hasMore"):
                break
            cursor = str(j.get("cursor") or cursor)
        return {"episodes": episodes, "total": total}

    def play(self, handle: str, item_id: str, force: bool = False) -> dict:
        cached = self._play_cache.get(item_id)
        if cached and not force and time.time() - cached["ts"] < PLAY_TTL:
            cached["cached"] = True
            return cached

        page_url = f"https://www.tiktok.com/@{handle}/video/{item_id}"
        status = 0
        item: dict = {}
        # TikTok WAF can answer 403 on the video page for a few minutes. Try once more
        # after 2 seconds inside the server before giving up with the message.
        for attempt in (1, 2):
            status = self._goto(page_url, wait_s=7.0 if attempt == 1 else 4.0, tolerate=True)
            vd = self._ssr()
            item = (((vd.get("itemInfo") or {}).get("itemStruct")) or {})
            if item:
                break
            if attempt == 1:
                time.sleep(2.0)
        if not item:
            raise ResolveError(
                f"video page answered http {status} with no item data "
                f"(TikTok WAF / rate limit - wait a minute and retry)")
        video = item.get("video") or {}

        candidates: list[str] = []
        for key in ("playAddr", "downloadAddr"):
            if video.get(key):
                candidates.append(video[key])

        perf = self._perf_media_urls()
        perf.sort(key=lambda u: 0 if "webapp-prime" in u else 1)
        candidates.extend(perf)

        if not candidates:
            raise ResolveError(
                "no media url - TikTok withheld it. Log in (login button on a local server, "
                "or TIKTOK_COOKIES on a hosted server) and retry.")

        rec = {
            "itemId": item_id,
            "url": candidates[0],
            "candidates": candidates,
            "desc": item.get("desc") or "",
            "duration": video.get("duration") or 0,
            "ts": time.time(),
            "cached": False,
        }
        self._play_cache[item_id] = rec
        return rec


# --------------------------------------------------------------------------- shared instance

browser = BrowserService()

