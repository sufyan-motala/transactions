# Transactions

A self-hosted viewer for your bank accounts and transactions, aggregated from
financial data providers. Built with **Python**, **FastAPI**, **HTMX** and
**SQLite**, and managed as a [`uv`](https://github.com/astral-sh/uv) workspace.

Supported providers:

- **[SimpleFIN](https://www.simplefin.org)**: available now
- **Canada's Consumer-Driven Banking**: planned once its technical standard is published
- **Demo Bank**: generated sample data for the [demo](#-demo) and for trying the CLI; it never contacts a bank

> [!IMPORTANT]
> To use SimpleFIN, first link your bank accounts through a SimpleFIN server such as
> [SimpleFIN Bridge](https://bridge.simplefin.org) to get a **setup token**.

## Repository layout

| Path | Purpose |
| --- | --- |
| `packages/transactions-core` | Provider-neutral models, the provider interface and registry, and provider implementations |
| `apps/transactions-web` | The web app: accounts, background sync and the transaction feed |
| `apps/transactions-cli` | A command-line client (installed as the `finance` command) for quick checks and scripting |
| `Dockerfile`, `docker-compose.yml`, `docker-compose.demo.yml` | The web app's image, the compose file for running it, and the compose file for hosting the public [demo](#-demo) |
| `apps/transactions-web/src/transactions_web/migrations` | Alembic schema migrations, applied when the web app starts |

## 🚀 Run with Docker Compose

### 1. Create a `.env` file

```ini
# Required. Signs sessions and encrypts stored bank credentials.
# Generate with: openssl rand -hex 32
SECRET_KEY=replace_with_at_least_32_random_characters

# Optional; see Configuration below.
TZ=America/Toronto
```

> [!WARNING]
> Changing `SECRET_KEY` later signs everyone out and makes stored bank credentials
> unreadable, so every connection has to be added again.

### 2. Start the service

```bash
docker compose up -d
```

Then open [http://localhost:8000](http://localhost:8000), create an account, and
go to **Settings → Add Connection**. Choose your provider and follow its steps;
for SimpleFIN, that means pasting a setup token.

Data is stored in the `transaction_data` volume. Database migrations run
automatically when the container starts.

For reverse proxies, Cloudflare Tunnel, upgrades and troubleshooting, see
[SELF-HOSTING.md](SELF-HOSTING.md). Backups: [Backup and restore](#backup-and-restore).

### Configuration

| Variable | Default | Description |
| --- | --- | --- |
| `SECRET_KEY` | *(required)* | At least 32 random characters. The example value from this README is refused. |
| `TZ` | `UTC` | [Time zone](https://en.wikipedia.org/wiki/List_of_tz_database_time_zones) used to display dates and group transactions by month. |
| `SYNC_INTERVAL_MINUTES` | `360` | How often connections are synced in the background. `0` disables background sync. |
| `SYNC_COOLDOWN_MINUTES` | `15` | Minimum time between syncs of a connection, including manual syncs. Protects provider rate limits. |
| `SECURE_COOKIES` | `false` | **Set to `true` whenever you serve over HTTPS** (e.g. behind a reverse proxy) so the session cookie is never sent over plain HTTP. Also sends HSTS, so browsers keep using HTTPS for a year. It stays off by default because the Docker Compose setup above publishes plain HTTP (`http://<host>:8000`), where browsers drop secure cookies and nobody could sign in. |
| `TRUSTED_PROXIES` | *(empty)* | Comma-separated IP addresses or CIDR ranges of reverse proxies in front of the app, e.g. `192.0.2.0/24`. The client's IP is read from `X-Forwarded-For` only when the connection comes from one of these; otherwise the connection's own address is used and the header is ignored. Leave empty unless the app is only reachable through the proxy. |
| `PORT` | `8000` | Port the server listens on inside the container. `docker-compose.yml` publishes port `8000`, so if you change this, change its `ports` mapping to match. |
| `DEMO_MODE` | `false` | Run as a public demo with sample data; see [Demo](#-demo). Never enable it for your own data. |
| `DATABASE_URL` | SQLite file `transactions.db` in `$XDG_DATA_HOME/transactions-web` | SQLAlchemy URL, to store data elsewhere. The image sets `XDG_DATA_HOME=/data`, so in Docker the database is `/data/transactions-web/transactions.db` in the `transaction_data` volume. |

Every response carries security headers, including error pages. The
Content-Security-Policy restricts everything to the app's own files, apart from the
pinned Tailwind and HTMX scripts from their CDNs and inline styles (Tailwind
generates them at runtime). State-changing requests (POST and the like) are also
refused with `403` when the browser says they came from another site
(`Sec-Fetch-Site`), or when their `Origin` isn't the `Host` they were sent to, on
top of the CSRF token. Requests without those headers, such as from `curl`, are
still checked by the token alone. A page left open since you signed out or back in
holds a stale token, so its actions are refused. **Sync now** and the switches then
reload the page. Other forms take you to the login page (the demo: to its
dashboard) if you are signed out. If you have signed in again, and always for the
login and register forms, they show the `403` error, so go back and reload the page
yourself.
A reverse proxy must pass the original `Host` header through (the default for nginx
`proxy_set_header Host $host`, Caddy and Cloudflare Tunnel; Traefik does so too); if
it rewrites `Host`, sign-in and other forms fail with 403.

Request bodies over 64 KB are refused with `413`. The app's own forms are far
smaller.

Registration attempts are limited to 10 per hour per client IP (accepted or
rejected alike), using the same client IP handling as logins. Failed logins are throttled for 15 minutes, counted three ways: 10 for one
username from one client IP, 50 from one client IP across all usernames, and
200 for one username from all IPs. A single client therefore can't lock anyone
else out of their account; that takes failures from at least 20 different IPs.
An attempt counts as a failure while its password is checked, so parallel
guesses can't get past the limits. IPv6 clients are counted per /64 network. Behind a reverse proxy, set
`TRUSTED_PROXIES` to the proxy's own address, not a whole Docker network
(another container on it could forge visitor IPs); see
[SELF-HOSTING.md](SELF-HOSTING.md#reverse-proxy). Without it every client
shares the proxy's IP, so 50 failed logins from anyone block logins for
everyone for 15 minutes. When a request carries `X-Forwarded-For` or
`Forwarded` from an address not in `TRUSTED_PROXIES`, the app logs a warning
(at most hourly) saying so. If the number of tracked failing IPs or usernames
exceeds 10,000 (a flood of failed logins), the oldest entries are forgotten and
a warning is logged.

**Upgrading:** if you run behind a reverse proxy, set `TRUSTED_PROXIES` before
upgrading to this version, and check the logs for the warning afterwards.

Sessions last 30 days from your last visit. Logging out signs you out on every
device and browser, and makes any copy of the session cookie stop working.
Upgrading to this version signs everyone out once.

`GET /healthz` returns `ok` without signing in once the app can reach its
database; the image's `HEALTHCHECK` uses it, and so can an uptime monitor.

Run a single instance (one container, one worker). The app runs its own
background sync, which would be duplicated by additional workers.

### How syncing works

Pages always load from the local database. Each connection is synced in the
background every `SYNC_INTERVAL_MINUTES` (due connections are looked for every
5 minutes, and the interval is never shorter than `SYNC_COOLDOWN_MINUTES`), or
when you press the refresh button, at most once per `SYNC_COOLDOWN_MINUTES`. A
failed attempt counts towards the cooldown too. The background sync works on four
connections at a time, to limit how much memory it uses, with at most three of
the same user. Users take turns, and connections that failed last time go
last, unless they have been due for another whole interval.

The first sync fetches 90 days of history. Later syncs re-fetch from two weeks
before the last successful sync, so late-posting and amended transactions are
picked up. History older than that is kept. If a pending transaction is older
than that, the re-fetch reaches back to it (up to 90 days, as far as the first
sync). If the last successful sync reported a problem with a bank or account,
such as having to sign in again, the next one makes a second request for 90 days,
so transactions from the last 90 days that were missed during the problem are
recovered. That is repeated at most once a day until it succeeds with no such
problem left, so they can take up to about a day to appear after the bank is
fixed. If only that request fails, the rest is still stored. Malformed records don't count as such a problem. An
account whose whole transaction list is malformed gets the last 90 days again once the list is readable. If the list is
malformed or missing in that longer request only, it is tried again once a day for two weeks, then given up. Pending transactions
that the provider stops returning are removed, unless the provider reported a
problem that may cover them. A malformed transaction (or transaction list) only
holds back pending transactions of its own account, not the whole bank
connection, and a malformed connection record only those of that connection's
accounts.

An account that appears later, such as one of a bank you add at the provider, gets
its first 90 days too: the sync that first sees it makes a second request. If that
request fails, the account is added by a later sync instead. If an account seems to have
moved to a connection that the provider doesn't describe (as when a SimpleFIN server moves
from v1 to v2 and sends a malformed connection record), it isn't updated until the provider
does, so it isn't stored twice. If the server returns it under its old connection again, or a
missing account comes back, the last 90 days are fetched again (at most once a day), so nothing
posted meanwhile is lost. 76 days after its last update (or its last balance date, if that is
older and has changed since) it is added as a new account instead, while its 90 days of history still cover the
gap; transactions from the last two weeks before the gap may then show twice. If its bank
was already broken or missing before the move, those days count too. This check doesn't apply when a new
connection continues a revoked one (below).

If a provider rejects a connection's credentials, for example because you revoked its
access, connect again with a new setup token. If the new connection has an account in
common with one whose credentials no longer work, it continues that one, keeping its
history and which of its banks and accounts are hidden, instead of showing everything
twice. This also works if the server moved from SimpleFIN v1 to v2 meanwhile, unless an
account's name changed too and it has too few matching recent transactions to show that
it is the same one. If the provider doesn't describe a moved bank yet when the connections
are joined, its accounts show twice until it does. The first sync that describes the bank
then joins the two copies of each account if their transactions clearly match; otherwise
they stay separate.
The check for a revoked connection is made at each sync during the first day; if it only
succeeds at a later one, an account that either connection was showing by then stays shown.
Accounts that the new token doesn't cover keep their history but stop updating; if it
covers one later, that account's last 90 days are fetched again. A connection that still
works is never replaced, so connecting the same accounts twice does show them twice. If
several connections to an account have stopped working, only one is continued: the one
that synced last, leaving out hidden ones if another shows the account. Disconnect the
others.

If a sync fails, the previous data stays visible and the problem is shown on the
**Settings** page.

A sync is stored in a single database transaction, so a sync that fails or is
interrupted part-way leaves the previous accounts and transactions untouched. A
problem with one account or bank is shown on **Settings** while the rest is
still stored. Storing runs in a separate thread, one sync at a time, so pages keep
loading while a large sync is stored; saving a change may wait a few seconds for
it. Fetching a link is limited to 5 minutes. Requests that fail
transiently (timeouts, connection errors, HTTP 5xx) are retried twice, after 2
and 10 seconds, or after the server's `Retry-After` if that is 30 seconds or
less. Rejected credentials, payment required and rate-limit (HTTP 429) responses
are never retried; the next attempt is the next sync, after the cooldown. If
only older windows of a catch-up sync fail, the newer data is kept, the gap is
reported, and later syncs retry it until it is more than 270 days old. Messages shown on Settings have stored credentials, and the user
info of any URL, masked.

Provider servers must be reachable over HTTPS at a public internet address. A
setup token or access URL pointing to a loopback, private (e.g. `192.168.x.x`),
link-local or other non-public address is refused, including IPv6 addresses that
embed one (IPv4-mapped, IPv4-compatible, 6to4, NAT64), which makes it harder to use
a token to make the server request its own network. The check is enforced when
connecting: the host is resolved once, every address is checked, and the
connection goes to one of those checked addresses (TLS still verifies the
certificate for the original host name), so DNS rebinding can't swap in a private
address. Environment proxy settings (`HTTP_PROXY` and friends) aren't used for
provider requests, since a proxy would resolve the host itself. There is no
setting to allow private addresses, so a SimpleFIN bridge on your own network
isn't supported.

SimpleFIN responses are size-capped, since the server is whoever the setup token
names: the claim response at 64 KiB and the accounts response at 16 MiB and
500,000 JSON values, room for tens of thousands of transactions per 90 days, with
at most 1,000 accounts and 1,000 connections. A larger response is refused as a
provider error, as is any response that declares a compressed
`Content-Encoding` (requests send `Accept-Encoding: identity`), so a compression
bomb can't fill the app's memory. Responses are parsed one at a time in
a separate thread, so a large one pauses the app only briefly while it is parsed.

### Spending totals and preferences

The dashboard shows how much was spent so far this month, and each month in the
list shows that month's total. Spending is money out of the accounts shown on the
dashboard, counting posted transactions only, in your `TZ`. Each currency is
totalled separately.

Under **Settings → Preferences** you can hide money in (deposits, refunds and
payments received) for a spending-only view, and hide pending transactions.
Preferences change the list, not the totals.

Payments between your own accounts, such as paying a credit card from chequing,
can't be told apart from other spending, so they count as money out.

### Hiding connections and accounts

In **Settings**, each connection, each bank within it, and each account has a
switch for whether it shows on the dashboard. Hiding a connection or bank hides
everything under it; showing it again restores each account's own setting.
However, if accounts have since moved (the provider changed a bank's id, or you
reconnected), some may have been switched off one by one to keep hidden what you
had hidden. Show those with their own switches.
Hidden items keep syncing, so their history is complete if you show them again.

### Upgrading from an earlier version

Earlier versions stored data in `app.db`. This version starts a new database
(`transactions.db`), so create your account and add your connections again.
The old file can be deleted.

---

## 🎭 Demo

Live demo: (link)

<p align="center">
  <img src="docs/screenshots/dashboard-desktop.png" alt="The transaction feed with sample data, on desktop" width="62%">
  <img src="docs/screenshots/dashboard-mobile.png" alt="The transaction feed with sample data, on a phone" width="26%">
</p>

<p align="center">
  <img src="docs/screenshots/settings-desktop.png" alt="Settings page in demo mode, showing preferences and the Demo Bank connection" width="62%">
</p>

With `DEMO_MODE=true` the app becomes a public demo. Visitors land straight on
a dashboard full of sample data, without signing in:

- Each visitor gets their own sandbox: a throwaway account with a **Demo Bank**
  connection (a chequing and a savings account, and a credit card) holding about
  three months of generated Canadian transactions. Changes in one sandbox don't
  affect anyone else's.
- Sandboxes are deleted 24 hours after they are created. **Reset demo** in
  Settings deletes yours straight away, and the next page view starts a new one.
- Signing in and registering are turned off. Only sample data can be connected,
  and the app makes no outbound requests at all, so no real bank is ever
  contacted.
- Abuse limits: each client IP can start 10 sandboxes an hour, and everyone
  together 120 every ten minutes (beyond that the demo answers "busy"). Each
  sandbox can have up to 3 connections and add at most 10 an hour, and at most
  500 sandboxes exist at once; the oldest are deleted to make room. Request
  bodies over 16 KB are refused.
- The demo needs cookies. A client without them (such as `curl -L` or a link
  preview) starts one sandbox and is then asked to enable cookies, rather than
  starting a new one on every redirect. `/robots.txt` asks crawlers to stay
  away.
- `SECRET_KEY` is optional. Without it a random key is generated on every
  start, which resets everyone's sandbox session.
- Demo mode refuses to start over a database that holds anything but
  sandboxes, so give it a database of its own.

Run it locally:

```bash
DEMO_MODE=true uv run web
# or, with Docker:
docker run --rm -e DEMO_MODE=true -p 127.0.0.1:8000:8000 sufyanmotala/transactions-web
```

To host it, use [`docker-compose.demo.yml`](docker-compose.demo.yml). It keeps
the database on a `tmpfs`, so nothing outlives the container, and turns off
background sync, since sandboxes only live a day. It is set up for a
Cloudflare Tunnel: the app publishes no ports and shares a Docker network with
the cloudflared container, which reaches it at `http://transactions-demo:8000`.
`TRUSTED_PROXIES` is set to cloudflared's fixed address on that network (the
file shows how to give it one), so each visitor's own IP counts towards the
limits; trust only that address, never the whole Docker subnet. With
`SECURE_COOKIES` on, the session cookie is only sent over HTTPS. For a public
demo, also add Cloudflare rate limiting rules in front of it.

---

## 🖥️ CLI (`transactions-cli`)

The CLI talks to the provider directly and keeps nothing but the credentials,
which are encrypted with a key stored in your system keyring.

The package is `transactions-cli`; the command it installs is `finance`, run
from the repository with `uv run finance` (there is no `transactions-cli`
command).

```bash
uv run finance setup --token <SETUP_TOKEN>   # connect (replaces any existing connection)
uv run finance accounts                      # balances
uv run finance view --days 30                # recent transactions, newest first
```

| Command | Options |
| --- | --- |
| `setup [PROVIDER]` | `--token`, `-t` *(required)*: one-time setup token. `PROVIDER` defaults to `simplefin`; `demo` gives sample data, and its token is any word: the same word gives the same data, except that an empty token or `random` gives random data each time. |
| `accounts` | `--json`: print JSON instead of a table. |
| `view` | `--days`, `-d` (default `30`): days of history, at most 36500. `--json`: print JSON instead of a table. |

The `view` table shows each amount with its currency, and dates in your system
time zone (`TZ` overrides it).
JSON output keeps amounts exact as strings and dates in ISO 8601, in UTC.
`accounts --json` prints an object with `connections`, `accounts` and `issues`;
`view --json` prints one with `transactions` and `issues`. Each transaction has
the `currency` of its account (`null` if the account is unknown); don't add up
amounts across currencies. Warnings from the provider are printed to stderr, so
JSON can be piped straight into `jq`.

Exit codes: `0` on success; `1` when the command fails (nothing configured,
unreadable config or key, unknown provider, or a provider error), with the reason
on stderr; `2` for invalid usage, such as a missing `--token` or a negative
`--days`. `accounts` and `view` fetch live from the provider each time, so they
need network access, except with the `demo` provider.

### Machines without a keyring

On servers and in cron jobs, where there is no system keyring, provide the
encryption key through an environment variable instead (at least 32 characters;
it takes precedence over the keyring):

```bash
export TRANSACTIONS_CLI_KEY=$(openssl rand -hex 32)   # store this securely; it must stay the same
uv run finance setup --token <SETUP_TOKEN>
```

Keep it set for every later command too, or the stored credentials can't be
decrypted. The configuration (the provider name and the encrypted credentials) is
stored in `$XDG_CONFIG_HOME/transactions-cli/config.json` (default
`~/.config/transactions-cli/config.json`), readable only by you.

---

## 🛠️ Development

Install [uv](https://docs.astral.sh/uv/getting-started/installation/), then:

```bash
uv sync                                   # install all packages and dev tools
SECRET_KEY=$(openssl rand -hex 32) uv run web   # http://127.0.0.1:8000, reloads on changes
```

`uv run web` listens on `HOST` (default `127.0.0.1`) and `PORT` (default `8000`).

Locally the database is stored in your user data directory
(`~/.local/share/transactions-web` by default).

### Checks

These run in CI on pull requests, pushes to `main` and manual runs:

```bash
uv run ruff check .          # lint
uv run ruff format --check . # formatting (fix with: uv run ruff format .)
uv run pyright               # type-check
uv run pytest                # test
```

Two opt-in test suites are left out of `uv run pytest`:

- **Browser tests** drive the web app in Chromium. Install it once with
  `uv run playwright install chromium`, then run `uv run pytest -m e2e`. CI runs
  them at the same times as the checks above. They include axe-core accessibility
  scans of every page (failing on serious or critical WCAG 2.1 A/AA issues)
  and keyboard-only checks.
- **Live tests** check the SimpleFIN provider against SimpleFIN Bridge's public
  demo: `uv run pytest -m live`. Most of them need `SIMPLEFIN_DEMO_ACCESS_URL`
  and are skipped without it. To get one, copy the demo setup token from the
  [developer guide](https://beta-bridge.simplefin.org/info/developers) and claim
  it as shown there (`curl -X POST` to the Base64-decoded token); a token can be
  claimed only once, but the access URL it returns can be reused. Keep it out of
  logs and commits, since it contains a password. The
  [live workflow](.github/workflows/live.yml) runs them nightly and on demand,
  reading the access URL from the repository secret of the same name. The suite
  makes one accounts request per run; SimpleFIN Bridge allows about 24 a day.

CI also builds the Docker image and smoke-tests the running container before
anything is published: the health check, the non-root user, migrations, data
surviving a restart, demo mode, and page loads in Chromium. To run the same
checks locally (needs Docker and the Chromium install above):

```bash
docker build -t transactions-web:smoke .
scripts/smoke-image.sh transactions-web:smoke
```

It uses port 8000 and a `transactions-smoke` container and volume, which it
removes afterwards.

### Changing the database schema

Edit the models in `apps/transactions-web/src/transactions_web/models.py`, then
generate a migration and review it before committing:

```bash
uv run alembic -c apps/transactions-web/alembic.ini revision --autogenerate -m "Describe the change"
```

The app applies new migrations on startup.

### Backup and restore

Everything the web app stores is in one SQLite database plus your `SECRET_KEY`.
Back up both. In Docker the database is `/data/transactions-web/transactions.db`
in the `transaction_data` volume (the image sets `XDG_DATA_HOME=/data`); outside
Docker it is `transactions.db` in `$XDG_DATA_HOME/transactions-web`, or wherever
`DATABASE_URL` points.

The database runs in WAL mode with foreign keys enforced, a `busy_timeout` of 30
seconds and the default for `synchronous` (`FULL`). In WAL mode, recent commits
live in `transactions.db-wal` until a checkpoint, so **never copy a running
app's `transactions.db` with plain `cp`, `docker cp` or a volume snapshot**: you
get a file that is missing recent writes, or a torn one. Take an online backup
instead, which is consistent while the app keeps running, with the bundled
`transactions-web-backup` command:

```bash
docker compose exec web transactions-web-backup /data/transactions-web/backup.db
docker compose cp web:/data/transactions-web/backup.db ./transactions-backup.db
docker compose exec web rm /data/transactions-web/backup.db
```

(Replace `web` with your compose service name. Outside Docker, run
`uv run transactions-web-backup transactions-backup.db`, or
`python -m transactions_web.backup <file>`.) The command finds the database the
same way the app does, from `DATABASE_URL` or `XDG_DATA_HOME`, and doesn't need
`SECRET_KEY`. It uses SQLite's online backup API, writes the copy to a temporary
file beside the destination, runs `PRAGMA integrity_check` on it and only then
moves it into place, as a single self-contained file (not in WAL mode). It
refuses to overwrite an existing file unless you pass `--force`, refuses to
write over the database itself, and supports only SQLite. It exits with 0 on
success, 1 if the backup failed (database missing, SQLite error, failed
integrity check; nothing is written) and 2 for invalid usage (bad arguments, a
non-SQLite `DATABASE_URL`, an existing destination without `--force`).

`sqlite3 transactions.db ".backup backup.db"` or `VACUUM INTO 'backup.db'` do
the same where the `sqlite3` tool is available. If you must copy files, stop the
app first (`docker compose stop`) and copy `transactions.db` together with any
`-wal` and `-shm` files beside it. The restore below takes a single file, and
`transactions.db` alone may lack the commits still in `-wal`, so first make one
file of them: with the copies together under their original names, run
`sqlite3 transactions.db ".backup transactions-backup.db"`, or
`DATABASE_URL=sqlite:////path/to/transactions.db uv run transactions-web-backup transactions-backup.db`.

**The secret key is part of the backup.** Provider credentials are encrypted
in the database with a key derived from `SECRET_KEY`, and sessions are signed
with it. A database backup without the same `SECRET_KEY` restores your
transactions but not your connections: every one has to be added again. Store
`.env` (or at least `SECRET_KEY`) in a password manager, separate from the
database backup, since together they expose your bank credentials.

To restore:

1. Stop the app: `docker compose stop`.
2. Put the same `SECRET_KEY` in `.env`.
3. Replace the database with the backup, and delete any stale
   `transactions.db-wal` and `transactions.db-shm` beside it. For example, with
   a temporary container, which also works on a new server where the app has never run:

   ```bash
   docker compose run --rm --no-deps -T --entrypoint sh web -c '
     mkdir -p /data/transactions-web && cd /data/transactions-web || exit 1
     rm -f restore.tmp* && cat > restore.tmp && test -s restore.tmp &&
     python -c "import sqlite3, sys; query = sqlite3.connect(\"restore.tmp\").execute; sys.exit(
       not {\"alembic_version\", \"users\", \"links\", \"connections\", \"accounts\", \"transactions\"}
         <= {name for kind, name in query(\"SELECT type, name FROM sqlite_master\") if kind == \"table\"}
         and \"This is not a backup of the transactions database.\"
       or query(\"PRAGMA integrity_check\").fetchone()[0] != \"ok\" and \"The backup is damaged.\"
     )" &&
     rm -f transactions.db-* && mv restore.tmp transactions.db ||
     { rm -f restore.tmp*; echo "Nothing was restored." >&2; exit 1; }
   ' < transactions-backup.db
   ```

   The backup is readable only by you, and the container's user may be a different
   one, so your shell passes it in. If the backup is missing, damaged or not a
   database of this app, the command fails and leaves the current database as it was.
4. Start the app: `docker compose up -d`. Migrations run on startup, so a backup
   from an older version is upgraded; a backup from a newer version is not
   supported.

A migration that fails is rolled back as a whole, so the database stays at its
previous schema. Downgrading is not supported: restore a backup taken before the
upgrade instead.

### Adding a provider

1. Create a module under `packages/transactions-core/src/transactions_core/providers/`
   with a subclass of `Provider` that sets `name`, `display_name` and `description`
   (and `sample_data = True` only if it generates data rather than connecting to a
   real provider), and implements:
   - `async classmethod connect(setup_token, client)`: exchange a setup token for
     credentials, using the caller's `httpx.AsyncClient`
   - `async fetch(start, end=None)`: return a `FetchResult` for `[start, end)`;
     `end` defaults to now. Raise a `ProviderError` subclass only when nothing
     usable could be fetched, and report partial failures as `FetchResult.issues`
2. Before requesting any URL that comes from a setup token or from the provider's
   server, await `transactions_core.network.ensure_public_url`. It rejects URLs
   that aren't HTTPS or whose host resolves to a loopback, private, link-local or
   otherwise non-public address, so a token can't plainly make the server request
   its own network. Build every `httpx.AsyncClient` used for provider requests on
   `transactions_core.network.create_provider_transport()`, which connects only to
   the addresses it checked, so DNS rebinding can't get past `ensure_public_url`.
3. Follow the provider's specification fully. Map fields to the neutral models in
   `transactions_core.models`, and keep anything without an equivalent in `extra`.
4. Register the class in `providers/registry.py`.
5. Add the web app's connect form at
   `apps/transactions-web/src/transactions_web/templates/connect/<name>.html`.
   It walks the user through the provider's setup and ends by posting the setup
   token to `/connect/<name>`. For a widget-based provider such as Plaid, the
   form runs the widget and posts the token it returns.
6. Add tests with recorded responses, as in `packages/transactions-core/tests`.
7. Add a `ProviderAdapter` for it to `ADAPTERS` in
   `packages/transactions-core/tests/test_provider_contract.py`: a setup token, a
   fetch window and recorded responses (none for a sample-data provider),
   including responses whose text holds lone UTF-16 surrogates. The
   conformance suite in `tests/provider_contract.py` runs against every
   registered provider and fails for one without an adapter. It checks the class
   attributes, that `connect` refuses bad tokens without leaking them, that
   fetched records reference each other and use `Decimal` and UTC datetimes,
   that the window is respected, that ids are stable across fetches, that
   provider-specific fields reach `extra`, that partial failures become issues,
   that every string is valid UTF-8 text, and that sample-data providers make no
   requests.

The provider then appears in the web app's **Add Connection** list and in the CLI.
Sample-data providers are listed in the web app only in demo mode, and only
they are.
