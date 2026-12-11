FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim

# Compile bytecode for faster startup; copy (not link) packages into the venv.
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /app

# --- Third-party dependencies (cached until uv.lock changes) ---
# uv needs every workspace member's manifest to validate the lockfile, but only
# the web app's dependencies are installed.
COPY pyproject.toml uv.lock ./
COPY packages/transactions-core/pyproject.toml packages/transactions-core/
COPY apps/transactions-web/pyproject.toml apps/transactions-web/
COPY apps/transactions-cli/pyproject.toml apps/transactions-cli/
RUN uv sync --frozen --no-dev --package transactions-web --no-install-workspace

# --- Application code ---
COPY packages/transactions-core packages/transactions-core
COPY apps/transactions-web apps/transactions-web
RUN uv sync --frozen --no-dev --package transactions-web --no-editable

# --- Runtime ---
RUN useradd --system --uid 1000 --no-create-home app \
    && mkdir -p /data \
    && chown app /data
USER app

ENV PATH="/app/.venv/bin:$PATH" \
    XDG_DATA_HOME=/data \
    PORT=8000
VOLUME /data
EXPOSE 8000

# One worker: the app runs its own background sync, which must not be duplicated.
# No proxy headers: the app reads X-Forwarded-For itself, only from TRUSTED_PROXIES.
CMD ["sh", "-c", "exec uvicorn transactions_web.main:app --host 0.0.0.0 --port \"$PORT\" --no-proxy-headers"]
