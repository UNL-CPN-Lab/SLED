# App layer — the paper's applications, one folder each

Code written by Anthropic Claude, direction by Avhi Biswas (2026).

Each application of the SLED paper (Table II) is a folder under `apps/` with its own client (runs on the UE, the
robot side), server (runs in the 5G core) and data source. Code every app uses is in `common/`; the compute tiers an
app can send work to (edge GPU, HCC, NERSC) are in `compute/`.

| app (paper) | folder | client (UE) | server (core) | data source | compute | state |
|---|---|---|---|---|---|---|
| Video Analytics (eMBB-VA) | `apps/video_analytics/` | `client.py`: chunked JPEGs over UDP | `server.py`: rebuild, detect, annotated reply | `data/`: any folder of JPEGs (not included in this release) | edge / HCC / NERSC / none | runs |
| Bulk Transfer (eMBB-BT) | `apps/bulk_transfer/` | `client.py`: greedy iperf3 TCP | `server.py`: iperf3 -s in the core, or `hpc/` relay to iperf3 on an HPC node | none (iperf3) | edge (core) / HCC / NERSC; the HPC tiers are not used in the paper | runs; HPC tiers built, tested on loopback, not run over the air |
| Telemetry (URLLC-RT) | `apps/telemetry/` | `client.py`: robot state at 50 Hz | `server.py`: echo with receive time | simulated robot sensors | — | runs |
| Continual Learning (eMBB-CL) | `apps/continual_learning/` | the Video Analytics client | Video Analytics server + `hpc/` labeller and online trainer | Video Analytics frames; teacher `models/best_weed.pt` | HCC (2 jobs x 2 V100) | runs (paper Table III) |
| IQ Streaming (eMBB-IQ) | `apps/iq_streaming/` | `client/iq_sender.py`: SigMF recordings over TCP | `server/iq_server.py` + `hpc/` signal reports | UE downlink IQ capture (`ue_image/` patch) | NERSC | runs (paper Table III) |
| LiDAR Transfer (eMBB-LD) | `apps/lidar/` | `client.py`: paced 65,000 B scans over UDP | `server.py`: rebuild, log, echo; can also send each scan to the `hpc/` sink | `data/` (`common/make_pools.py`) | edge (core) / HCC / NERSC; the HPC tiers are not used in the paper | runs; HPC tiers built, tested on loopback, not run over the air |
| Message Log (mMTC-MSG) | `apps/message_log/` | `client.py`: paced 65,000 B message batches | `server.py`: rebuild, log, echo | `data/` (`common/make_pools.py`) | — | runs |

Slices: Video Analytics SD1 (`oaitun_ue1`), Bulk Transfer SD8 (`oaitun_ue1p2`), Telemetry SD3 (`oaitun_ue1p3`),
LiDAR Transfer SD4 (`oaitun_ue1p4`), Message Log SD5 (`oaitun_ue1p5`).

`client.sh`, `server.sh` and `collect.sh` at the top run the apps listed in `APPS` (`config.py`) together. The default
is Video Analytics, Bulk Transfer and Telemetry, the three-slice set every campaign used; add `"lidar"` and
`"message_log"` for their slices (run `python3 common/make_pools.py` once for their data; on sensorslicer they need
the 5-slice overlay, below). Continual Learning and IQ Streaming have their own bring-up scripts
(their READMEs).

## Your site: site.env

Everything that belongs to a site or an account (HCC and NERSC user names, Slurm accounts, work and scratch paths,
the over-the-air UE host) lives in one file, not in the code:

    cp site.env.example site.env       # then fill it in; site.env is gitignored

