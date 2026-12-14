# Code written by Anthropic Claude, direction by Avhi Biswas (2026).
"""config.py — everything you might want to change, in one place.

No program here takes arguments. They all read this file. To change a run, edit here, not the command line.

Keep this file with your results: copy it into the run directory and you have an
exact record of what the run actually used. A command line buried in a shell
script cannot be audited after the fact.
"""
import os

HERE = os.path.dirname(os.path.abspath(__file__))   # this folder, wherever it is mounted or copied

# ─────────────────────────────────────────────────────────────────────────
# CHANGE THESE PER SESSION
# ─────────────────────────────────────────────────────────────────────────

APPS = ["video_analytics", "bulk_transfer", "telemetry"]
                          # Which apps client.sh and server.sh run together (folders in apps/).
                          # The three-slice set every campaign used. Add "lidar" and/or
                          # "message_log" for their slices (their tunnels are below).

DURATION_S = 120          # 120 is the standard. Shorter runs cannot be
                          # compared against the existing results.

CAMERA_PACE_US = 675      # Microseconds between chunks = how hard the camera
                          # pushes. THIS IS NOT A CONSTANT. Re-derive it each
                          # session: run capacity_ul.sh, take the camera
                          # slice's share of what it measured, and pace so the
                          # camera offers about 1.15x that.
                          #   too low  -> the slice never fills, you measure
                          #              the pacing instead of the slice
                          #   too high -> reassembly collapses and the numbers
                          #              stop meaning anything
                          # Capacity moves 20+ Mbit/s between sessions, so
                          # yesterday's value is usually wrong.

IPERF_REVERSE = False     # False = uplink (UE sends). True = downlink.

OUT_DIR = os.path.join(HERE, "results")    # Where the result files land: results/ next to
                                           # this file, wherever the clients run (inside the
                                           # UE container on rfsim, on the UE host over the air).
IMAGE_POOL = os.path.join(HERE, "apps", "video_analytics", "data")  # The JPEGs the camera sends: any folder of .jpg.
                                           # apps/video_analytics/data_640/ (1000 larger photos, 55-89 kB) is the
                                           # camera pool of the October NetworkSlicing runs.
LIDAR_RATE_MBPS = 7.5     # LiDAR Transfer offered rate (paper Table II, 7-slice run: 15 % share).
MESSAGE_RATE_MBPS = 5.0   # Message Log offered rate (paper Table II, 7-slice run: 10 % share).
                          # Like the camera, set these from the slice's share of the capacity
                          # measured that session.


# ─────────────────────────────────────────────────────────────────────────
# THE RIG — these change with the sensorslicer scenario, nothing else
# ─────────────────────────────────────────────────────────────────────────

# The scenario you brought up (the compose file) decides these two values. The
# core is always the .10 of the scenario's subnet and its container carries the
# project prefix:
#
#   compose file                        CORE           CORE_CONTAINER
#   rfsim-n46-106prb.yaml               10.78.0.10     sensorslicer-rfsim-n46-core
#   rfsim.yaml (n78)                    10.77.0.10     sensorslicer-rfsim-core
#   ota-b2xx-n78-24prb.yaml             10.55.0.10     sensorslicer-b2xx-core
#   ota-x300-n46-106prb-core-gnb.yaml   10.55.0.10     sensorslicer-x300-core

CORE = "10.78.0.10"       # All three servers live here, on different ports.
                          # The slice is chosen by which tunnel we send FROM,
                          # not by where we send TO.
CORE_CONTAINER = "sensorslicer-rfsim-n46-core"   # the 5G core's container. server.sh starts
                                                 # the two Python servers inside its network,
                                                 # and iperf3 runs in it directly (it is the
                                                 # only image with the binary).

# One slice per row: which tunnel it leaves by, which port it talks to.
CAMERA_TUNNEL = "oaitun_ue1"        # SD1
CAMERA_PORT = 9100

TELEMETRY_TUNNEL = "oaitun_ue1p3"   # SD3
TELEMETRY_PORT = 9000
TELEMETRY_SERVER_LOG = "/app/log/telemetry_server.log"   # server side: one CSV line
                                                          # per packet. /app/log is
                                                          # the container's mounted
                                                          # log directory.

IPERF_TUNNEL = "oaitun_ue1p2"       # SD8
IPERF_PORT = 5200
IPERF_SERVER_PORTS = [IPERF_PORT]   # server side: one iperf3 server per port, (re)started by
                                    # server.sh. Other iperf3 daemons in the core are left alone.

