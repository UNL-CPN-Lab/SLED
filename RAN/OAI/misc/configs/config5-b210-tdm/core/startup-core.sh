#!/bin/bash
# Open5GS 5GC startup script with subscriber provisioning and iperf servers

CONFIG_FILE="${1:-/open5gs/open5gs-5gc.yml}"
SUBSCRIBER_SCRIPT="/open5gs/core-config/add_user_slices.py"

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

# Wait a bit for default subscriber provisioning to complete
sleep 3

# Run our subscriber provisioning script
if [ -f "$SUBSCRIBER_SCRIPT" ]; then
    echo ""
    echo "=== Provisioning Subscribers with Network Slices ==="
    python3 "$SUBSCRIBER_SCRIPT" || true
    echo "=== Subscriber provisioning complete ==="
fi

# Start multiple iperf3 servers for simultaneous slice testing
echo ""
echo "=== Starting iperf3 servers ==="
for port in {5200..5210}; do
    iperf3 -s -p $port -D
    echo "iperf3 server started on port $port"
done

echo ""
echo "=== 5GC Running ==="

# Keep container running by waiting for 5GC
if [ -n "$PID_5GC" ] && kill -0 "$PID_5GC" 2>/dev/null; then
    wait "$PID_5GC"
else
    # If 5GC already exited, just sleep forever
    tail -f /dev/null
fi
