# Code written by Anthropic Claude (Claude Code), direction by Avhi Biswas (2026).
"""config_iq.py: every setting of the IQ data slice (SD5), in one place.

The over-the-air values live HERE, on purpose. app_layer/config.py holds rfsim values today (DECISIONS.md D27),
so this package never imports it: nothing here reads the shared CORE.

Keep a copy with every run, like app_layer/config.py. Standard library only, Python 3.7+: the UE-host sender
imports this file.

Sources: PHASE1_PLAN.md section 2 (slice table), DECISIONS.md D10-D12, GATE0_UE_HOST.md (cores, paths),
IQSNAP_SPEC_v1.0.md rev 3 (ring, reader protocol, transport, server).
"""
import os

HERE = os.path.dirname(os.path.abspath(__file__))     # .../app_layer/apps/iq_streaming
import sys                                            # noqa: E402
sys.path[:0] = [os.path.join(HERE, "..", "..", "common"), HERE]   # app_layer/common here; next to this file on NERSC
import site_env                                       # noqa: E402  (site.env: accounts and site paths)

# ─────────────────────────────────────────────────────────────────────────
# MASTER SWITCH
# ─────────────────────────────────────────────────────────────────────────
IQ_ENABLED = False          # the shared hooks (six_slice 20_app_hooks.diff) start the IQ server and
                            # sender only when this is True. The scripts in this package run regardless.

DURATION_S = 120            # CLAUDE.md rule 1: 120 s runs, always.

# ─────────────────────────────────────────────────────────────────────────
# THE SLICE (PHASE1_PLAN.md section 2)
# ─────────────────────────────────────────────────────────────────────────
IQ_SST = 1
IQ_SD = 0x000005
IQ_DNN = "srsapn5"
IQ_PDU_SESSION_ID = 5
IQ_TUNNEL = "oaitun_ue1p5"   # tuntap names non-default PDU session N "oaitun_ue1pN"
IQ_UE_SUBNET = "10.49.0.0/16"
IQ_UPF = "upf-s5"
IQ_UPF_IP = "10.55.0.15"

# ─────────────────────────────────────────────────────────────────────────
# SERVER SIDE (workstation, inside the 5G core's network namespace)
# ─────────────────────────────────────────────────────────────────────────
SERVER_HOST = "10.55.0.10"   # the core's address on the OTA config4 rig (open5gs-5gc, compose.yaml:43)
SERVER_PORT = 9520           # TCP; unused by any other app (PHASE1_PLAN.md section 2)
SERVER_BIND = "10.55.0.10"   # the server binds this inside the core netns
CORE_CONTAINER = "open5gs-5gc"        # configs/config4-n46-5500/compose.yaml:23
SERVER_CONTAINER = "iq-server"        # run_iq_server.sh starts the server under this name
SERVER_IMAGE = "uhd:4.8"              # already on the workstation, has numpy 1.26 (python:3.11-slim has none) for the
                                      # signal reports; the server itself is standard library only and runs without it

# Signal report: computed by the server for every recording and sent back down the IQ slice (signal_report.py)
SIGNAL_REPORTS = True        # the sender asks for reports in its hello; the server answers only if it can (numpy)
CLIP_LEVEL = 0.99            # an I or Q value at or above this share of oai:full_scale counts as clipped
CLIP_WARN_FRACTION = 1e-4    # report "clipping": true above this share of clipped values (the sender logs it)
OCC_THRESHOLD_DB = 10.0      # a (PRB, symbol) cell is "in use" when it is this far above the noise floor
GUARD_EDGE_BINS = 24         # noise floor from the guard bins at least this far from the band edges
# Where the report is computed. "nersc": the edge forwards each recording to the worker on Perlmutter
# (hpc/iq_nersc.py in hpc/iq_nersc_job.slurm), which stores it on $PSCRATCH and computes the report; the edge
# relays it down the slice. "edge": computed here, in ~3 ms. The ack to the UE never waits for either.
REPORT_SITE = "nersc"
REPORT_FALLBACK_EDGE = True  # NERSC unreachable or its queue full: compute at the edge, marked "computed_at": "edge"
NERSC_BACKEND = "tcp://10.55.0.1:9530"   # the ssh tunnel on the workstation host (10.55.0.1 = the host, seen from
                                         # the core netns); hpc/iq_nersc_up.sh opens it
NERSC_REMOTE_PORT = 9531     # the worker's port on the Perlmutter node
NERSC_CONNECTIONS = 2        # parallel links (each carries one recording at a time: ~1 round trip of ~60 ms + upload)
NERSC_TIMEOUT_S = 5.0
NERSC_QUEUE_MAX = 16         # recordings waiting for NERSC; above this, the fallback
NERSC_RETRY_S = 10.0         # after a failed link, use the fallback this long before trying NERSC again
NERSC_ROOT = site_env.get("NERSC_PROJECT_DIR") + "/iq_slice"   # NERSC storage: <root>/sigmf/YYYYMMDD/ (scratch is purged after
                                                 # 8 weeks unused: copy to CFS what must be kept)
NERSC_MAX_BYTES = 200 * 1024 ** 3                # oldest files deleted above this
NERSC_ACCOUNT = site_env.get("NERSC_ACCOUNT")   # every Perlmutter job uses this account (site.env)
NERSC_CODE_DIR = "iq_slice"  # code on NERSC, relative to $HOME (hpc/iq_nersc_up.sh copies it)
DBM_AT_0DBFS_0DB_GAIN = None # calibration: dBm at the antenna port for 0 dBFS at 0 dB RX gain. None = not calibrated
                             # (input_power_dbm stays null; input_power_rel_db = dBFS - gain is always given)

