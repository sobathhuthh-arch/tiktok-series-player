# tiktok-series-player

Paste one episode link, get the whole TikTok short drama in one player: episode list, next /
prev, autoplay next, resume where you stopped.

## what it does with a link

1. `vt.tiktok.com/…` short link is expanded.
2. The episode page is loaded in a real browser (`browser_profile/`) and its SSR payload gives
   `dramaInfo` -> `dramaID`, `dramaName`, `numVideos`, `EpisodeNumber`.
3. The full episode list comes from TikTok's own drama endpoint
   (`/api/drama/episode/item_list/`), fetched from inside the page so TikTok's SDK signs the
   call and returns covers + durations.
4. Each episode's streaming URL is resolved through the same signed session and cached for
   25 minutes. The next two episodes are prefetched while you watch the current one.

## run

```
cd C:\Users\Nha\.cline\data\workspaces\chat\tiktok-series-player
python server.py
```

A Chromium window opens with its own profile in `./browser_profile`. Log in to TikTok there
once — the session sticks for later runs (cookies live in that folder).

Then open http://127.0.0.1:8765/ and paste any episode link.

## routes

| route | what it does |
|---|---|
| `/` | player page |
| `/api/status` | logged-in state of the resolver browser |
| `/api/login` | puts the browser window on tiktok.com/login and raises it |
| `/api/resolve?url=` | link -> drama + full episode list + current episode |
| `/api/play?id=&handle=` | episode id -> signed media url (cached 25 min) |
| `/media?u=` | media proxy: the CDN 403s anonymous requests, so the server re-fetches with the browser's cookies + tiktok Referer/Origin and streams the bytes (Range is forwarded, so seeking works) |
| `/api/episodes?id=` | cached episode list for a drama |
| `/api/shot`, `/api/open`, `/api/fetch`, `/api/probe` | debug helpers (screenshot the resolver browser, navigate it, signed in-page fetch, range-probe a url) |

## files

- `server.py` — local HTTP server (routes above)
- `resolver.py` — TikTok access: unsigned drama endpoints + the Playwright browser service
- `player.html` — the player UI (single file, no dependencies)
- `test_ui.py` — end-to-end check: pastes the link, waits for playback, jumps to the end and
  asserts it rolls into the next episode
- `probe/` — dev scratch: the requests that mapped TikTok's drama endpoints (not needed to run)

## notes

- Logged out, TikTok still answers the drama metadata endpoints (title, description, episode
  order, covers) but withholds the media URL — the page shows "Log in to start watching".
- The logged-in video page sometimes answers **403** for a while (TikTok WAF after heavy
  traffic); `/api/play` reports `http 403 ... wait a minute and retry` and the UI re-resolves
  on its own. It clears by itself.
- The CDN (v16-webapp-prime) 403s any request that lacks the session cookies, so `/media`
  sits in front of it.
- Play URLs are signed and expire; the UI re-resolves automatically on a stream error.
- Only works for videos that carry a `dramaInfo` block (TikTok short dramas / series). Plain
  multi-part uploads with no drama grouping have nothing to follow — that is a TikTok-side
  limit, not a bug here.