Every Python config reads it through `common/site_env.py`, every shell script through `common/site_env.sh`; an
environment variable of the same name overrides the file. A key still in `<angle brackets>` is unset, and a script
that needs it stops and names it. Only the HPC tiers and apps (`compute/hpc/`, each app's `hpc/`, Continual Learning, IQ Streaming)
and the over-the-air harness (`paper_harness/`, `rig/`) need it: Video Analytics on the `edge` or
`none` tier, Bulk Transfer and LiDAR Transfer on the `edge` tier, Telemetry and Message Log run with no `site.env` at all. Remote jobs get
the keys they need copied next to their code by the bring-up scripts (`~/yolo_edge/site.env`, `<HCC_CL_ROOT>/code/
site.env`, `~/iq_slice/site.env`); the Bulk Transfer and LiDAR jobs need none.

## The flow

```
CORE (one machine, servers)                     UE (another machine, clients)
1  ./server.sh                                  2  ./client.sh
   telemetry/server.py :9000                       common/probe.py - one packet per slice; any FAIL -> stop
   video_analytics/server.py :9100                 then, together, each for DURATION_S:
   iperf3 -s           :5200                         video_analytics/client.py --oaitun_ue1   --> :9100
                                                     bulk_transfer/client.py   --oaitun_ue1p2 --> :5200
                                                     telemetry/client.py       --oaitun_ue1p3 --> :9000
3  per camera image: read jpeg -> cut into chunks -> send, pausing CAMERA_PACE_US per chunk
   server: rebuild -> queue -> detect (GPU) -> annotated reply back down the same slice
4  when DURATION_S is up: result files + SUMMARY line from every program
5  ./collect.sh  ->  runs/<time>/ with the results, the server logs, config.py and metrics/
```

## Layout

```
config.py            EVERY setting, one section per app. Edit this, run the scripts. Nothing takes flags.
site.env.example     your site's accounts and paths (HPC, UE host): copy to site.env (gitignored) and fill in
client.sh            on the UE: probe, then the clients together -> results/
server.sh            in the core: the servers as containers + iperf3 -> server_log/
collect.sh           one run -> runs/<time>/ (results + server logs + config.py), postprocessed
apps/<app>/          one folder per application (table above): client, server, data, README
  <app>/hpc/         what runs on the HPC node for that app, its Slurm jobs and bring-up, and a README. Video Analytics
                     (a copy of the YOLO server in compute/hpc/), Continual Learning, IQ Streaming, and Bulk Transfer
                     and LiDAR Transfer (ending at a datacenter; not used in the paper)
common/              code every app uses. Standard library only.
  protocol.py          every byte on the wire: headers, chunking, reassembly
  metrics.py           the counters and the SUMMARY shapes
  experiment_log.py    writes the result files and prints the SUMMARY line
  probe.py             is every server up, on every slice? exit 1 = do not run
  postprocess_metrics.py   a run folder -> metrics_per_app.csv, metrics_per_frame.csv
  site_env.py, site_env.sh   read site.env (Python / bash)
  payload_stream.py    the paced payload sender and receiving server that LiDAR and Message Log share
  make_pools.py        writes the LiDAR / Message Log payloads into their data/ folders (sizes in config.py)
  docker/Dockerfile    the one server image (Python packages + YOLO weights)
  selftest/test_contract.py   proves the Video Analytics server counts a known traffic pattern correctly
  selftest/test_payload_stream.py   LiDAR and Message Log end to end on loopback
compute/             where heavy work runs, shared by every app
  backends.py          the tiers: edge GPU (in process), HCC, NERSC, none
  hpc/                 HCC and NERSC: Slurm jobs, SSH tunnels, the remote inference server, probes
paper_harness/       the exact code the published campaigns ran (gateway, senders, UE launcher); see its README
rig/                 testbed staging: six_slice/ (gNB/core/UE configs for 3-6 slices), rfsim_pass.sh
results/, runs/      where client.sh writes and collect.sh gathers (both untracked)
```

`common/` is standard-library only on purpose: the clients run on the UE with
a stock `python3` (3.7 or newer), no venv, no torch.

## Run it with sensorslicer

This folder lives inside the sensorslicer repo, whose compose files bring up
the RAN. The application is the step after the link is verified.

**Once**, on the machine that runs the core, build the server image (downloads
torch and the YOLO weights; several minutes). It is the one thing in this repo
that is built rather than pulled:

    docker build -t app-layer-server app_layer/common/docker/

(`server.sh` also builds it the first time if it is missing.)

**Every run on rfsim** (everything on one host; the UE is a container, so the
clients run inside it, where the tunnels are). From the sensorslicer root:

    docker compose -f compose/rfsim-n46-106prb.yaml -f compose/app-layer.yaml up -d
    ./scripts/verify-attach.sh rfsim-n46                              # must say ATTACHED
    app_layer/server.sh                                               # the servers, in the core's network
    docker exec sensorslicer-rfsim-n46-nrue bash /app_layer/client.sh   # probe, then the clients for DURATION_S
    app_layer/server.sh stop
    app_layer/collect.sh                                              # -> app_layer/runs/<time>/metrics/

`compose/app-layer.yaml` only mounts this folder at `/app_layer` inside the UE
container, read-only, with `results/` writable. Nothing about the RAN changes.

**Over the air** on the X300 rig (core and gNB on host A, the UE on host B with
host networking): `server.sh` on host A; `client.sh` on host B directly, not
through docker exec, because there the tunnels are on the host itself. Then copy
host B's `results/` into host A's `app_layer/results/` and run `collect.sh` there.

**Which scenario:** `config.py` ships with the rfsim-n46 addresses. `CORE` and
`CORE_CONTAINER` are the two values that differ per scenario; the table is next
to them in `config.py`.

**Five slices (LiDAR Transfer and Message Log).** Add sensorslicer's 5-slice overlay, write the payloads once on
the host (the UE container sees this folder read-only), and add the two apps to `APPS` in `config.py`:

    python3 app_layer/common/make_pools.py                            # apps/lidar/data, apps/message_log/data
    # config.py: APPS = ["video_analytics", "bulk_transfer", "telemetry", "lidar", "message_log"]
    docker compose -f compose/rfsim-n46-106prb.yaml -f compose/rfsim-n46-5slice.yaml -f compose/app-layer.yaml up -d
    ./scripts/verify-attach.sh rfsim-n46                              # 5 tunnels must ping
    app_layer/server.sh
    docker exec sensorslicer-rfsim-n46-nrue bash /app_layer/client.sh
    app_layer/server.sh stop
    app_layer/collect.sh

The overlay adds `upf-s4`/`upf-s5` and gives the core, gNB and UE their 5-slice config copies; its header lists what
changes. The UE then holds five PDU sessions, one more than the OAI gNB's E1 bearer modification carries: the gNB can
abort (`numPDUSessionsMod < 4`) if a link problem forces a bearer modification. If the gNB container exits, restart
the stack. Without SD4/SD5 the probe stops the run (`oaitun_ue1p4 [NO ADDRESS]`).

What each step does:

- `server.sh` starts the server of every app in `APPS` (`video-analytics-server`, `telemetry-server`, ...) as containers inside
  the core container's network (`CORE_CONTAINER`), restarts `iperf3 -s` on port
  5200 inside the core, and waits until the camera server prints `UDP YOLO
  listening`. Server logs land in `server_log/`; a previous run's `server_log/`
  is moved aside with a timestamp, not deleted. With no GPU on the host the
  `edge` tier runs the model on the CPU, slower; tier `none` skips detection.
  An old `camera-server` container from the earlier layout, left in the same core's network, is removed (it would
  hold port 9100).
