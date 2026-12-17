#!/usr/bin/env bash
# Smoke-tests a built transactions-web image the way the compose files run it.
#
#   scripts/smoke-image.sh IMAGE
#
# Needs docker and uv (`uv sync` done, and `uv run playwright install --only-shell
# chromium` for the browser checks). CI runs it in the `image` job; it works locally
# too after `docker build -t transactions-web:smoke .`. The HTTP and browser checks
# themselves are in scripts/smoke_image.py.
#
# 1. Normal mode, hardened as in docker-compose.yml (read-only root, tmpfs /tmp, no
#    capabilities, no-new-privileges) with a fresh named volume on /data:
#    - the image's own HEALTHCHECK reports healthy
#    - it runs as the non-root `app` user (uid 1000), not root
#    - pages, static files and sign-up work, and migrations created the SQLite
#      database in the volume
#    - a new container on the same volume keeps the user (data survives a restart),
#      and a plain `docker restart` does too
#    - a real browser signs up and loads the dashboard without console errors
# 2. DEMO_MODE=true as in docker-compose.demo.yml (tmpfs /data, no SECRET_KEY):
#    - healthy, and a visitor gets a sandbox dashboard with sample data, also in a browser
set -euo pipefail

image=${1:?usage: $0 IMAGE}
name=transactions-smoke
volume=transactions-smoke-data
port=8000
url="http://127.0.0.1:$port"
db=/data/transactions-web/transactions.db
# A fixed key, as in a real .env: the restarted container must read the same data.
secret_key=$(openssl rand -hex 32)

smoke() { uv run --frozen python scripts/smoke_image.py "$@"; }

cleanup() {
    docker rm -f "$name" >/dev/null 2>&1 || true
    docker volume rm -f "$volume" >/dev/null 2>&1 || true
}

# On failure, show what the container said before it is removed.
on_exit() {
    local status=$?
    if [ "$status" -ne 0 ] && docker container inspect "$name" >/dev/null 2>&1; then
        echo "--- container state and logs ($name) ---"
        docker inspect --format '{{json .State}}' "$name" || true
        docker logs "$name" || true
    fi
    cleanup
    exit "$status"
}
trap on_exit EXIT

# Hardening from both compose files. The health check runs every 2 seconds instead of
# 30 so the job doesn't wait; its command is still the image's own.
run() {
    docker run --detach --name "$name" --publish "127.0.0.1:$port:8000" \
        --read-only --tmpfs /tmp --cap-drop ALL --security-opt no-new-privileges:true \
        --health-interval 2s \
        "$@" "$image" >/dev/null
}

wait_healthy() {
    local status
    for _ in $(seq 60); do
        status=$(docker inspect --format '{{.State.Health.Status}}' "$name")
        case $status in
            healthy) echo "  ok: HEALTHCHECK reports healthy"; return 0 ;;
            unhealthy) echo "  FAILED: HEALTHCHECK reports unhealthy" >&2; return 1 ;;
        esac
        if [ "$(docker inspect --format '{{.State.Running}}' "$name")" != true ]; then
            echo "  FAILED: container exited" >&2
            return 1
        fi
        sleep 2
    done
    echo "  FAILED: not healthy after 120s (last status: $status)" >&2
    return 1
}

run_normal() {
    run --env SECRET_KEY="$secret_key" --env TZ=America/Toronto --volume "$volume:/data"
    wait_healthy
}

cleanup

echo "== normal mode =="
run_normal

uid=$(docker exec "$name" id -u)
if [ "$uid" = 0 ]; then
    echo "  FAILED: the app runs as root" >&2
    exit 1
fi
echo "  ok: runs as uid $uid ($(docker exec "$name" id -un)), not root"

smoke register "$url" smoke-user

# Migrations ran at startup: the database file is in the volume, at the current revision.
# (Checked for first: connecting would create an empty file.)
docker exec "$name" python -c "
import os, sqlite3
assert os.path.getsize('$db') > 0, 'empty database'
rev = sqlite3.connect('$db').execute('select version_num from alembic_version').fetchone()
assert rev, 'no alembic revision'
print('  ok: $db exists at migration', rev[0])
"

echo "== normal mode: new container on the same volume =="
docker rm -f "$name" >/dev/null
run_normal
smoke login "$url" smoke-user

echo "== normal mode: docker restart =="
docker restart "$name" >/dev/null
wait_healthy
smoke login "$url" smoke-user

smoke browser "$url" normal

echo "== demo mode =="
cleanup
run --env DEMO_MODE=true --env SYNC_INTERVAL_MINUTES=0 --env TZ=America/Toronto \
    --tmpfs /data:uid=1000,gid=1000,mode=0700,size=256m
wait_healthy
smoke demo "$url"
smoke browser "$url" demo

echo "== image smoke test passed =="
