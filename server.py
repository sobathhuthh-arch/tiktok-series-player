"""Local / hosted server for the TikTok series player.

Local run:  python server.py        (http://127.0.0.1:8765/)
A Chromium window with its own persistent profile (./browser_profile) opens with it: that
window is where you log in to TikTok once.

Hosted run (container): set HOST=0.0.0.0, PORT, HEADLESS=1, ACCESS_TOKEN and TIKTOK_COOKIES.
All routes except /healthz need the token (?k=<token> once, then an HttpOnly cookie, or
Authorization: Bearer <token>).
"""
from __future__ import annotations

import hmac
import json
import mimetypes
import os
import pathlib
import sys
import threading
import urllib.parse
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

import resolver
from resolver import HostedModeError, ResolveError, browser

ROOT = pathlib.Path(__file__).resolve().parent
LOOPBACK = ("127.0.0.1", "localhost", "::1")

# Hosted containers set PORT (and expect 0.0.0.0). Local runs keep 127.0.0.1:8765.
PORT = int(os.environ.get("PORT", "8765"))
HOST = os.environ.get("HOST") or ("0.0.0.0" if "PORT" in os.environ else "127.0.0.1")
ACCESS_TOKEN = os.environ.get("ACCESS_TOKEN", "").strip()
# Debug routes (screenshot / open / fetch / probe / cookies) only exist on 127.0.0.1.
DEBUG_ROUTES = HOST == "127.0.0.1"
AUTH_COOKIE = "tsp_auth"
MAX_MEDIA_BYTES = 64 * 1024 * 1024   # cap one /media response at 64 MB

MEDIA_HOST_SUFFIXES = (".tiktok.com", ".tiktokcdn.com", ".tiktokv.com")

_episode_cache: dict[str, dict] = {}
_cache_lock = threading.Lock()
_media_http = requests.Session()
_media_http.headers.update({"User-Agent": resolver.UA})


