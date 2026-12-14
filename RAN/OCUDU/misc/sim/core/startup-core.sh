#!/bin/bash
# Open5GS 5GC startup, run INSIDE the open5gs-cp container.
# Mounted at /open5gs/core-config/startup.sh; the image entrypoint execs it.
#
# It does three things, in this order:
#   1. start the 5GC
#   2. wait for mongo, then SEED THE SUBSCRIBERS (idempotent, from git)
#   3. drop the readiness marker the compose healthcheck looks for
#
# *** WHY THE SEEDING LIVES HERE ***
# Subscriber records used to be a RUNTIME HAND-INSERT. They were silently lost
# every time this container was recreated, and NAS registration then failed with
# no obvious cause (docs/GOTCHAS.md #11). Seeding on every container start is
# what makes a plain `docker compose -f compose/<scenario>.yaml up` safe: a
# recreated core re-provisions itself from core/subscribers.json.
#
# The healthcheck is `pgrep open5gs-amfd AND test -f /tmp/core-ready`, so a
# service that `depends_on: {condition: service_healthy}` cannot start before
# the subscribers exist. Do not remove the marker without fixing the healthcheck.

CONFIG_FILE="${1:-/open5gs/open5gs-5gc.yml}"
SEED_SCRIPT="/open5gs/core-config/seed-subscribers.py"
READY_MARKER="/tmp/core-ready"

rm -f "$READY_MARKER"

echo "=== Starting Open5GS 5G Core ==="
echo "Config: $CONFIG_FILE"

# Start 5GC in background
/open5gs/build/tests/app/5gc -c "$CONFIG_FILE" &
PID_5GC=$!

echo "5GC started with PID $PID_5GC"

# Wait for MongoDB to be ready (up to 60 seconds)
echo "Waiting for MongoDB to be ready..."
for i in {1..60}; do
    if mongosh --quiet --eval "db.adminCommand('ping')" 127.0.0.1/open5gs 2>/dev/null; then
        echo "MongoDB is ready!"
        break
    fi
    sleep 1
done

# Let the image's own default provisioning (add_users.py, from subscriber_db.csv)
# finish before we upsert on top of it.
sleep 3

# --- Subscriber provisioning AS CODE ---------------------------------------
# Idempotent: every IMSI in core/subscribers.json is upserted, so re-running is
# always safe and the DB converges on what git says.
if [ -f "$SEED_SCRIPT" ]; then
    echo ""
    echo "=== Seeding subscribers from core/subscribers.json ==="
    for attempt in 1 2 3; do
        if python3 "$SEED_SCRIPT"; then
            echo "=== Subscriber seeding complete (attempt $attempt) ==="
            break
        fi
        echo "[startup-core] seed attempt $attempt failed; retrying in 5s"
        sleep 5
    done
else
    echo "[startup-core] WARNING: $SEED_SCRIPT not mounted — NO SUBSCRIBERS SEEDED."
    echo "[startup-core] NAS registration will fail. Check the compose bind mounts."
fi

# Legacy hand-insert script, kept only for compatibility with older bind mounts.
if [ -f /open5gs/core-config/add_user_slices.py ]; then
    echo "=== Running legacy add_user_slices.py ==="
    python3 /open5gs/core-config/add_user_slices.py || true
fi

# Start multiple iperf3 servers for simultaneous slice testing
echo ""
echo "=== Starting iperf3 servers ==="
for port in {5200..5210}; do
    iperf3 -s -p $port -D
    echo "iperf3 server started on port $port"
done

# Only NOW is the core actually usable. The healthcheck gates on this file.
touch "$READY_MARKER"

echo ""
echo "=== 5GC Running (subscribers seeded, marker $READY_MARKER dropped) ==="

# Keep container running by waiting for 5GC
if [ -n "$PID_5GC" ] && kill -0 "$PID_5GC" 2>/dev/null; then
    wait "$PID_5GC"
else
    # If 5GC already exited, just sleep forever
    tail -f /dev/null
fi
