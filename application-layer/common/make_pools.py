# Code written by Anthropic Claude, direction by Avhi Biswas (2026).
"""make_pools.py — writes the payloads the LiDAR Transfer and Message Log clients send.

Random bytes at a fixed size, into apps/lidar/data/ and apps/message_log/data/. The server only rebuilds and counts
them, so the content does not matter, but the size does (it sets how many chunks each payload is). Counts and sizes
are in config.py (LIDAR_POOL_FILES / LIDAR_PAYLOAD_BYTES, MESSAGE_POOL_FILES / MESSAGE_PAYLOAD_BYTES). The seed is
fixed, so running this again writes the same files.

    python3 common/make_pools.py
"""
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))   # app_layer/
import config  # noqa: E402

POOLS = [("lidar", config.LIDAR_POOL, config.LIDAR_POOL_FILES, config.LIDAR_PAYLOAD_BYTES),
         ("message", config.MESSAGE_POOL, config.MESSAGE_POOL_FILES, config.MESSAGE_PAYLOAD_BYTES)]

rng = random.Random(20261027)
for name, folder, files, size in POOLS:
    os.makedirs(folder, exist_ok=True)
    for old in os.listdir(folder):             # a changed count must not leave stale files behind
        if old.endswith(".bin"):
            os.remove(os.path.join(folder, old))
    for i in range(files):
        with open(os.path.join(folder, "%s_%04d.bin" % (name, i)), "wb") as f:
            f.write(bytes(rng.getrandbits(8) for _ in range(size)) if not hasattr(rng, "randbytes") else rng.randbytes(size))
    print("%s: %d files x %d B -> %s" % (name, files, size, folder))
