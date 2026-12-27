# STATE — tiktok-series-player

## GOAL
Paste one TikTok episode link -> watch the whole short drama in one local player (episode list,
autoplay next, resume).

## NOW
Working end to end. `test_ui.py` green: link resolves, ep 4 plays (87.5s), jumping to the end
rolls into ep 5 (76.8s) on its own.

## NEXT
Nothing required. Optional: last-watched progress per drama is localStorage only; could be
moved server-side. Could also add a "download episode" button (same /media stream -> file).

## TOUCHED
- `server.py` — routes: `/`, `/api/status|login|resolve|play|episodes|shot|open|fetch|probe`, `/media`
- `resolver.py` — unsigned drama endpoints + Playwright persistent-profile service
- `player.html` — UI: episode grid (covers), video, prev/next, autoplay next, resume, prefetch
- `test_ui.py` — end-to-end check
- `probe/` — dev scratch (the requests that mapped the drama API + WAF findings)

## DECIDED
- Episode list via in-page signed fetch of `/api/drama/episode/item_list/` — the only variant
  that returns covers; unsigned fallback exists (`episode_list_unsigned`).
- Media url from SSR `video.playAddr` (populated only when logged in); perf entries
  (`v16-webapp...`) are kept as a fallback candidate list.
- Media bytes go through `/media?u=` because the CDN 403s anything without the session
  cookies; the proxy adds Referer/Origin and forwards Range.
- Resolver browser is headed (login needs a visible window) and persistent in
  `browser_profile/`; server relaunches it automatically if the window is closed.

## DEAD ENDS
- unsigned `www.tiktok.com/api/item/detail/` -> empty body (needs X-Gnarly signature)
- `/api/post/item_list/`, `/api/mix/item_list/` unsigned -> 429/empty
- SSR `video.playAddr` logged out -> empty string
- video page fetched with plain `requests` -> WAF 1462-byte challenge page
- launching the server with `Start-Process -WindowStyle Hidden` -> Chromium window inherits
  SW_HIDE and is invisible; start it without that flag

## ENV
- python 3.12 has playwright; `python server.py`, port 8765
- the API maps a drama episode url to `/shortdrama/episode/<dramaID>/<episode>` after redirect
- logged-in video page can answer 403 for a few minutes after heavy traffic (WAF) — it clears