LIDAR_TUNNEL = "oaitun_ue1p4"       # SD4, as in the paper's 5- and 7-slice runs
LIDAR_PORT = 9200
LIDAR_SERVER_LOG = "/app/log/lidar_server.log"         # one CSV line per payload

MESSAGE_TUNNEL = "oaitun_ue1p5"     # SD5, as in the paper's 5- and 7-slice runs
MESSAGE_PORT = 9300
MESSAGE_SERVER_LOG = "/app/log/message_log_server.log"


# ─────────────────────────────────────────────────────────────────────────
# CPU PINNING — leave this alone unless the UE laptop changes
# ─────────────────────────────────────────────────────────────────────────

# The radio software owns cores 0-7 and must never share them. Load generators
# that were not pinned have crashed the UE. Each program pins itself to these
# cores on startup, so there is no taskset in the shell script.
GENERATOR_CORES = [8, 9, 10, 11, 12, 13]

# Lower number = more CPU priority. Telemetry outranks the camera because it is
# tiny and we measure its latency; the camera is bulk and can wait.
NICE_IPERF = 0
NICE_TELEMETRY = 5
NICE_CAMERA = 10
NICE_LIDAR = 10
NICE_MESSAGE = 10


# ─────────────────────────────────────────────────────────────────────────
# THINGS YOU RARELY TOUCH
# ─────────────────────────────────────────────────────────────────────────

TELEMETRY_RATE_HZ = 50
TELEMETRY_PAD_BYTES = 0           # pad every telemetry packet to this size; 0 = natural (~700 B)
TELEMETRY_CSV = ""                # per-packet log (seq, send time, size); "" = off
TELEMETRY_DRAIN_S = 2.0           # after the last send, how long to wait for the
                                  # last echoes before calling them lost. Real runs
                                  # have seen RTTs over 1 s under contention.
IPERF_CONGESTION = "cubic"
IPERF_PARALLEL = 1
CAMERA_WAIT_FOR_REPLIES = False   # False = fire and forget (the normal case)
CAMERA_RECEIVE_DOWNLINK = True    # reassemble the annotated images coming back
SERVER_REPLY_MODE = "annotated"   # what the camera server sends back per image:
                                  # "none", "summary" (21 bytes), or "annotated"
                                  # (the detected image, a real downlink load).
                                  # Read by the server AND the clients.
PROBE_TIMEOUT_S = 8.0            # per-slice wait for the probe's echo. An idle SD3 answers its first packet
                                  # in 0.2-3.3 s on rfsim-n46 (2026-10-28), so 3 s failed the probe there.

# LiDAR Transfer and Message Log (common/payload_stream.py). Each payload is random bytes:
# only the size matters, because the sender paces on bytes. common/make_pools.py writes them.
LIDAR_POOL = os.path.join(HERE, "apps", "lidar", "data")
LIDAR_POOL_FILES, LIDAR_PAYLOAD_BYTES = 200, 65000       # one LiDAR scan = 65,000 B = 47 chunks
LIDAR_ECHO = True                                        # server echoes each scan (a DL load, and an RTT)
MESSAGE_POOL = os.path.join(HERE, "apps", "message_log", "data")
MESSAGE_POOL_FILES, MESSAGE_PAYLOAD_BYTES = 200, 65000   # one batch of messages gathered by the robot
MESSAGE_ECHO = True
PAYLOAD_DRAIN_S = 3.0             # client: after the last send, wait this long for the last echoes
PAYLOAD_REPLY_PACE_US = 30        # server: microseconds between echo chunks
PAYLOAD_TIMEOUT_S = 12            # server: give up on a payload whose chunks stop arriving
PAYLOAD_SUMMARY_IDLE_S = 15       # server: silence that ends a run and prints its SUMMARY


# ─────────────────────────────────────────────────────────────────────────
# CAMERA SERVER — the container in the core; nothing here affects the UE
# ─────────────────────────────────────────────────────────────────────────

CAMERA_SERVER_TIER = "edge"       # WHERE INFERENCE RUNS. One of the names below.
                                  # Nothing else changes between tiers: same
                                  # radio, same slices, same metrics.