IQ_RUNTIME_ROOT = "/home/user/iq_runtime"   # outside the repo (D12)
SIGMF_SUBDIR = "sigmf"                              # SigMF pairs go to <root>/sigmf/YYYYMMDD/ (UTC)
RETENTION_MAX_PAIRS = 600                           # D12: max_files 600 (~110 MB at 184,320 B each)
RETENTION_MAX_BYTES = 2 * 1024 ** 3                 # spec 14: and at most 2 GiB
MIN_FREE_BYTES = 2 * 1024 ** 3                      # spec 14: below 2 GiB free, drop and ack code 3

# ─────────────────────────────────────────────────────────────────────────
# UE HOST (UE_USER@UE_HOST in site.env)
# ─────────────────────────────────────────────────────────────────────────
UE_CONTAINER = "ue"                                 # the softmodem container (compose-ue-iq.yaml)
RING_DIR = "/dev/shm/iqsnap/" + UE_CONTAINER       # host side of the /iqsnap bind mount (spec D-18)
RING_PATH = RING_DIR + "/iqsnap.ring"

# Cores. The softmodem owns 0-7 and the load generators 8-13 (CLAUDE.md rule 5). The sender goes on the
# free E-cores 14-19 (GATE0_UE_HOST.md "Cores"), never on 0-13. This replaces the spec's 13.1 choice
# (GENERATOR_CORES 8-13), which predates Gate 0.
SENDER_CORES = [14, 15, 16, 17, 18, 19]
FORBIDDEN_CORES = list(range(0, 14))
NICE_IQ = 10

# SigMF on the UE: the sender writes every snapshot as a SigMF pair here first, then sends the same bytes.
# tmpfs (RAM): no SSD wear, nothing to clean up after a reboot. 120 pairs = the last 2 minutes, about 22 MB.
UE_SIGMF_DIR = "/dev/shm/iq_sigmf/" + UE_CONTAINER  # "" = build the SigMF meta and send it, but keep no files
UE_SIGMF_KEEP_PAIRS = 120                           # newest snapshots kept on the UE host; older ones deleted

# ─────────────────────────────────────────────────────────────────────────
# READER / SENDER PROTOCOL (spec 13, 14)
# ─────────────────────────────────────────────────────────────────────────
POLL_MS = 20                 # consume pass (5 for stress runs)
LIVENESS_S = 1.0             # heartbeat classification period
UP_HB_WINDOW_S = 2.0         # "UP" = hb_slots advanced within this window
QUEUE_MAX = 32               # bounded send queue (~6 MB); oldest dropped and counted when full
BACKOFF_MIN_S = 0.5          # reconnect backoff, re-resolving the tunnel address each time
BACKOFF_MAX_S = 8.0
HELLO_WAIT_S = 5.0           # wait for the server's resume answer before choosing the cursor
DRAIN_S = 15.0               # after the run, wait this long for outstanding acks
SEND_TIMEOUT_S = 30.0        # a send that blocks this long counts as a dead connection
CLOCK_WINDOW_S = 10.0        # lower-envelope window for the calibrated wall clock (spec 13.7)

# ─────────────────────────────────────────────────────────────────────────
# WHAT THE UE IS EXPECTED TO RUN (compose-ue-iq.yaml flags; spec 9, D10)
# ─────────────────────────────────────────────────────────────────────────
# Downlink-only capture, filling the IQ slice (decided 2026-10-07).
# TDD DDDDDSUUUU per 5 ms: slots 0-4 and 10-14 are downlink, 5/15 mixed, 6-9/16-19 uplink (the UE is transmitting
# there, so those samples are mostly noise). dur_ms 2 from start_slot 0 = slots 0-3, all downlink, recorded in EVERY
# 10 ms frame (400 downlink slots/s into the 8-entry ring, which overwrites itself every 80 ms).
# The sender runs latest-first (SENDER_ARGS below): whenever fewer than 2 recordings are unacked it sends the newest
# one and skips the older ones. So it sends as many as the slice can carry, always the freshest: at 40/50/10
# (camera 60 fps / IQ / URLLC) about 6 recordings = about 25 downlink slots/s, about 20 Mb/s on the air.
# Limits (spec step 3): dur_ms 1-10, the window may not cross the frame, period_ms a multiple of 10.
# The SigMF annotations label every slot DL/UL/MIX, so the files say what they hold.
IQSNAP_FLAGS = "--iqsnap.enable 1 --iqsnap.period_ms 10 --iqsnap.dur_ms 2 --iqsnap.start_slot 0 --iqsnap.frame_mod 1"
SENDER_ARGS = "--latest --inflight 2"       # run_iq_sender.sh adds these; extra arguments on its command line follow them
EXPECT_PERIOD_MS = 10
EXPECT_DUR_MS = 2
EXPECT_RING_BYTES = 3055616                 # 8 entries of 4 slots (iqsnap_layout.file_size_for); default was 1,581,056
EXPECT_SNAPSHOT_BYTES = 368640              # 4 slots x 23,040 samples x 4 B
EXPECT_RATE_MBIT_S = EXPECT_SNAPSHOT_BYTES * 8 / 1e6 * 1000.0 / EXPECT_PERIOD_MS   # recorded: 295 Mbit/s; sent: what the slice carries
