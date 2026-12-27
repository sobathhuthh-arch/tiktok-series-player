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

When `ACCESS_TOKEN` is set, every route except `/healthz` needs the token (see Deploy).

| route | what it does |
|---|---|
| `/` | player page |
| `/healthz` | `{"ok":true}`, no auth |
| `/api/status` | logged-in state of the resolver browser (`loggedIn`, `cookies`, `interactive`) |
| `/api/login` | puts the browser window on tiktok.com/login and raises it (local only; hosted answers 409) |
| `/api/cookies` | localhost only: current tiktok.com cookies as a Cookie header string, for `TIKTOK_COOKIES` |
| `/api/resolve?url=` | link -> drama + full episode list + current episode |
| `/api/play?id=&handle=` | episode id -> signed media url (cached 25 min) |
| `/media?u=` | media proxy: the CDN 403s anonymous requests, so the server streams the bytes through with `requests`, the browser's cookies + tiktok Referer/Origin, Range passed through, one response capped at 64 MB |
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

## deploy

Freebuff Sites (JS Workers) cannot run this app: it needs Python + Chromium. Use a container
host (Fly.io config is in `fly.toml`, Dockerfile included) or a VPS.

### env

| env | example | what it does |
|---|---|---|
| `HOST` | `0.0.0.0` | bind address. With no `ACCESS_TOKEN` the server refuses to start on a non-loopback host. |
| `PORT` | `8080` | port to listen on (host-injected). |
| `HEADLESS` | `1` | Chromium runs with no window; `/api/login` answers `409` with `hosted mode: no window to log into; set TIKTOK_COOKIES`. |
| `TIKTOK_COOKIES` | `sessionid=...; sid_tt=...` | TikTok login. A raw Cookie header string or a JSON list of Playwright cookies. Applied to the context before the first navigation (domain `.tiktok.com`). |
| `ACCESS_TOKEN` | long random string | Gate for every route except `/healthz`. |
| `BROWSER_PROFILE_DIR` | `/data/browser_profile` | Optional. Where the browser profile lives (the volume on Fly). Holds the profile only. |

### where TIKTOK_COOKIES comes from

On your PC with the local server running and logged in:

```
curl -s http://127.0.0.1:8765/api/cookies
```

It prints one line: the tiktok.com cookies as a Cookie header string. Paste that line into the
host secret `TIKTOK_COOKIES` (nothing else in the reply). The debug routes, including
`/api/cookies`, exist only when the server is bound to `127.0.0.1`.

Cookies expire. If `/api/status` returns `loggedIn:false`, log in again on the PC and repeat.

### access token

Every route except `/healthz` (and `/media` too) needs the token:

- Browser / phone: open `https://<host>/?k=<ACCESS_TOKEN>` once. The server sets an HttpOnly
  cookie `tsp_auth` and the page keeps working.
- Scripts: send `Authorization: Bearer <ACCESS_TOKEN>`.
- Without the token the server answers `401 {"error":"unauthorized"}`.
- Token compare is constant-time (`hmac.compare_digest`).

### option 1: Fly.io (`fly.toml` included)

The config is always-on: `auto_stop_machines = "off"`, `auto_start_machines = false`,
`min_machines_running = 1`, one `shared-cpu-1x` 1 GB machine, region `sin`, volume
`tiktok_profile` mounted at `/data`. `fly.toml` sets `BROWSER_PROFILE_DIR =
"/data/browser_profile"`, so the Chromium profile lives inside the `/data` volume (the volume
holds only that profile). Change `app` in `fly.toml` to the name you create.

Ordered commands:

```
fly auth login
fly apps create <app>               # then set app = "<app>" in fly.toml
fly volumes create tiktok_profile --region sin --size 1 --app <app>
fly secrets set --app <app> \
  ACCESS_TOKEN="$(openssl rand -hex 24)" \
  TIKTOK_COOKIES="<one line from /api/cookies>"
fly deploy --app <app>
fly status --app <app>               # confirm 1 machine started, not stopped
```

Base URL: `https://<app>.fly.dev`.

Docker build check (any machine with Docker):

```
docker build -t tiktok-series-player .
docker run --rm -p 8080:8080 \
  -e HOST=0.0.0.0 -e PORT=8080 -e HEADLESS=1 \
  -e ACCESS_TOKEN=testtoken -e TIKTOK_COOKIES='sessionid=...' \
  -v tsp_data:/data tiktok-series-player
```