- `client.sh` runs the probe; if every slice in `APPS` answers (and the LiDAR / Message Log pools exist), it starts
  the clients together for `DURATION_S` seconds and waits. Results land in
  `results/` (owned by root when written from inside the container).
- `server.sh stop` saves what the servers printed into `server_log/` (the camera
  server's `SUMMARY` line is there) and stops them.
- `collect.sh` copies `results/`, `server_log/` and `config.py` into
  `runs/<time>/` and runs `postprocess_metrics.py` on it.

## Try it on one machine first

Everything can run on a laptop with no radio and no GPU. Edit `config.py`:

```python
DURATION_S = 10
CORE = "127.0.0.1"
CAMERA_TUNNEL = ""            # "" = the default route, i.e. no slice
TELEMETRY_TUNNEL = ""
IPERF_TUNNEL = ""
CAMERA_SERVER_TIER = "none"   # no decode, no inference: needs no GPU
CAMERA_SERVER_LOG = os.path.join(HERE, "results", "udp_yolo_server.log")
TELEMETRY_SERVER_LOG = os.path.join(HERE, "results", "telemetry_server.log")
```

(`results/` next to `config.py` and `apps/video_analytics/data/` are the defaults for `OUT_DIR`
and `IMAGE_POOL`, so those need no edit.)

then, with `iperf3` installed (`apt install iperf3`), in four terminals — no
Docker needed:

    iperf3 -s -p 5200
    python3 apps/video_analytics/server.py
    python3 apps/telemetry/server.py
    ./client.sh
    python3 common/postprocess_metrics.py results

The probe insists on all three servers answering; without the `iperf3 -s` it
stops before sending anything, which is the behaviour you want on the rig.

## config.py, in four groups

**Change these per session**

- `DURATION_S` — 120 is the standard; shorter runs cannot be compared with earlier ones.
- `CAMERA_PACE_US` — the pause between chunks, i.e. how hard the camera pushes.
  Fire-and-forget means the slice cannot push back, so this decides the offered
  rate. Aim at about 1.15x the slice's share of the link capacity *measured that
  day* — capacity moves with the radio, so yesterday's value is usually wrong.
  Too low and the slice never fills; far too high and reassembly collapses.
- `IPERF_REVERSE` — uplink (UE sends) or downlink.
- `OUT_DIR`, `IMAGE_POOL` — where results go, where the JPEGs are: `results/` and
  `apps/video_analytics/data/` by default (any folder of `.jpg` works).
- `APPS` — which apps `client.sh` and `server.sh` run together.
- `LIDAR_RATE_MBPS`, `MESSAGE_RATE_MBPS` — the LiDAR Transfer and Message Log offered rates; like the camera
  pace, set them from the slice's share of the capacity measured that day. Their payloads (`LIDAR_POOL_*`,
  `MESSAGE_POOL_*`, 65,000 B each) are random bytes written by `python3 common/make_pools.py` into the apps'
  `data/` folders (not in git): only the size matters.