def _token_ok(value: str) -> bool:
    """Constant-time token compare."""
    if not ACCESS_TOKEN or not value:
        return False
    try:
        a = value.encode("utf-8")
        b = ACCESS_TOKEN.encode("utf-8")
    except Exception:  # noqa: BLE001
        return False
    return hmac.compare_digest(a, b)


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
    def _extra_headers(self) -> None:
        for name, value in getattr(self, "_extra", []):
            self.send_header(name, value)

    def _set_auth_cookie(self, token: str) -> None:
        parts = [f"{AUTH_COOKIE}={token}", "Path=/", "HttpOnly", "SameSite=Lax",
                 "Max-Age=31536000"]
        if (self.headers.get("X-Forwarded-Proto") or "").lower() == "https":
            parts.append("Secure")
        self._extra.append(("Set-Cookie", "; ".join(parts)))

    def _authorized(self, path: str, query: dict) -> bool:
        """Gate every route except /healthz. Sends 401 and returns False when refused."""
        if path == "/healthz":
            return True
        if not ACCESS_TOKEN:
            return True   # main() only lets this happen on loopback
        auth = self.headers.get("Authorization") or ""
        if len(auth) > 7 and auth[:7].lower() == "bearer " and _token_ok(auth[7:].strip()):
            return True
        k = (query.get("k") or [""])[0]
        if k and _token_ok(k):
            self._set_auth_cookie(k)   # ?k=<token> once -> HttpOnly cookie
            return True
        raw = self.headers.get("Cookie") or ""
        if raw:
            jar = SimpleCookie()
            try:
                jar.load(raw)
            except Exception:  # noqa: BLE001
                jar = None
            if jar is not None and AUTH_COOKIE in jar and _token_ok(jar[AUTH_COOKIE].value):
                return True
        self._json({"error": "unauthorized"}, 401)
        return False

    def _json(self, obj, code: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self._extra_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _text(self, text: str, code: int = 200) -> None:
        body = text.encode("utf-8")
        self.send_response(code)
        self._extra_headers()
        self.send_header("Content-Type", "text/plain; charset=utf-8")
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
        self._extra_headers()
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    # ---- media proxy (streamed) -------------------------------------------
    def _media(self, target: str) -> None:
        host = urllib.parse.urlparse(target).netloc.lower()
        if not any(host.endswith(s) for s in MEDIA_HOST_SUFFIXES):
            return self._json({"error": "only tiktok media hosts"}, 400)
        cookie = browser.call(browser.cookie_header_for, target)
        headers = {
            "Referer": "https://www.tiktok.com/",
            "Origin": "https://www.tiktok.com",
            "Accept": "*/*",
            "Accept-Encoding": "identity",
        }
        if cookie:
            headers["Cookie"] = cookie
        rng = self.headers.get("Range")
        if rng:
            headers["Range"] = rng
        try:
            r = _media_http.get(target, headers=headers, stream=True, timeout=(15, 60))
        except requests.RequestException as exc:
            return self._json({"error": f"media fetch failed: {exc}"}, 502)

        try:
            up = r.headers
            try:
                up_len = int(up.get("Content-Length")) if up.get("Content-Length") is not None else None
            except ValueError:
                up_len = None
            if r.status_code == 200 and up_len is not None and up_len > MAX_MEDIA_BYTES:
                return self._json({"error": "media response is larger than 64 MB"}, 413)
            send_len = min(up_len, MAX_MEDIA_BYTES) if up_len is not None else None
            truncated = send_len is not None and up_len is not None and send_len < up_len

            self.send_response(r.status_code)
            for name in ("Content-Type", "Content-Range", "Accept-Ranges", "ETag", "Last-Modified"):
                val = up.get(name)
                if val:
                    self.send_header(name, val)
            if send_len is not None:
                self.send_header("Content-Length", str(send_len))
            if truncated:
                self.send_header("Connection", "close")
                self.close_connection = True
            self.send_header("Cache-Control", "no-store")
            self._extra_headers()
            self.end_headers()

            sent = 0
            try:
                for chunk in r.iter_content(64 * 1024):
                    if not chunk:
                        continue
                    room = MAX_MEDIA_BYTES - sent
                    if room <= 0:
                        break
                    if len(chunk) > room:
                        chunk = chunk[:room]
                    self.wfile.write(chunk)
                    sent += len(chunk)
                    if (send_len is not None and sent >= send_len) or sent >= MAX_MEDIA_BYTES:
                        break
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True
            except requests.RequestException:
                self.close_connection = True
        finally:
            try:
                r.close()
            except Exception:  # noqa: BLE001
                pass
        return None

    # ---- routes -----------------------------------------------------------
    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        self._extra = []
        if not self._authorized(u.path, q):
            return
        try:
            if u.path in ("/", "/index.html"):
                return self._file(ROOT / "player.html")
            if u.path == "/healthz":
                return self._json({"ok": True})
            if u.path == "/api/status":
                return self._json(browser.call(browser.status))
            if u.path in ("/api/shot", "/api/open", "/api/fetch", "/api/probe", "/api/cookies") \
                    and not DEBUG_ROUTES:
                return self._json({"error": "not found"}, 404)
            if u.path == "/api/cookies":
                return self._text(browser.call(browser.all_cookie_header))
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
                return self._media(target)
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
        except HostedModeError as exc:
            return self._json({"error": str(exc)}, 409)
        except ResolveError as exc:
            return self._json({"error": str(exc)}, 422)
        except Exception as exc:  # noqa: BLE001
            return self._json({"error": f"{exc.__class__.__name__}: {exc}"}, 500)

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        self._extra = []
        if not self._authorized(u.path, q):
            return
        try:
            if u.path == "/api/login":
                if resolver.HEADLESS:
                    return self._json({"error": resolver.HOSTED_LOGIN_ERROR}, 409)
                return self._json(browser.call(browser.open_login))
            return self._json({"error": "not found"}, 404)
        except HostedModeError as exc:
            return self._json({"error": str(exc)}, 409)
        except ResolveError as exc:
            return self._json({"error": str(exc)}, 422)
        except Exception as exc:  # noqa: BLE001
            return self._json({"error": f"{exc.__class__.__name__}: {exc}"}, 500)


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if not ACCESS_TOKEN and HOST not in LOOPBACK:
        print(f"[!] ACCESS_TOKEN is not set: refusing to bind {HOST}. "
              f"Set ACCESS_TOKEN, or bind 127.0.0.1.", flush=True)
        sys.exit(1)
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    srv.daemon_threads = True
    print(f"[+] TikTok series player -> http://{HOST}:{PORT}/ "
          f"(auth: {'on' if ACCESS_TOKEN else 'off, loopback only'}; "
          f"debug routes: {'on' if DEBUG_ROUTES else 'off'})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n[+] bye", flush=True)


if __name__ == "__main__":
    main()
