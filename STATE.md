# STATE — tiktok-series-player

## GOAL
Paste one TikTok episode link -> watch the whole short drama in one player (episode list,
autoplay next, resume), usable on a phone from an always-on hosted URL.

## NOW
Hosted on Freebuff Sites (worker + static player, cookies only, no Chromium/Playwright):
production https://tiktok-series-player-7hnfnd.freebuff.site (published),
preview https://tiktok-series-player-7hnfnd-preview.freebuff.site.

Done: worker routes resolve / play / media / status / healthz, ACCESS_TOKEN gate,
64 MB media cap, episode-list playAddr first + item detail fallback, 403 retry once 2 s,
sessionid/sid_tt status, local mocked worker tests (node test_worker.mjs) pass.
Runtime proof: outbound fetch carries the Cookie header (TikTok drama detail returned
statusCode 0 with cookie vs 100004 without; httpbin echoed the canary).

Waiting: TIKTOK_COOKIES secret in Sites (production). After that: run tests a-e with curl
and paste raw outputs; f (phone) is the user's.

## TOUCHED (branch hosting)
- `worker/index.js` — Sites worker
- `public/index.html` — copy of `player.html` served by the worker
- `freebuff-site.json` — Sites manifest (entrypoint + assets)
- `test_worker.mjs` — mocked worker checks
- `SITE.md` — site id, URLs, secret names (no values)
- `README.md` — worker routes, secrets, cookie source, test list a-g

## DECIDED
- Cookie-only TikTok access: raw Cookie header in TIKTOK_COOKIES; no signature, no browser.
- Episode list from /api/drama/episode/item_list/ with the Cookie header (returns
  video.playAddr, video.bitrateInfo, video.cover, duration).
- /api/play serves playAddr from the episode list first; /api/item/detail/ only as fallback.
- /media sends Cookie + Referer + Origin + Range; passes 206, Content-Range, Content-Type,
  Accept-Ranges back; caps one response at 64 MB. <video> always points at the worker /media.
- ACCESS_TOKEN gate on every route except /healthz; `?k=` sets HttpOnly `tsp_auth`.
- Hosted mode has no login window: /api/login answers 409; player hides the Log in button.

## ENV / SECRETS
- Sites secrets (production): ACCESS_TOKEN (set), TIKTOK_COOKIES (pending, user adds).
- Local copy of the token: `.secrets/access_token` (gitignored).
- Local PC cookie source: `curl -s http://127.0.0.1:8765/api/cookies` (python server.py).

## DEAD ENDS
- Playwright/Chromium in hosted containers: dropped for Sites (no containers).
- Freebuff Sites Workers cannot run Python/Chromium; worker is JS only.
- unsigned /api/item/detail/ and episode list without cookies -> statusCode 100004, no playAddr.
