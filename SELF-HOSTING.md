# Self-hosting

How to run, secure, back up and upgrade your own instance. The [README](README.md)
covers the basics; this guide goes deeper. Claims cite the file they come from, so
you can check them against the version you run.

Contents: [Docker Compose](#docker-compose) · [Environment variables](#environment-variables) ·
[Reverse proxy](#reverse-proxy) · [Cloudflare Tunnel](#cloudflare-tunnel) ·
[Backups and restore](#backups-and-restore) · [Upgrades](#upgrades) ·
[Single process](#single-process-only) · [Demo mode](#demo-mode) · [Troubleshooting](#troubleshooting)

## Docker Compose

### Files

| File | Role |
| --- | --- |
| `docker-compose.yml` | One service, `web`: builds the `Dockerfile` and tags it `sufyanmotala/transactions-web:latest`; container name `transactions-web`; `restart: unless-stopped`. |
| `Dockerfile` | Python 3.14 (`ghcr.io/astral-sh/uv:python3.14-trixie-slim`); installs only the web app's production dependencies from `uv.lock` (`--frozen --no-dev`). |
| `.env` | Read by Compose through `env_file` in `docker-compose.yml`. Not in the repo; you create it. `.dockerignore` keeps `.env` and `*.db` out of the image. |
| `docker-compose.demo.yml` | A separate public-demo setup; see [Demo mode](#demo-mode). |

### Setup

```bash
printf 'SECRET_KEY=%s\nTZ=America/Toronto\n' "$(openssl rand -hex 32)" > .env
chmod 600 .env
docker compose up -d
```

`SECRET_KEY` is required: the app refuses to start without at least 32
characters (`config.py`: `MIN_SECRET_KEY_LENGTH`, `Settings.from_env`). Then open
`http://localhost:8000`, register, and add a connection under
**Settings → Add Connection**. Registration is open to anyone who can reach the
app (`AGENTS.md`, "Decisions already made"), so don't expose the first-run page
to the internet before you've created your account; consider a reverse proxy
with authentication or a private network.

### Ports

- The container listens on `PORT` (default `8000`; `Dockerfile` sets
  `ENV PORT=8000`, `EXPOSE 8000`) on `0.0.0.0`.
- `docker-compose.yml` publishes `"8000:8000"`, which binds **all host
  interfaces**. Behind a reverse proxy on the same host, change it to
  `"127.0.0.1:8000:8000"`, otherwise people can reach the app directly, bypassing
  the proxy. If you change `PORT`, change both sides of the mapping.

### Volume and user

- Data lives in the named volume `transaction_data`, mounted at `/data`
  (`docker-compose.yml`; `Dockerfile` has `VOLUME /data`, `XDG_DATA_HOME=/data`).
- The database file is `/data/transactions-web/transactions.db`
  (`config.py`: `database_url_from_env`). The directory is created on start
  (`db.py`: `create_db_engine`).
- The process runs as the system user `app`, uid 1000, with no home directory
  (`Dockerfile`). `/data` is chowned to it in the image. A fresh named volume
  inherits that ownership; a **bind mount** (`./data:/data`) does not, so
  `chown 1000 ./data` first, or the app can't create its database.

### Health check

`GET /healthz` returns `ok` without signing in if the database answers
`SELECT 1` (`routes/health.py`). The image's `HEALTHCHECK` calls it every 30 s
with a 30 s start period (`Dockerfile`).

### Server command

`uvicorn transactions_web.main:app --host 0.0.0.0 --port $PORT --no-proxy-headers`
(`Dockerfile`). Uvicorn's own proxy-header handling is off on purpose; the app
reads `X-Forwarded-For` itself, only from `TRUSTED_PROXIES`
(`network.py: client_ip`).

## Environment variables

All are read in `apps/transactions-web/src/transactions_web/config.py`
(`Settings.from_env`) unless noted. Invalid values stop the app at startup with a
`ConfigError` naming the variable. An **empty** value counts as unset for every
variable below except `PORT` and `HOST` (`_int_env`, `_bool_env`, `_timezone_env`
test `if not value`). An empty `PORT` makes the container's `--port ""` fail and
the dev server's `int("")` fail; an empty `HOST` is passed to uvicorn as is.

| Variable | Default | Meaning |
| --- | --- | --- |
| `SECRET_KEY` | none; required (≥ 32 chars) | Signs the session cookie (`app.py`: `SessionMiddleware`) and, via HKDF, derives the key that encrypts stored provider credentials (`app.py`, `transactions_core/security.py: Encryptor.from_secret`). Must be random, not a passphrase. Optional only with `DEMO_MODE`, where a random one is generated per start. |
| `TZ` | `UTC` | IANA zone name used for displaying dates and grouping transactions by month. Not a timestamp storage setting; storage is UTC (`db.py: UTCDateTime`). Invalid names are rejected. |
| `SYNC_INTERVAL_MINUTES` | `360` | Background sync period. `0` (or negative) disables background sync. Whole number. |
| `SYNC_COOLDOWN_MINUTES` | `15` | Minimum gap between syncs of one connection, manual refresh included. Whole number. |
| `SECURE_COOKIES` | `false` | Accepts `1/true/yes` and `0/false/no` (case-insensitive); anything else is an error. When true: the session cookie gets the `Secure` flag (`https_only` in `app.py`) and every response carries `Strict-Transport-Security: max-age=31536000` (`headers.py`). |
| `TRUSTED_PROXIES` | empty | Comma-separated IPs or CIDRs (`parse_trusted_proxies`, host bits allowed). `X-Forwarded-For` is believed only from these peers. |
| `PORT` | `8000` | Listen port. Read by the `Dockerfile` command, and by the dev server `main.py: start`. |
| `DEMO_MODE` | `false` | Public demo mode; see [Demo mode](#demo-mode). Never use with real data. |
| `DATABASE_URL` | SQLite file under `$XDG_DATA_HOME/transactions-web/transactions.db` | A SQLAlchemy URL. If unset, `XDG_DATA_HOME` is used, then `~/.local/share` (`database_url_from_env`). |
| `XDG_DATA_HOME` | `/data` in the image | Base directory for the default database. Set in the `Dockerfile`; only matters if `DATABASE_URL` is unset. |
| `HOST` | `127.0.0.1` | Only for the dev command `uv run web` (`main.py: start`, which also enables reload). The container ignores it; it binds `0.0.0.0`. |

Cookie facts from `app.py`: lifetime 30 days (`SESSION_MAX_AGE`), `SameSite=Lax`.
The session is a signed cookie, and logging out bumps the user's
`session_version`, which invalidates copies of the cookie (`auth.py`).

`SECRET_KEY` rotation: changing it invalidates every session **and** makes
stored credentials undecryptable. A sync then reports "Stored credentials could
not be decrypted; SECRET_KEY may have changed. Reconnect." (`sync.py`). Your
accounts and transaction history stay in the database, but each connection must
be set up again with a new setup token.

Only SQLite is exercised by the code: `db.py` adds SQLite-specific settings
(foreign keys on, WAL) and `migrations/env.py` has SQLite-specific handling.
Other `DATABASE_URL` backends are accepted by `create_db_engine` but this guide
assumes SQLite.

## Reverse proxy

What the code does and doesn't do:

- **Client IP** comes from `X-Forwarded-For` only when the TCP peer is inside
  `TRUSTED_PROXIES`. The header is read from the right, skipping trusted
  addresses, and the first untrusted one is the client (`network.py: client_ip`).
  The `Forwarded` header is **not** parsed; it only triggers the warning below.
- The client IP matters for the login throttle (`auth.py: LoginThrottle`).
  Failed logins over 15 minutes are limited to 10 per username+IP, 50 per IP, and
  200 per username (IPv6 grouped by /64). Without `TRUSTED_PROXIES`, everyone
  behind the proxy shares one IP, so 50 failures from anyone block logins for all.
- If a request has `X-Forwarded-For` or `Forwarded` from an untrusted peer, the
  app logs a warning at most once an hour, naming the peer address
  (`network.py: _warn_if_forwarded`). This is the signal to set `TRUSTED_PROXIES`.
- **HTTPS is not detected.** The app never looks at `X-Forwarded-Proto`. The
  `Secure` cookie flag and HSTS depend solely on `SECURE_COOKIES`. Set it to
  `true` when users reach the site over HTTPS. If it is `true` but someone browses
  over plain HTTP, the browser won't store/send the cookie (except on
  `localhost` in most browsers) and login appears to do nothing.
- Don't trust a whole Docker subnet; trust only the proxy's address (the demo
  compose file says why: another container could forge visitor IPs).
  Find the address with `docker network inspect <network>`; give the proxy a
  fixed address or its network may reassign it after a restart.
- The app sets its own security headers (`headers.py`): CSP, `X-Frame-Options:
  DENY`, `nosniff`, `Referrer-Policy: same-origin`, and `Cache-Control: no-store`
  on HTML. Don't strip them. The CSP only allows scripts from the app itself
  and two exact CDN file URLs (`CDN_SCRIPTS` in `headers.py`: the Tailwind
  script on `cdn.tailwindcss.com` and htmx on `unpkg.com`), not those whole
  hosts; **the browser, not the server, loads these**, so a
  Content-Security-Policy you add at the proxy must not be stricter than this.

Set these, replacing the address with your proxy's as seen by the app. Inside
the container the app sees the peer address on the Docker network: the bridge
gateway (`172.17.0.1` on the default bridge, `172.x.0.1` on a Compose network)
when the proxy runs on the host and connects to a published port, never
`127.0.0.1`. Read the exact address from the `X-Forwarded-For` warning in the
app's log (it names the peer; logged at most once an hour), and put that in
`TRUSTED_PROXIES`. The example below is for a proxy container with a fixed address:

```ini
SECURE_COOKIES=true
TRUSTED_PROXIES=172.18.0.2
```

### nginx

Proxy on the host, app published on `127.0.0.1:8000` (see [Ports](#ports)). The
proxy connects to the published port, so the container sees the Docker bridge IP
(commonly `172.17.0.1`), **not** `127.0.0.1`. Start with it empty, send one
request, and copy the peer address from the `X-Forwarded-For` warning in the log
(until set, all visitors share one IP for the login throttle, so do this briefly).
The gateway is the host's address, so any process on the host can forge
`X-Forwarded-For` once trusted:

```ini
# the address from your warning:
TRUSTED_PROXIES=172.17.0.1
```

`http2 on;` below needs nginx 1.25.1 or newer; on older versions write
`listen 443 ssl http2;` instead and drop that line.

```nginx
server {
    listen 443 ssl;
    http2 on;
    server_name transactions.example.com;
    # ssl_certificate / ssl_certificate_key ...

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        # $proxy_add_x_forwarded_for appends the peer address to any
        # client-supplied header, which is what client_ip() expects.
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;  # not read by the app; harmless
    }
}
```

### Caddy

```caddyfile
transactions.example.com {
    reverse_proxy 127.0.0.1:8000
}
```

Caddy sets `X-Forwarded-For` itself. If Caddy itself is behind another proxy,
Caddy only keeps that proxy's header when told to trust it (`trusted_proxies` in
Caddy's `servers` options); otherwise it replaces the header with its own
peer, which is fine for the app as long as `TRUSTED_PROXIES` names Caddy. A Caddy
on the host reaches the container the same way as nginx does, so use the bridge
IP from the warning (see [nginx](#nginx)).

### Proxy in Docker on the same network

Don't publish port 8000 at all; put both containers on a shared network and
proxy to `http://transactions-web:8000` (container name from
`docker-compose.yml`). `TRUSTED_PROXIES` is then the proxy container's address on
that network.

## Cloudflare Tunnel

`docker-compose.demo.yml` is a working reference (the demo, but the networking
pattern is the same):

1. Create a network with a fixed subnet: `docker network create --subnet 172.30.0.0/24 cloudflared`.
2. Run `cloudflared` on it at a fixed address (e.g. `172.30.0.2`, configured with
   `ipv4_address`), or `docker network connect --ip 172.30.0.2 cloudflared <container>`.
3. Attach the app to the same (external) network, publish no ports, and set
   `TRUSTED_PROXIES=172.30.0.2` and `SECURE_COOKIES=true`.
4. In the tunnel's public hostname settings, point the service at
   `http://transactions-web:8000` (container name in `docker-compose.yml`; the demo
   file uses `transactions-demo`).

Cloudflare terminates TLS, so `SECURE_COOKIES=true` is right. cloudflared
connects from its Docker address, which is why that address is the one to trust.
Cloudflare's own `CF-Connecting-IP` header is not read by the app; the client IP
comes from `X-Forwarded-For`. Anyone who can reach the hostname can register, so
protect the app with Cloudflare Access if it's only for you.

## Backups and restore

### What to back up

Two things, and both are needed to restore a working instance:

1. **The database**: `/data/transactions-web/transactions.db` in the volume
   (accounts, transactions, user password hashes, **encrypted** provider
   credentials).
2. **`SECRET_KEY`**: your `.env`. The credentials in the database are encrypted
   with a key derived from it (`security.py: Encryptor.from_secret`, HKDF-SHA256 +
   Fernet). **If it is lost, the stored credentials cannot be recovered**; there
   is no other key copy. You can still restore the data, but you must reconnect
   every provider. Store the key separately from the database backup (a backup
   holding both defeats the encryption).

`SECRET_KEY` must be restored exactly; a trailing newline or quotes can change
it. Also keep SimpleFIN setup tokens' limits in mind: a token is one-time, so
reconnecting means generating a new one at your provider.

### Taking a backup

The database runs in WAL mode (`db.py: _configure_sqlite`), so the data can sit in
`transactions.db-wal` as well. Copying only `transactions.db` from a running app
can miss recent writes or be inconsistent. Use SQLite's online backup, which
needs no Docker-wrapped `sqlite3` binary (the image is slim and has Python):

```bash
docker compose exec web python -c "
import sqlite3
src = sqlite3.connect('/data/transactions-web/transactions.db')
dst = sqlite3.connect('/data/transactions-web/backup.db')
src.backup(dst); dst.close(); src.close()"
docker compose cp web:/data/transactions-web/backup.db ./transactions-$(date +%F).db
docker compose exec web rm /data/transactions-web/backup.db
```

Alternatively `docker compose stop web`, copy the whole `transactions-web`
directory out of the volume (including any `-wal` / `-shm` files), and start it again.

### Restore

```bash
docker compose down
# put the backup in the volume; the file must be owned by uid 1000
docker run --rm -v transactions_transaction_data:/data -v "$PWD":/backup alpine \
  sh -c 'mkdir -p /data/transactions-web && rm -f /data/transactions-web/transactions.db-* \
         && cp /backup/transactions-YYYY-MM-DD.db /data/transactions-web/transactions.db \
         && chown -R 1000 /data/transactions-web'
# restore the original SECRET_KEY in .env, then
docker compose up -d
```

The volume name is prefixed with the Compose project name (the directory name by
default); check with `docker volume ls`. Delete stale `-wal`/`-shm` files as
above or they may be replayed over the restored file. Migrations run on start, so
a backup from an older version is upgraded automatically.

## Upgrades

```bash
docker compose pull      # or: git pull && docker compose build
docker compose up -d
```

Schema migrations are Alembic migrations bundled in the app
(`transactions_web/migrations/versions/`). They run **automatically at every
startup**, before the app serves requests (`app.py` lifespan →
`db.py: run_migrations`, upgrading to `head`). There's no separate migration
command to run, and the app has no downgrade path. Practical consequences:

- Take a [backup](#backups-and-restore) before upgrading across versions. If a
  migration fails, the app does not start; the logs show the error. On SQLite,
  migrations run with foreign keys off and are rolled back if they leave
  dangling references (`migrations/env.py`).
- To go back to an older image, restore the pre-upgrade backup; the older app does
  not know newer schema revisions.
- Read the README's upgrade notes before upgrading, for example: set
  `TRUSTED_PROXIES` first if you use a reverse proxy, and note that an upgrade
  can sign everyone out once (README, "Configuration").
- Earlier versions that stored `app.db` are not migrated: this version creates a
  new `transactions.db`, and you re-add your accounts and connections (README,
  "Upgrading from an earlier version").

## Single process only

Run exactly one container and one worker. The app runs its own background sync
inside the process (`app.py` lifespan: `run_background_sync`), and
login throttling and the proxy-warning state live in process memory
(`auth.py: LoginThrottle`, `network.py: _last_proxy_warning`). More workers would
duplicate syncs and multiply the login limits (`AGENTS.md`: "Run a single
process"; README). Don't add `--workers`, don't scale the Compose service, and
don't put two containers on one database. Because the throttle is in memory,
restarting the app also resets it.

## Demo mode

`DEMO_MODE=true` turns the app into a public sandbox demo (`demo.py`). It's not
for your data:

- No sign-in or registration; each visitor gets a sandbox user with generated
  Demo Bank data, deleted after 24 h (`SANDBOX_LIFETIME`); cleanup runs every 10
  minutes.
- No outbound requests at all: the HTTP client uses `demo.NoNetworkTransport`
  (`app.py`).
- Startup fails if the database contains any user that isn't a sandbox
  (`demo.py: check_database`), so give it its own database. Never flip
  `DEMO_MODE` on for your real instance's volume.
- `SECRET_KEY` optional (random per start).
- Limits (`demo.py` constants): 10 sandboxes/hour per IP, 120 per 10 minutes
  overall, 500 sandboxes at once, 3 connections per sandbox, 10 connects/hour per
  sandbox, 16 KB request bodies.

`docker-compose.demo.yml` hosts it: no published ports, join the `cloudflared`
network, a `tmpfs` at `/data` (256 MB, uid/gid 1000, mode 0700) so nothing
persists, `SYNC_INTERVAL_MINUTES=0`, `SECURE_COOKIES=true`, and
`TRUSTED_PROXIES=172.30.0.2`. It uses the published image, with no `build:`.
For a local try-out, see the comments at the top of that file.

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| Container exits at start: `SECRET_KEY must be set to at least 32 random characters` | Missing/short key. Set it in `.env` (`openssl rand -hex 32`). If `.env` doesn't exist, Compose itself errors on `env_file`. |
| `ConfigError`: `<VAR> must be a whole number / true or false / an IANA time zone / comma-separated IP addresses…` | A malformed value (`config.py`). `SECURE_COOKIES=on` is rejected; use `true`. |
| `unable to open database file` / permission denied on `/data` | Volume or bind mount not writable by uid 1000. `chown 1000` the directory. |
| Login does nothing / immediately logged out over HTTPS or HTTP | `SECURE_COOKIES=true` while visiting over plain HTTP, or an HTTP proxy hop. Use HTTPS, or set it to `false` for local HTTP only. |
| "Too many failed attempts" for everybody; log warning about `X-Forwarded-For … not in TRUSTED_PROXIES` | Proxy not trusted, so all users share its IP. Set `TRUSTED_PROXIES` to the proxy address shown in the warning. Throttle resets on restart or after 15 min. |
| Settings shows "Stored credentials could not be decrypted; SECRET_KEY may have changed. Reconnect." | The key differs from the one used when connecting. Restore the old `SECRET_KEY`, or reconnect each provider. |
| Setup token refused: not HTTPS / non-public address | Provider server addresses must be HTTPS and resolve to public IPs (`transactions_core/network.py: ensure_public_url`). Providers on your LAN are not supported. |
| Data stale | Background sync runs every `SYNC_INTERVAL_MINUTES` (not at all if `0`), and each connection no more often than `SYNC_COOLDOWN_MINUTES`. Errors show on **Settings**; previous data stays visible. |
| Dates/months off by a few hours | Set `TZ` to your IANA zone (default `UTC`). |
| Container "unhealthy" | `docker compose logs web`; the check hits `/healthz` on `PORT` inside the container, so it fails if the database can't be opened or a migration failed. |
| `Demo mode must use a database of its own` | `DEMO_MODE` is on over a database with real users. Turn it off, or use another volume. |

Useful commands: `docker compose logs -f web`, `docker compose ps` (health).
