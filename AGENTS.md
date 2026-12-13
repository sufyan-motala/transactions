# AGENTS.md

A minimalist, self-hosted transaction aggregator: it pulls accounts and
transactions from financial data providers and shows them in one feed. It is a
viewer, not a budgeting app.

Read `README.md` first. It covers the repository layout, configuration, how
syncing works, the checks, schema migrations and how to add a provider. This
file adds only what the README doesn't.

## Priorities

1. **The UI is settled.** Don't restyle, rearrange or add UI unless asked. When a
   feature needs UI, match the existing templates and keep it minimal.
2. **Focus on functionality and stability.** Correct data, reliable syncing,
   clear error handling and good test coverage matter more than new features.
3. **Keep it extensible for open banking.** The goal is Canada's
   Consumer-Driven Banking (FDX-based) once its standard is published, and later
   possibly widget-based providers like Plaid. Every change should keep
   that path open.

## Architecture rules

- **`transactions-core` is provider-neutral.** Apps depend only on
  `transactions_core.models` and the `Provider` interface, never on a specific
  provider's module or wire format. Nothing provider-specific belongs in
  `apps/`, apart from each provider's connect template.
- **Providers are added only through the registry** (`providers/registry.py`).
  No `if provider == "simplefin"` branches anywhere.
- **Follow each provider's specification fully**, including fields the web app
  doesn't use yet. Map them to the neutral models, and keep anything without an
  equivalent in `extra`. Keep the neutral models FDX-compatible.
- **A provider's `name` is persisted with its credentials.** Never change it.
- **Money is `Decimal`, and datetimes are timezone-aware UTC.** Never use floats
  for amounts. Convert to the user's `TZ` only for display and month grouping.
- **Credentials are encrypted at rest** with `transactions_core.security`. Never
  log them or show them in errors. A SimpleFIN access URL contains a password.
- **Page loads read only the local database.** Network calls to providers happen
  only in the background sync (`sync.py`), which respects the cooldown that
  protects provider rate limits.
- **A failed sync must not lose data.** The previous data stays visible and the
  error is shown on the Settings page. Partial failures are reported as
  `FetchResult.issues` rather than raised.
- **Demo mode stays isolated.** Everything `DEMO_MODE` changes lives in
  `apps/transactions-web/src/transactions_web/demo.py`, installed by `app.py`
  only when it is on; elsewhere, demo behaviour is at most a check of
  `settings.demo_mode` or of the `Provider.sample_data` capability, never of a
  provider's name. With demo mode off, none of it runs.
- **Demo mode never makes outbound requests.** Only `sample_data` providers can
  be connected there, and its HTTP client refuses every request. Never relax
  either, and keep sample-data providers off the network entirely.
- **Run a single process.** The app runs its own background sync, so don't add
  anything that assumes several workers.

## Decisions already made

Don't revisit these unless asked:

- Registration stays open (except in demo mode, which has no accounts).
- Tailwind and HTMX are loaded from a CDN, with no frontend build step.
- Schema changes go through Alembic migrations (see the README). Existing data
  from versions before the redesign is not migrated.

## Working in this repo

- Before finishing, run all four checks: `uv run ruff check .`,
  `uv run ruff format --check .`, `uv run pyright` and `uv run pytest`. CI runs
  the same ones. Fix formatting with `uv run ruff format .`.
- Add or update tests with every behaviour change. Provider tests use recorded
  responses through `respx` and never make real network calls.
- Tests must be deterministic. Don't make assertions that can pass or fail
  depending on random data, such as encrypted output.
- Update `README.md` when a change affects users, configuration or how to add a
  provider.
- Commit messages are prefixed with the package they touch
  (`transactions-web: …`, `transactions-core: …`, `transactions-cli: …`). Leave
  the prefix off when a change spans several packages. Keep the summary
  imperative and short, and explain the reason in the body.
