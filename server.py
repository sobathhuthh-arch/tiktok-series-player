"""Local server for the TikTok series player.

Run:  python server.py        (opens the player at http://127.0.0.1:8765/)
A Chromium window with its own persistent profile (./browser_profile) opens with it: that
window is where you log in to TikTok once.
"""
from __future__ import annotations

import json
import mimetypes
import pathlib
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import resolver
from resolver import ResolveError, browser

ROOT = pathlib.Path(__file__).resolve().parent
PORT = 8765

_episode_cache: dict[str, dict] = {}
_cache_lock = threading.Lock()


def episodes_for(drama_id: str) -> dict:
    """Signed episode list when the browser is usable, unsigned API as fallback."""
    with _cache_lock:
        hit = _episode_cache.get(drama_id)
    if hit:
        return hit
    try:
        res = browser.call(browser.episodes_signed, drama_id)
        if res.get("episodes"):
            with _cache_lock:
                _episode_cache[drama_id] = res
            return res
    except Exception as exc:  # noqa: BLE001
        print(f"[episodes] signed fetch failed ({exc}); falling back to unsigned", flush=True)
    res = resolver.episode_list_unsigned(drama_id)
    with _cache_lock:
        _episode_cache[drama_id] = res
    return res


def full_resolve(text: str) -> dict:
    url = resolver.expand_short_link(resolver.extract_url(text))
    handle, item_id = resolver.parse_video_url(url)
    canonical = f"https://www.tiktok.com/@{handle}/video/{item_id}"

    cur = browser.call(browser.resolve, canonical)

    detail = {}
    try:
        detail = resolver.drama_detail(cur["dramaId"])
    except Exception as exc:  # noqa: BLE001
        print(f"[resolve] drama detail failed: {exc}", flush=True)

    author = ((detail.get("author") or {}).get("user") or {})
    drama = {
        "dramaId": cur["dramaId"],
        "name": cur.get("dramaName") or detail.get("dramaName") or "",
        "description": detail.get("description") or cur.get("description") or "",
        "numVideos": detail.get("numVideos") or cur.get("numVideos") or 0,
        "themes": cur.get("themes") or [],
        "isLimitedFree": bool(detail.get("isLimitedFree") or cur.get("isLimitedFree")),
        "cover": resolver.first_url(detail.get("cover")) or cur.get("cover") or "",
        "handle": author.get("uniqueId") or cur.get("author") or handle,
        "authorUid": cur.get("authorUid") or author.get("id") or "",
    }

    eps = episodes_for(cur["dramaId"])
    episodes = sorted(eps.get("episodes") or [], key=lambda e: e.get("number") or 0)

    return {
        "drama": drama,
        "episodes": episodes,
        "current": {
            "itemId": cur["itemId"],
            "number": cur.get("episodeNumber"),
            "desc": cur.get("episodeDesc") or "",
            "playUrl": cur.get("playUrl") or "",
        },
        "total": eps.get("total") or len(episodes),
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "TikTokSeries/1.0"

    # ---- helpers ----------------------------------------------------------
    def _json(self, obj, code: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _file(self, path: pathlib.Path) -> None:
        if not path.exists():
            self._json({"error": "not found"}, 404)
            return
        data = path.read_bytes()
        ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    # ---- routes -----------------------------------------------------------
    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        try:
            if u.path in ("/", "/index.html"):
                return self._file(ROOT / "player.html")
            if u.path == "/api/status":
                return self._json(browser.call(browser.status))
            if u.path == "/api/shot":
                (ROOT / "shots").mkdir(exist_ok=True)
                out = ROOT / "shots" / "shot.png"
                return self._json(browser.call(browser.shot, str(out)))
            if u.path == "/api/open":
                target = (q.get("url") or [""])[0]
                if not target.startswith("https://www.tiktok.com/"):
                    return self._json({"error": "only tiktok urls"}, 400)
                (ROOT / "shots").mkdir(exist_ok=True)
                shot = ROOT / "shots" / "open.png" if (q.get("shot") or ["0"])[0] == "1" else ""
                return self._json(browser.call(browser.open, target, str(shot) if shot else ""))
            if u.path == "/api/probe":
                target = (q.get("url") or [""])[0]
                host = urllib.parse.urlparse(target).netloc.lower()
                if not host.endswith(".tiktok.com") and not host.endswith(".tiktokcdn.com"):
                    return self._json({"error": "only tiktok hosts"}, 400)
                return self._json(browser.call(browser.probe_url, target))
            if u.path == "/api/fetch":
                path = (q.get("path") or [""])[0]
                if not path.startswith("/api/"):
                    return self._json({"error": "only /api/ paths"}, 400)
                raw = browser.call(browser.page_fetch, path)
                try:
                    return self._json(json.loads(raw))
                except Exception:
                    return self._json({"raw": raw[:2000]})
            if u.path == "/media":
                target = (q.get("u") or [""])[0]
                host = urllib.parse.urlparse(target).netloc.lower()
                if not host.endswith(".tiktok.com") and not host.endswith(".tiktokcdn.com") \
                        and not host.endswith(".tiktokv.com"):
                    return self._json({"error": "only tiktok media hosts"}, 400)
                res = browser.call(browser.proxy, target, self.headers.get("Range") or "")
                body = res["body"]
                hdrs = res["headers"]
                self.send_response(res["status"])
                for k in ("content-type", "content-range", "accept-ranges", "etag", "last-modified"):
                    if k in hdrs:
                        self.send_header(k.title(), hdrs[k])
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                try:
                    self.wfile.write(body)
                except Exception:
                    pass
                return
            if u.path == "/api/resolve":
                text = (q.get("url") or [""])[0]
                if not text.strip():
                    return self._json({"error": "missing url"}, 400)
                return self._json(full_resolve(text))
            if u.path == "/api/play":
                item_id = (q.get("id") or [""])[0]
                handle = (q.get("handle") or [""])[0]
                force = (q.get("force") or ["0"])[0] in ("1", "true")
                if not item_id or not handle:
                    return self._json({"error": "missing id/handle"}, 400)
                return self._json(browser.call(browser.play, handle, item_id, force))
            if u.path == "/api/episodes":
                drama_id = (q.get("id") or [""])[0]
                if not drama_id:
                    return self._json({"error": "missing id"}, 400)
                return self._json(episodes_for(drama_id))
            return self._json({"error": "not found"}, 404)
        except ResolveError as exc:
            return self._json({"error": str(exc)}, 422)
        except Exception as exc:  # noqa: BLE001
            return self._json({"error": f"{exc.__class__.__name__}: {exc}"}, 500)

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        try:
            if u.path == "/api/login":
                return self._json(browser.call(browser.open_login))
            return self._json({"error": "not found"}, 404)
        except Exception as exc:  # noqa: BLE001
            return self._json({"error": f"{exc.__class__.__name__}: {exc}"}, 500)


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    srv.daemon_threads = True
    print(f"[+] TikTok series player -> http://127.0.0.1:{PORT}/", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n[+] bye", flush=True)


if __name__ == "__main__":
    main()