**The rig** — `CORE` (the one server address) and `CORE_CONTAINER` follow the
sensorslicer scenario (table in `config.py`); the three tunnels and ports are the
same in every scenario.

**CPU pinning** — `GENERATOR_CORES` and the three `NICE_*` priorities. The radio
software owns cores 0-7 on the UE; the clients pin themselves to the others.

**Camera server** — `CAMERA_SERVER_TIER` picks where detection runs:

| tier | detection runs on | how the server reaches it |
|---|---|---|
| `edge` | the GPU of the core machine, or its CPU if there is none | in-process |
| `hcc` | a Tesla V100 at HCC | TCP through an SSH tunnel to port 9302 |
| `nersc` | an A100 at NERSC Perlmutter | TCP through an SSH tunnel to port 9303 |
| `none` | nowhere: a rebuilt image simply counts as delivered | — |

Nothing else changes between tiers: same radio, same slices, same metrics.
If a remote tier's tunnel drops mid-run the server counts `remote_failures`
and says so; it never falls back to the edge quietly.

`SERVER_REPLY_MODE` decides what the camera server sends back per image:
`none`, `summary` (21 bytes), or `annotated` (the picture with boxes drawn on
it — a real downlink load on the same slice). Both sides read it.

## What each program takes in and sends out

| program | takes in | sends | gets back | writes |
|---|---|---|---|---|
| `video_analytics/client.py` | JPEGs from `IMAGE_POOL` | UDP chunks to `:9100` | annotated images or summaries | `rm_cam1.csv` (one row per image), `rm_cam1_rtt.csv`, `rm_cam1.json` |
| `telemetry/client.py` | a simulated robot's sensors — replace `update_sensors` with real readings | 16 B header + JSON frame to `:9000` | the echo | `rm_tel.json` |
| `bulk_transfer/client.py` | settings only | a greedy TCP stream to `:5200` | iperf3's report | `rm_ip.json` (iperf3's own JSON), `rm_ip_summary.json` |
| `video_analytics/server.py` | chunks on `:9100` | replies | — | `udp_yolo_server.log`, `udp_yolo_timing.csv` (22 columns per image) |
| `telemetry/server.py` | packets on `:9000` | echoes | — | `telemetry_server.log` (one row per packet) |
| `lidar/client.py`, `message_log/client.py` | payloads from their `data/` | UDP chunks to `:9200` / `:9300`, paced on bytes | the echoes | `rm_lidar.csv` / `rm_message_log.csv` (one row per payload), `.json` |
| `lidar/server.py`, `message_log/server.py` | chunks on `:9200` / `:9300` | echoes | — | `lidar_server.log` / `message_log_server.log` (one row per payload) |

