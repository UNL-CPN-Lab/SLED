# Code written by Anthropic Claude, direction by Avhi Biswas (2026).
"""LiDAR Transfer (eMBB-LD) client (UE): sends the scans in data/ to the server at LIDAR_RATE_MBPS on the LIDAR_TUNNEL slice,
and times each echo. The sending, pacing and echo timing are in common/payload_stream.py; this file only picks the
lidar settings from config.py. Writes rm_lidar.json / rm_lidar.csv in OUT_DIR. Takes no arguments.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))   # app_layer/
import config                              # noqa: E402
from common import payload_stream          # noqa: E402

if __name__ == "__main__":
    config.apply_cpu_settings(config.NICE_LIDAR)          # keep off the radio's cores
    sys.exit(payload_stream.run_client(
        tag="lidar", pool_dir=config.LIDAR_POOL, host=config.CORE, port=config.LIDAR_PORT,
        device=config.LIDAR_TUNNEL, rate_mbps=config.LIDAR_RATE_MBPS, duration_s=config.DURATION_S,
        echo=config.LIDAR_ECHO, drain_s=config.PAYLOAD_DRAIN_S))