COMPUTE_TIERS = {
    # name      backend = how the camera server reaches the GPU     workers = images in flight
    "edge":  {"backend": "local",                "workers": 2},   # the GPU of the core machine (its CPU if none)
    "hcc":   {"backend": "tcp://10.55.0.1:9302", "workers": 8},   # Tesla V100, Holland Computing Center
    "nersc": {"backend": "tcp://10.55.0.1:9303", "workers": 8},   # A100, NERSC Perlmutter
    "none":  {"backend": "transfer-only",        "workers": 1},   # no decode, no inference: pure
                                                                  # delivery measurement, needs no GPU
}
# The two remote tiers are reached through an SSH tunnel from the workstation
# to a GPU node at each site (the tunnel scripts live with the remote inference
# server, outside this package). 10.55.0.1 is the docker host as seen from inside
# the core container on the over-the-air rigs (10.78.0.1 on rfsim-n46). The tunnel
# must be up before the server starts; if it drops mid-run the server counts
# remote_failures and says so - it never falls back to the edge quietly.
CAMERA_SERVER_MODEL = "yolo12n.pt"   # edge tier only; a file in the container's /app
                                     # (common/docker/Dockerfile puts it there). The remote
                                     # servers load their own.
CAMERA_SERVER_QUEUE_MAX = 512     # images allowed to wait for the GPU; beyond
                                  # this new images are dropped and counted as
                                  # gpu.queue_dropped_images (not as network loss)
CAMERA_SERVER_REPLY_QUALITY = 80  # JPEG quality of the annotated reply
CAMERA_SERVER_REPLY_PACE_US = 30  # microseconds between reply chunks
CAMERA_SERVER_IMAGE_TIMEOUT_S = 12    # give up on an image whose chunks stop arriving
CAMERA_SERVER_SUMMARY_IDLE_S = 15     # silence that ends a run and prints its SUMMARY
CAMERA_SERVER_LOG = "/app/log/udp_yolo_server.log"   # one line per image; the
                                                     # timing CSV lands next to it



# ─────────────────────────────────────────────────────────────────────────
# HPC SINKS — Bulk Transfer and LiDAR ending at a datacenter (not used in the paper)
# ─────────────────────────────────────────────────────────────────────────
# "edge" is what every paper run used: the traffic ends in the core. "hcc" / "nersc" carry it on, through the
# same kind of ssh tunnel the camera server's remote tiers use, to a server on an HPC node, so the delivered rate
# and delay are measured edge-to-datacenter. Bring the node side up first: apps/<app>/hpc/<app>_hpc_up.sh.
BULK_SERVER_TIER = "edge"     # "edge": iperf3 in the core. "hcc" / "nersc": a relay in the core passes the TCP
                              # stream on to iperf3 on the HPC node (apps/bulk_transfer/hpc/)
LIDAR_SERVER_TIER = "edge"    # "edge": rebuild, log, echo in the core. "hcc" / "nersc": the same, and each rebuilt
                              # scan is also sent to the sink on the HPC node (apps/lidar/hpc/); the echo to the
                              # UE does not wait for the sink, so the radio-side numbers stay comparable
HPC_SINKS = {
    # app               tier -> where the core reaches the app's HPC server: the ssh tunnel on the docker host
    #                   (10.55.0.1 on the over-the-air rigs, 10.78.0.1 on rfsim-n46, as for COMPUTE_TIERS)
    "bulk_transfer": {"hcc": "tcp://10.55.0.1:9320", "nersc": "tcp://10.55.0.1:9321"},
    "lidar":         {"hcc": "tcp://10.55.0.1:9322", "nersc": "tcp://10.55.0.1:9323"},
}
HPC_SINK_NODE_PORTS = {"bulk_transfer": 9324, "lidar": 9325}   # the port each server listens on, on the node
HPC_SINK_DIR = "sled_hpc"     # on the HPC site, relative to $HOME: <app>/ holds the job, its logs, server_node.txt
LIDAR_SINK_LOG = "/app/log/lidar_sink.log"   # one CSV line per scan the sink acknowledged
LIDAR_SINK_QUEUE = 256        # scans waiting to go to the sink; above this a scan is counted as dropped, not sent


def hpc_sink(app, tier):
    """(host, port) of the app's HPC server for this tier, or None for "edge". Unknown names raise."""
    if tier == "edge":
        return None
    try:
        url = HPC_SINKS[app][tier]
    except KeyError:
        raise ValueError("{} tier {!r}: use \"edge\" or one of {}".format(app, tier, sorted(HPC_SINKS.get(app, {}))))
    host, port = url[len("tcp://"):].rsplit(":", 1)
    return host, int(port)

def apply_cpu_settings(nice_level):
    """Pin this process to the generator cores and set its priority.

    Called by each program at startup so the shell script does not have to.
    """
    import os
    try:
        os.sched_setaffinity(0, set(GENERATOR_CORES))
    except (OSError, AttributeError):
        pass          # too few cores to pin on, e.g. a laptop under test
    try:
        os.nice(nice_level)
    except OSError:
        pass


def out(name):
    """A path inside OUT_DIR."""
    return os.path.join(OUT_DIR, name)