Every client prints `SUMMARY {json}` at the end. The camera server prints its
`SUMMARY` 15 s after the last datagram (`CAMERA_SERVER_SUMMARY_IDLE_S`), and
again on `docker stop`.

## What goes on the wire

Camera, one chunk (up to 1414 B):

    | image_id u32 | chunk_idx u32 | total_chunks u32 | payload_len u16 | JPEG bytes <= 1400 |
      0              4               8                  12                14

An image of N chunks is rebuilt only if all N arrive, so with per-chunk
delivery p the expected image delivery is p^N. The server prints that
prediction next to what it observed; if they agree, the network lost the
images; if they disagree, the code is wrong. That comparison is why this is
raw UDP with no retransmission.

Camera, summary reply (21 B): `image_id u32 | status u8 | n_received u32 |
n_total u32 | n_detections u32 | inference_ms f32`. Status 0 incomplete,
1 decode failed, 2 decoded, 3 dropped because the queue was full.

Camera, annotated reply: `meta_len u32 | meta JSON | annotated JPEG`, cut into
chunks with the same 14 B header, rebuilt by the client with the same code.

Telemetry request (~720 B): `seq u64 | t_send_ns u64 | JSON robot frame`.
Echo: `seq u64 | t_send_ns u64 | t_recv_ns u64 | the body`. Round-trip time is
`now - t_send_ns` on the UE's own clock; the two machines' clocks are never
compared. A `seq` that does not come back within `TELEMETRY_DRAIN_S` is lost.

iperf3 puts its own bytes on the wire; nothing of ours.

## Addressing, since it trips everyone up

All three clients send to the **same** address, `CORE`, on different ports. The
slice is chosen by which tunnel the socket leaves by (`CAMERA_TUNNEL` etc.),
never by where it is going:

    SD1 camera     oaitun_ue1    --->  CORE:9100        (CORE = 10.78.0.10 on rfsim-n46)
    SD8 iperf      oaitun_ue1p2  --->  CORE:5200
    SD3 telemetry  oaitun_ue1p3  --->  CORE:9000
    SD4 lidar      oaitun_ue1p4  --->  CORE:9200        (sensorslicer: 5-slice overlay only)
    SD5 messages   oaitun_ue1p5  --->  CORE:9300        (sensorslicer: 5-slice overlay only)

The servers tell the slices apart by source address, because each slice's UPF
masquerades: SD1 traffic arrives from the core's address plus 1, SD8 plus 2,
SD3 plus 3, SD4 plus 4, SD5 plus 5 (10.78.0.11 ... .15 on rfsim-n46). The camera server keeps every
counter per source as well as in total.

## Three things that are easy to get wrong

