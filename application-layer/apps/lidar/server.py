# Code written by Anthropic Claude, direction by Avhi Biswas (2026).
"""LiDAR Transfer (eMBB-LD) server (core): rebuilds each payload from its chunks, logs it, and echoes it back down the same
slice when LIDAR_ECHO is on. The receiving and echo are in common/payload_stream.py; this file only picks the
lidar settings from config.py, and with LIDAR_SERVER_TIER "hcc" / "nersc" hands each scan to hpc/lidar_sink.py too.
Runs in the core container (server.sh). Takes no arguments.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))   # app_layer/
import config                              # noqa: E402
from common import payload_stream          # noqa: E402



def make_sink():
    """LIDAR_SERVER_TIER "hcc" / "nersc": also send each rebuilt scan to the sink on an HPC node (hpc/lidar_sink.py,
    not used in the paper). "edge": no sink, as in every paper run."""
    target = config.hpc_sink("lidar", config.LIDAR_SERVER_TIER)
    if target is None:
        return None
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "hpc"))
    import lidar_sink                      # noqa: E402
    print("lidar tier {}: scans also go to tcp://{}:{}".format(config.LIDAR_SERVER_TIER, *target), flush=True)
    return lidar_sink.Forwarder(target[0], target[1], config.LIDAR_SINK_LOG, config.LIDAR_SINK_QUEUE)


if __name__ == "__main__":
    sys.exit(payload_stream.run_server(
        tag="lidar", port=config.LIDAR_PORT, log_path=config.LIDAR_SERVER_LOG, echo=config.LIDAR_ECHO,
        reply_pace_us=config.PAYLOAD_REPLY_PACE_US, payload_timeout_s=config.PAYLOAD_TIMEOUT_S,
        summary_idle_s=config.PAYLOAD_SUMMARY_IDLE_S, sink=make_sink()))