### option 2: VPS (Ubuntu 24.04, systemd + nginx + certbot)

Needs: 1 vCPU / 1 GB RAM, always on. Replace `player.example.com` and the token.

```bash
# 1. packages
sudo apt update
sudo apt install -y python3.12 python3.12-venv python3-pip git nginx certbot python3-certbot-nginx curl

# 2. user + code + deps
sudo useradd --system --create-home --home-dir /opt/tiktok-series-player --shell /usr/sbin/nologin tsp
sudo -u tsp git clone https://github.com/sobathhuthh-arch/tiktok-series-player.git /opt/tiktok-series-player
cd /opt/tiktok-series-player
sudo -u tsp python3 -m venv venv
sudo -u tsp venv/bin/pip install -r requirements.txt
# Chromium + its system libraries (root needed for apt); keep the browser in the app folder
sudo env PLAYWRIGHT_BROWSERS_PATH=/opt/tiktok-series-player/ms-playwright \
  /opt/tiktok-series-player/venv/bin/python -m playwright install --with-deps chromium
sudo chown -R tsp:tsp /opt/tiktok-series-player/ms-playwright

# 3. environment file (root:tsp, 640) - secrets stay here, never in git
sudo install -d -m 750 -o root -g tsp /etc/tiktok-player
sudo tee /etc/tiktok-player/env >/dev/null <<'EOF'
HOST=127.0.0.1
PORT=8765
HEADLESS=1
ACCESS_TOKEN=replace-with-a-long-random-token
TIKTOK_COOKIES=replace-with-the-line-from-api-cookies
BROWSER_PROFILE_DIR=/var/lib/tiktok-player/browser_profile
PLAYWRIGHT_BROWSERS_PATH=/opt/tiktok-series-player/ms-playwright
EOF
sudo chown root:tsp /etc/tiktok-player/env
sudo chmod 640 /etc/tiktok-player/env

# 4. systemd unit
sudo tee /etc/systemd/system/tiktok-player.service >/dev/null <<'EOF'
[Unit]
Description=TikTok series player
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=tsp
Group=tsp
WorkingDirectory=/opt/tiktok-series-player
EnvironmentFile=/etc/tiktok-player/env
StateDirectory=tiktok-player
ExecStart=/opt/tiktok-series-player/venv/bin/python server.py
Restart=always
RestartSec=3
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable --now tiktok-player
systemctl status tiktok-player --no-pager
curl -s http://127.0.0.1:8765/healthz

# 5. nginx reverse proxy (plain HTTP to the app; no websockets needed)
sudo tee /etc/nginx/sites-available/tiktok-player >/dev/null <<'EOF'
server {
    listen 80;
    listen [::]:80;
    server_name player.example.com;

    location / {
        proxy_pass http://127.0.0.1:8765;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_buffering off;
        proxy_request_buffering off;
        proxy_read_timeout 300s;
        proxy_send_timeout 300s;
    }
}
EOF
sudo ln -sf /etc/nginx/sites-available/tiktok-player /etc/nginx/sites-enabled/tiktok-player
sudo nginx -t && sudo systemctl reload nginx

# 6. TLS
sudo certbot --nginx -d player.example.com
```

Point DNS A/AAAA for `player.example.com` at the VPS before certbot. Open ports 80 and 443.
When `X-Forwarded-Proto` is `https`, the auth cookie is set with `Secure`.

Update later:

```bash
sudo -u tsp git -C /opt/tiktok-series-player pull
sudo -u tsp /opt/tiktok-series-player/venv/bin/pip install -r /opt/tiktok-series-player/requirements.txt
sudo systemctl restart tiktok-player
```

### test list (run on the deployed host)

```
H=https://<host>
T=$ACCESS_TOKEN

# a
curl -s $H/healthz
# b
curl -s "$H/api/status?k=$T"
# c
curl -s "$H/api/resolve?k=$T&url=https%3A%2F%2Fvt.tiktok.com%2FZStNyHvkD%2F"
# d
curl -s "$H/api/play?k=$T&id=7720992272694775041&handle=bluehourtales_id"
# e  (use the url from d, url-encoded)
curl -s -D- -o /dev/null -r 0-2000 -H "Authorization: Bearer $T" \
  "$H/media?u=<urlencoded url from d>"
# f  open $H/?k=$T on the phone: episode grid with covers, ep 4 plays, next goes to ep 5
# g
curl -s -o /dev/null -w '%{http_code}\n' $H/api/status   # expect 401
```