**The tunnel is the slice.** Leave `CAMERA_TUNNEL` empty and you have measured
an unsliced link.

**Run the clients where the tunnels are.** On rfsim that is inside the UE
container (`docker exec`, with this folder mounted there by
`compose/app-layer.yaml`). Over the air the UE container is host-networked, so
the tunnels are on the UE host: run there, never inside the radio software's
container, where traffic generators have starved it and crashed the UE.

**iperf3 only exists in the core image.** Not in the server image, not on the
core host. `bulk_transfer/server.py` runs it inside `CORE_CONTAINER`, checks the binary
is there, and restarts the listener on our port first: iperf3 serves one session
at a time, and a stale one silently refuses the next client. The sensorslicer
core starts its own iperf3 daemons on 5200-5210 at boot; only 5200 is touched.

## Testing

    python3 common/selftest/test_contract.py
    python3 common/selftest/test_payload_stream.py

Runs the real camera server (tier `none`, no GPU, no radio) against a crafted
pattern — 17 images, 170 chunks, 5 withheld, 5 duplicated, 3 malformed — and
checks every counter in its SUMMARY, including that the predicted image
delivery equals p^N. `test_payload_stream.py` runs both payload servers, the probe and both payload clients on
loopback and checks every payload was rebuilt and echoed at the configured rate. The other apps carry their own
selftests (`apps/*/selftest/`, `rig/six_slice/selftest/`).

Verified so far: the selftests; every program on loopback with the recipe above;
the whole stack end to end over the RF simulator on sensorslicer's `rfsim-n46-106prb` scenario (3 slices,
2026-09-11, earlier layout), and this layout with all five simple apps on `rfsim-n46-106prb` + `rfsim-n46-5slice.yaml`
(2026-10-28, 120 s, n=2). Run 2 was clean: LiDAR 1731/1731 payloads at 7.5 Mbit/s, Message Log 1154/1154 at
5.0 Mbit/s, telemetry 6000/6000, iperf 42 Mbit/s, every row through `collect.sh`. Run 1 hit the RF simulator's known
freeze at 88 s (gNB and UE both drop to ~0 % CPU and stop; it happens with one slice too): if every flow stops at
once mid-run, restart the RAN and re-run. Not yet verified: an over-the-air run through sensorslicer, the 5-slice
overlay over the air, and the `hcc` / `nersc` tiers against a live remote server after the site.env change.

Note that both rfsim scenarios ship with the scheduler policy off
(`TDM_ROUND_ROBIN=0`, `SliceConf` commented out; see `docs/GOTCHAS.md` #15), so
the three workloads run on three slices with no 60/30/10 enforcement there.

## History

This is the second implementation of these workloads. Every byte on the wire
and every key in the result files is identical to the first, so old and new
results are comparable and old and new programs can talk to each other. Do not
"clean up" a header or a result key.

## Who wrote this

Code written by Anthropic Claude (Claude Code), direction by Avhi Biswas, 2026.
The same line is at the top of every source file.

## Rig harness pieces (moved here 2026-10-27)

These drive the lab's over-the-air rig and its campaign scripts (`finalpaper/scripts/` in the lab repo); copied
elsewhere they need that layout and the `UE_*` keys of `site.env`.

- `paper_harness/ota_pass/uldl_multi.sh` — the UE side of one over-the-air pass driven by `finalpaper/scripts/ul_pass.sh` /
  `dl_pass.sh`: camera streams + greedy iperf3 + telemetry, run from the UE's `/tmp`. It launches the archived
  senders in `paper_harness/ue_client/` (the paper-era versions the published campaigns used).
- `paper_harness/ota_pass/stage_ue_generators.sh` — copies that launcher, the senders and the camera frames (`apps/video_analytics/data/`) to the UE's
  `/tmp`; run it before any pass after the UE rebooted.
- `rig/rfsim_pass.sh` — this app layer end to end on the RF simulator (`configs/config2-multi-upf-tdm`); paths updated
  2026-10-27, not re-run since.
