# tiktok-series-player

Paste one TikTok short-drama episode link, get the whole drama in one player: episode list with
covers, next / prev, autoplay next, resume where you stopped, fullscreen, skip 10 s.

Hosted on **Freebuff Sites**: a Worker (`worker/index.js`) plus the static player
(`public/index.html`). The worker uses **cookies only** — no Chromium, no Playwright, no request
signature.

- live URL: https://tiktok-series-player-7hnfnd.freebuff.site
- preview URL: https://tiktok-series-player-7hnfnd-preview.freebuff.site
- open `https://tiktok-series-player-7hnfnd.freebuff.site/?k=<ACCESS_TOKEN>` once on the phone
  or PC. The worker sets an HttpOnly cookie `tsp_auth` and the page keeps working.

## worker routes

Every route except `/healthz` needs `ACCESS_TOKEN`: `?k=<token>` once (sets `tsp_auth`),
the `tsp_auth` cookie, or `Authorization: Bearer <token>`. No token or a wrong token gives
`401 {"error":"unauthorized"}`.

| route | what it does |
|---|---|
| `GET /` | player page (static asset, gated) |
| `GET /healthz` | `{"ok":true}`, no auth |
| `GET /api/status` | `{loggedIn, cookies, interactive:false}`; `loggedIn` needs `sessionid` or `sid_tt` in `TIKTOK_COOKIES` |
| `POST /api/login` | `409 {"error":"hosted mode: no window to log into; set TIKTOK_COOKIES"}` |
| `GET /api/resolve?url=` | short link -> `/api/item/detail/` (playAddr + dramaID) -> `/api/drama/detail/` + `/api/drama/episode/item_list/` -> drama, episodes (with covers + playAddr), current episode |
| `GET /api/play?id=&handle=` | playAddr for one episode. Uses the playAddr already in the episode list first; `/api/item/detail/` only as fallback. 25 min TTL, per item, `?force=1` bypasses the cache |
| `GET /api/episodes?id=` | cached episode list for a dramaID |
| `GET /media?u=` | media proxy: `fetch(playAddr)` with `Cookie`, `Referer: https://www.tiktok.com/`, `Origin: https://www.tiktok.com` and the client's `Range`; streams the body back with status, `Content-Range`, `Content-Type`, `Accept-Ranges`; one response capped at 64 MB. The `<video>` element always points at `/media`, never at TikTok |

TikTok calls made by `/api/resolve` and `/api/play?id=`:

- `/api/item/detail/?aid=1988&itemId=<id>&language=en&region=US&storeRegion=US`
- `/api/drama/detail/?aid=1988&dramaID=<dramaID>&language=en&region=US&storeRegion=US`
- `/api/drama/episode/item_list/?aid=1988&dramaID=<dramaID>&cursor=<c>&count=42&language=en&coverFormat=2`

All three carry `Cookie: <TIKTOK_COOKIES>`. The episode list items already contain
`video.playAddr`, `video.cover` and `video.duration`, so `/api/play` for an episode in the list
makes no extra `/api/item/detail/` call. If `/api/play` must fall back to `/api/item/detail/` and
it fails (for example http 403), it retries once 2 s later, then answers `422` with
`... http 403 ... wait a minute and retry`.

## secrets (production environment)

Set in the Freebuff Sites panel → project → Settings → Secrets (environment `production`):

| secret | value |
|---|---|
| `ACCESS_TOKEN` | long random token. One is already set; its value is also saved locally in `.secrets/access_token` (gitignored). Change it in the panel at any time. |
| `TIKTOK_COOKIES` | one line: the tiktok.com cookies as a raw `Cookie` header string, e.g. `sessionid=...; sid_tt=...; tt_csrf_token=...` |

### where TIKTOK_COOKIES comes from

On the PC, with the local server running and logged in:

```
curl -s http://127.0.0.1:8765/api/cookies
```

Paste that one line as the `TIKTOK_COOKIES` secret. Cookies expire: if `/api/status` answers
`loggedIn:false` (or `/api/resolve` says `TIKTOK_COOKIES is empty`), log in again on the PC,
refresh the secret and save.

## deploy (Freebuff Sites)

`freebuff-site.json` is the manifest: entrypoint `worker/index.js`, compatibility date
`2026-12-01`, module `worker/index.js` (ESM), static assets in `public/`.

`public/index.html` is a copy of `player.html` (the UI source). After you edit `player.html`:

```
cp player.html public/index.html
node test_worker.mjs
```

`test_worker.mjs` runs the worker with a mocked `fetch`: healthz, token gate, `?k=` cookie,
status, resolve, episode-list playAddr without item/detail, fallback, 403 retry (2 s), media
headers + Range + 206 + 64 MB cap, and checks that `public/index.html` is in sync.

Site id, URLs and secret names are in `SITE.md`. `SITE.md` holds no secret values.
Secrets live only in the Sites panel and in gitignored local files.

## local PC tools (not used by the hosted worker)

The Python server (`server.py`, `resolver.py`, `requirements.txt`) and `test_ui.py` stay for
local use on the PC (headed browser, `browser_profile/`, and the `/api/cookies` source). The
hosted Worker does not import or need them.

Local run:

```
python server.py
```

Then open http://127.0.0.1:8765/ and log in to TikTok in the opened Chromium window once.

## files

- `worker/index.js` — Freebuff Sites worker (resolve, play, media, status, auth gate)
- `public/index.html` — static player page served by the worker (copy of `player.html`)
- `player.html` — player UI source (single file, no dependencies)
- `freebuff-site.json` — Sites manifest
- `test_worker.mjs` — local worker checks with mocked fetch
- `SITE.md` — site id, URLs, secret names
- `server.py`, `resolver.py`, `test_ui.py` — local PC server (cookie source, local playback)
- `probe/` — dev scratch from the local browser investigation (not used by the worker)

## test list (run on the deployed host)

```
H=https://tiktok-series-player-7hnfnd.freebuff.site
T=$(cat .secrets/access_token)          # same value as the ACCESS_TOKEN secret

# a
curl -s $H/healthz
# b
curl -s -H "Authorization: Bearer $T" $H/api/status
# c
curl -s -H "Authorization: Bearer $T" "$H/api/resolve?url=https%3A%2F%2Fvt.tiktok.com%2FZStNyHvkD%2F"
# d
curl -s -H "Authorization: Bearer $T" "$H/api/play?id=7720992272694775041&handle=bluehourtales_id"
# e  (use the url from d, url-encoded)
curl -s -D- -o /dev/null -r 0-2000 -H "Authorization: Bearer $T" \
  "$H/media?u=<urlencoded url from d>"
# f  open $H/?k=$T on the phone: episode grid with covers, ep 4 plays, next goes to ep 5
# g
curl -s -o /dev/null -w '%{http_code}\n' $H/api/status   # expect 401
```
