# IQ data slice (SD5): application side

The UE softmodem copies 1 ms of post-sync IQ into a shared-memory ring once per second (the `iqsnap` patch, built in
`ue_image/`). On the UE host, `client/iq_sender.py` reads that ring, saves each snapshot as a SigMF pair in
`/dev/shm/iq_sigmf/ue/` (tmpfs, newest 120 kept), and sends the same bytes over the IQ slice's own PDU session to
`server/iq_server.py`. The server runs on the workstation, inside the 5G core's network namespace, and stores each
pair unchanged, so the UE copy and the workstation copy are byte-identical.

**Downlink of the slice: a signal report per recording, computed at NERSC.** The edge server acks each recording at
once (it is stored at the edge), then forwards the SigMF pair to a worker on Perlmutter (`hpc/iq_nersc.py`, in
`hpc/iq_nersc_job.slurm`), which stores it under `<NERSC_PROJECT_DIR>/iq_slice/sigmf/` and computes the report.
The edge relays the report down the slice. If NERSC is unreachable, the edge computes it itself
(`REPORT_FALLBACK_EDGE`), and every report says where it came from (`computed_at`, `nersc_error`, `nersc_rtt_ms`).
`REPORT_SITE = "edge"` in `config_iq.py` keeps it all at the edge. Bring-up, with the daily sshproxy certificate:
`hpc/iq_nersc_up.sh --submit` (copies the code, submits the worker job on <NERSC_ACCOUNT>, opens the tunnel
0.0.0.0:9530 → node:9531, pings the worker); `hpc/iq_nersc_up.sh --down` cancels it. The report has, from the raw
samples (`signal_report.py`): power in dBFS and gain-normalised, clipping (share of I/Q values at full scale, and the
headroom), the frequency offset in the samples and the residual after the UE's own correction, the spectrum per PRB
(SNR above the noise floor) and the occupancy of the downlink. It saves the report as `<pair>.report.json` beside
the pair, and sends it back on the same connection (`IQR1`, about 3 KB). The UE saves it beside its own copy of the
pair, keeps `latest.report.json` for other apps on the UE host, and logs a warning when the receiver clips. Only
downlink slots are used for the offset and the spectrum. The UE itself checks none of this except RSRP and its own
frequency offset.

```
UE host <UE_USER>@<UE_HOST>                                         workstation
 ue container (cores 0-7)                                          open5gs-5gc netns (10.55.0.10)
  nr-uesoftmodem --iqsnap.enable 1                                  iq-server container (python:3.11-slim)
   -> /iqsnap/iqsnap.ring == host /dev/shm/iqsnap/ue/iqsnap.ring     TCP 9520 -> /home/user/iq_runtime/
 iq_sender.py (cores 14-19, read-only map)                                       sigmf/YYYYMMDD/iq_<inst>_<idx>.sigmf-*
   -> SigMF pair saved first in /dev/shm/iq_sigmf/ue/ (newest 120)
   -> bound to oaitun_ue1p5 (PDU 5, SD 0x000005, srsapn5) -> gNB -> upf-s5 -> 10.55.0.10:9520
```

The design is frozen in `docs/three_slices/IQSNAP_SPEC_v1.0.md` (rev 3). Sections 13 (host reader) and 14
(transport, server, SigMF) are what this folder implements. The slice parameters come from `PHASE1_PLAN.md`
section 2 and `DECISIONS.md` D10-D12.

## Files

| file | what it is |
|---|---|
| `config_iq.py` | Every setting, using the over-the-air values: server 10.55.0.10:9520, tunnel `oaitun_ue1p5`, runtime root, retention 600 pairs, sender cores 14-19. `IQ_ENABLED = False` (read only by the shared hooks). It does **not** import `app_layer/config.py`, which holds rfsim values today (D27). |
| `iqsnap_layout.py` | The ring ABI as Python (spec 5.3). This is the only Python copy of the layout. |
| `hpc/iq_nersc.py` | The NERSC tier: the edge-side link (forwards recordings, returns reports, falls back to the edge) and the Perlmutter worker (stores and computes). `hpc/iq_nersc_job.slurm` runs the worker; `hpc/iq_nersc_up.sh` brings it up and down. |
| `signal_report.py` | The signal report computed by the server for each recording and sent back down the slice (needs numpy: the server image `uhd:4.8` has it). Settings in `config_iq.py` (`SIGNAL_REPORTS`, `CLIP_*`, `OCC_THRESHOLD_DB`, `DBM_AT_0DBFS_0DB_GAIN`). |
| `sigmf_meta.py` | Builds each snapshot's SigMF meta and saves the pair on the UE host (`UE_SIGMF_DIR`, `UE_SIGMF_KEEP_PAIRS` in `config_iq.py`). Shared by both ends, so both copies are identical. |
| `client/iq_sender.py` | The host reader and sender. Standard library only, Python 3.9 or newer. |
| `client/run_iq_sender.sh` | Runs the sender pinned to cores 14-19. It refuses cores 0-13 and takes the duration as its first argument. |
| `server/iq_server.py` | The TCP server: stores the UE's SigMF pairs as received (builds the meta itself only for an older sender), dedupe, retention and disk guard. Prints a SUMMARY line on exit. |
| `server/run_iq_server.sh` | `start` / `stop` / `status` / `logs` for the `iq-server` container in the core netns. |
| `tools/iq_read.py` | Reads SigMF into numpy, prints power, CFO and spectrum, and can write a PNG. |
| `selftest/test_iq.py` | Offline tests: 84 tests. Needs no radio, no containers and no root. |
| `ue_image/` | The C side: the softmodem patch, the image build and the preflight. It is not part of this README. |

## Before tomorrow: what must already be true

These belong to other streams. Check them; do not fix them from here.

1. **Stage 5 is applied:** SD5 is in `gnb.conf` and in the slice policy, `upf-s5` (10.55.0.15) is running, and the
   UE has PDU session 5. On the UE host, `ip -4 addr show oaitun_ue1p5` shows a 10.49.x.x address.
2. **The UE runs the iq image** (`oai-nr-ue-slicing:v2.1-tdm-cap8-iq`, from `compose-ue-iq.yaml`). It needs the bind
   `/dev/shm/iqsnap/ue:/iqsnap` and the flags `--iqsnap.enable 1 --iqsnap.period_ms 1000 --iqsnap.dur_ms 1 --iqsnap.start_slot 0`.
   The iq preflight must have passed on the UE host.
   - The softmodem logs `iqsnap: ENABLED ...` once at start.
   - `iqsnap: DISABLED reason=...` means no ring will appear.
3. **The core container `open5gs-5gc` is up** on the workstation.

## Step by step

### 0. Workstation: selftest (optional, about 25 s)

```bash
cd <repo>
python3 -B app_layer/apps/iq_streaming/selftest/test_iq.py
```

Expect `OK`. If a "C-WRITER INTEROP TESTS SKIPPED" banner appears, it is harmless: the C mock writer is only built
in the session scratchpad.

### 1. Workstation: start the server

```bash
app_layer/apps/iq_streaming/server/run_iq_server.sh start
#   ... iq_server: IQ listening on 10.55.0.10:9520 (runtime /iq_runtime, retention 600 pairs / 2.0 GiB, ...)
#   iq server up in open5gs-5gc's netns; SigMF -> /home/user/iq_runtime/sigmf/
```

The script does the following:
- runs `docker run -d --name iq-server --network container:open5gs-5gc --user $(id -u):$(id -g)`, with
  `iq_slice/` mounted read-only and `/home/user/iq_runtime` mounted as `/iq_runtime`;
- uses the `python:3.11-slim` image, which is already on the workstation;
- never builds or pulls an image, never touches another container, and never uses compose.

If the server cannot keep at least 2 GiB free in `/home/user/iq_runtime`, it drops snapshots and acks them
with code 3.

### 2. UE host: copy the folder (your step)

The sender needs `client/` together with `iqsnap_layout.py` and `config_iq.py`. It looks for those two files next to
itself or one level up. Copy the whole folder into the UE host's existing repo copy.

The UE host's address comes from DHCP. Confirm it is the right laptop first: Gate 0 recorded machine-id
`<ue-machine-id>...`.

```bash
ssh <UE_USER>@<UE_HOST> head -c8 /etc/machine-id; echo     # must print <ue-machine-id>
rsync -a --exclude selftest --exclude server --exclude __pycache__ \
  <app-layer>/apps/iq_streaming/ \
  <UE_USER>@<UE_HOST>:<UE_REPO>/app_layer/apps/iq_streaming/
```

If you copy `client/` on its own, `run_iq_sender.sh` stops and tells you which files are missing.

### 3. UE host: check the ring and the tunnel

```bash
cd <UE_REPO>/app_layer/apps/iq_streaming/client
./run_iq_sender.sh 5 --status
#   STATUS state=UP instance=... image=oai-nr-ue-slicing:v2.1-tdm-cap8-iq ... size=1581056 entries=8 ... period_ms=1000 dur_ms=1 start_slot=0 frame=2/0
#   STATUS ue_state_word=RUNNING pub_count=... ok=... aborted=0 ... epoch=1 discont=1 ...
#   STATUS hb_slots=... hb_age_ms=<50 ... cfg_received=1 pause_honoured=0 ... writer_alive=True
ip -4 addr show oaitun_ue1p5                       # 10.49.x.x (it changes on every re-attach)
ping -c 20 -I oaitun_ue1p5 10.55.0.10              # a 10% slice can drop the first pings; send enough
```

Every value above shows the default ring (`size=1581056`, `entries=8`) and a clean start (`epoch=1`, `discont=1`).

### 4. UE host: the run (120 s, CLAUDE.md rule 1)

```bash
./run_iq_sender.sh 120
```

The script:
- pins the sender to cores 14-19 with `taskset`, and the sender re-checks its affinity against 0-13 and against the
  `ue` container's cpuset (`docker inspect`, which reads metadata only);
- runs it at nice 10;
- binds the TCP socket to the IPv4 address of `oaitun_ue1p5`, which it looks up again on every reconnect;
- prints a `SUMMARY iq_sender ...` line at the end;
- saves everything it prints in `client/results/iq_sender_<date>.txt`.

To run it beside the 3-slice generators, start it in the same 120 s window. The generators use cores 8-13 and the
sender uses 14-19, so they never share a core.

### 5. Workstation: stop and look

```bash
app_layer/apps/iq_streaming/server/run_iq_server.sh stop     # docker stop -> the server prints SUMMARY; output saved in server_log/
ls /home/user/iq_runtime/sigmf/$(date -u +%Y%m%d) | grep -c sigmf-meta
python3 app_layer/apps/iq_streaming/tools/iq_read.py /home/user/iq_runtime/sigmf/$(date -u +%Y%m%d) | tail -5
python3 app_layer/apps/iq_streaming/tools/iq_read.py <one>.sigmf-meta --png /tmp/iq.png
```

## Expected numbers (1 ms every 1 s, 1 antenna, 106 PRB, 46.08 Msps)

| quantity | value |
|---|---|
| snapshot payload | **184,320 B**: 2 slots × 23,040 samples × 4 B (ci16_le) |
| frame on the wire (application layer) | 186,535 B: payload, plus about 2.2 KB of JSON meta, plus a 20 B header |
| rate | **about 1.47 Mbit/s** of payload, about 1.49 Mbit/s with framing, plus TCP/IP/GTP overhead |
| per 120 s run | 120 ± 1 snapshots, about 22.1 MB (`bytes=22118400` for exactly 120) |
| ring file | 1,581,056 B (`/dev/shm/iqsnap/ue/iqsnap.ring`, 8 entries) |
| on disk | one `.sigmf-data` of 184,320 B plus one `.sigmf-meta` of about 3.2 KB per snapshot. Retention keeps 600 pairs, about 112 MB (D12) |

### A clean 120 s run

```
SUMMARY iq_sender instance=<16 hex> image=oai-nr-ue-slicing:v2.1-tdm-cap8-iq run_s=120.0 published=<n> read_ok=120
  lost=0 torn=0 corrupt=0 aborted=0 req_sent=0 req_ok=0 req_timeout=0 req_unsynced=0 queued_drop=0 sent=120
  acked=120 bytes=22118400 reconnects=0 ue_state=UP orphaned=0 hb_age_ms=<50 epoch=1 discont=1 copy_us_max=<60
  host_pause=0 pause_age_ms=na pause_honoured=0 pause_owner=0000000000000000 pause_conflicts=0 resumed_from=<n>
  resume_src=server|default ... payload_mbit_s=1.47x
```

The server's `SUMMARY iq_server` should show `written=120 dup=0 crc_err=0 bad_meta=0 disk_drop=0`.

## SUMMARY fields (sender)

The first fields follow spec 13.8, in the same order. The fields after `resume_src` are extensions.

| field | meaning |
|---|---|
| `instance` | The ring's `instance_id`. A new value means the UE restarted. |
| `image` | The `IQSNAP_IMAGE` the UE image was built with. |
| `run_s` | Seconds of polling. The drain afterwards is not counted. |
| `published` | The ring's `pub_count`: entries the UE has published since it started (all statuses). |
| `read_ok` | Entries read consistently: the seqlock held and the sanity checks passed. |
| `lost` | Entries overwritten before they were read. The sender was more than 8 entries behind (8 s at 1 Hz). |
| `torn` | Entries the UE overwrote while they were being copied. Detected and dropped, never sent. |
| `corrupt` | Entries that failed the spec 6.2 checks. This should never happen; if it does, it is a writer or reader bug. |
| `aborted` | Entries published with an ABORTED status (resync mid-capture, shutdown, geometry). Not sent unless `--send-aborted` is given. |
| `req_sent` / `req_ok` / `req_timeout` / `req_unsynced` | On-request captures (`--request-every`): issued, served, failed after 3 tries, and deferred because the UE was not synced. |
| `queued_drop` | Snapshots dropped from the 32-deep send queue because the link could not keep up. |
| `sent` / `acked` / `bytes` | Frames sent (resends included), acks with code 0 or 1, and payload bytes sent. |
| `reconnects` | TCP connections re-established after a loss. |
| `ue_state` | The liveness class at the end (see below). |
| `orphaned` | Times the ring was found removed while the UE still wrote it. |
| `hb_age_ms` | Age of the UE's last heartbeat. It is under 50 while the UE is synced. |
| `epoch` / `discont` | Resync epoch and discontinuity count. **A clean run shows 1 / 1:** the first synced slot counts as one. |
| `copy_us_max` | Worst-case memcpy time inside the UE's real-time thread. The TSC is calibrated from entry timestamps. T4.3 wants it under 60 µs. |
| `host_pause` / `pause_age_ms` / `pause_honoured` / `pause_owner` / `pause_conflicts` | Pause lease state (`--pause`). These stay at 0 / na unless a pause is used. |
| `resumed_from` / `resume_src` | The first `pub_index` read, and where it came from: `server` (its `max_pub_index_seen` for this instance), `state` (local state file), or `default` (current `pub_count`). |
| `delivered` | Entries handed to the transport. |
| `instances` | Ring instances attached during the run. |
| `srv_dup` / `srv_crc` / `srv_badmeta` / `srv_diskdrop` | Server ack codes 1 / 2 / 3 / 4: duplicate, CRC error (resent up to 3 times), bad meta, dropped by the disk guard. |
| `resent` | Frames sent more than once. |
| `connect_fail` | Failed connection attempts. |
| `unacked` | Frames still queued when the sender exited. |
| `tunnel_ip` | The source address used. |
| `payload_mbit_s` | `bytes` × 8 / `run_s`. |

## UE states and failure modes

| `ue_state` (or log line) | what it means | what to do |
|---|---|---|
| `UP` | The heartbeat advanced within 2 s. | Nothing. |
| `UP_NO_SYNC` | The UE holds its ring lock but is not ticking: attaching, resyncing or out of sync. Captures pause; a request is "deferred until resync", never timed out. | Check the radio and attach. |
| `MISSING` (`no ring at ...`) | There is no ring file. | Is the UE running the `-iq` image with the `/dev/shm/iqsnap/ue` bind mount? Run `docker logs ue 2>&1 \| grep iqsnap`. |
| `STARTING` | The container started less than 60 s ago and the ring is not live yet. | Wait. |
| `STALE_RING` | The container is up but nothing writes the ring, so iqsnap is disabled in this UE. | `docker logs ue \| grep 'iqsnap: DISABLED'` gives the reason. Usual causes: the bind mount, the directory permissions, or mlock. |
| `REFUSED` (`... group- or world-writable` / `owned by uid` / `iqsnap 2.0 ...`) | Directory, owner or version checks failed (spec 5.4, 13.2). | Re-run the iq preflight. A version mismatch means the image and this code differ. |
| `DETACHED` | The UE is alive but the ring was shrunk or refilled, so the UE has disabled IQ. Possible causes: `cp`, `>`, `truncate`, or an editor. | Never write to the ring. Restart the UE to get a new ring. |
| `STALE_CORRUPT` | As DETACHED, but no UE is alive. | Restart the UE. |
| `ORPHANED` | Someone ran `rm` or `mv` on the ring; the UE still writes the nameless inode. The sender keeps reading it. | Finish the run, then restart the UE. |
| `REPLACED` (log) | The UE restarted and created a new ring. The sender drains the old ring and continues at `max(0, pub_count-8)`. | Nothing. |
| `DEAD_KILLED` / `DEAD_ASSERT` / `DEAD_EXIT` / `DEAD_CLEAN` | No UE holds the lock. The state word says how the UE ended. `docker stop` gives DEAD_KILLED. | Look at the UE log. |
| `connect to 10.55.0.10:9520 failed` | The server is not running, PDU session 5 is down, or upf-s5 has no route. | `run_iq_server.sh status`; `ip -4 addr show oaitun_ue1p5`; the ping in step 3. |
| `no IPv4 address on 'oaitun_ue1p5'` | PDU session 5 is not established. | Check stage 5 and the DRB order. Re-attach cold. |
| `acked < sent`, `unacked > 0` | The link or the server stalled at the end. | Look at the server's SUMMARY and `reconnects`. |
| `queued_drop > 0` | The slice delivered less than about 1.5 Mbit/s for a while. | Check the SD5 weight and capacity. |
| `lost > 0` | The sender fell more than 8 s behind (a CPU stall, or a long wait for the server). | Rare at 1 Hz. Look at the log around it. |
| `srv_diskdrop > 0` | Less than 2 GiB free under `/home/user/iq_runtime`. | Free space. |
| `refusing: core N is a softmodem ...` | `IQ_SENDER_CORES` touches 0-13. | Use the default 14-19. |

## Options

```bash
./run_iq_sender.sh 120 --from-oldest            # with no resume info, also send what is already in the ring (up to 8)
sudo ./run_iq_sender.sh 120 --request-every 10  # on-request captures; needs write access to the ring (root 0644)
sudo ./run_iq_sender.sh 120 --pause 1           # hold a pause lease: 1 = no periodic captures, 2 = none at all
kill -USR1 <pid>                                # with --request-every or --pause: issue one request now
./run_iq_sender.sh 120 --latest --inflight 2    # latest-first: always send the newest complete snapshot, skip the backlog
```

- **Latest-first (`--latest`).** Use it when the UE captures faster than the slice can carry. At most `--inflight`
  (default 2) snapshots wait for an ack. When there is room, the sender takes the newest OK entry; older unsent
  entries are counted as `skipped`, not `lost`. The seqlock, sanity and CRC checks are the same as in the default mode,
  and ABORTED entries are never sent. `--poll-ms` defaults to 2 in this mode (20 otherwise). The SUMMARY line gains
  `mode=latest skipped sent_per_s age_send_ms_p50/p95 age_ack_ms_p50/p95/max`. At 1 capture/s it sends exactly
  what the default mode sends. See `IQ_PIPELINE_EXPLAINED.md`.

- **Read-only by default.** The sender opens the ring read-write only for `--request-every` or `--pause`. Even then,
  it maps page 1 (the host control page) and writes only `req_seq`, `reader_hb_ns` and `reader_cursor`. The pause
  owner also writes the three pause words.
- **No file operations on the ring.** The sender never creates, resizes, renames, removes or locks the ring.
- **Resume.** On start, the sender asks the server for the last `pub_index` it has stored for this ring instance.
  If the server does not answer within 5 s, it falls back to a state file:
  - `~/.local/state/iqsnap/ue.json` for a normal user;
  - `/var/lib/iqsnap/ue.json` under `sudo`.
- **Root changes the state file.** Under `sudo` the sender uses a different state file. Either way the server's
  answer takes priority, so this matters only when the server is unreachable.

## Reading the data (`tools/iq_read.py`)

```python
import sys; sys.path.insert(0, "app_layer/apps/iq_streaming/tools")
from iq_read import load, analyse
x, meta = load("iq_<instance>_<pub_index>.sigmf-meta")     # complex64, plus the SigMF dict
res = analyse("...sigmf-meta", "auto")                      # power_dbfs, cfo_cp_residual_hz, occupancy, slots ...
```

- **64-bit fields are strings.** Epoch-ns fields, `tsc_first` and `req_id` are decimal strings; parse them with
  `int(...)`. `instance_id` is a 16-hex string. jq and JavaScript would otherwise round them (spec 14).
- **Power** is in dBFS, against `oai:full_scale` = 2^(15-rxshift), which is 8192 on the X300. For absolute power use
  `oai:rx_gain_applied_db`, which should be 18 dB on this rig. Do not use `rx_total_gain_db`.
- **CFO, `--derotate auto`.** This removes only a frequency offset that the metadata says is still in the samples:
  `oai:cont_fo_hz`, and only when continuous FO compensation was on. It is off on this rig.
- **`oai:sync_cfo_hz` is never applied.** With `cont_fo_comp=0` the UE has already retuned its LO by that amount
  (spec F4).
- **Residual CFO** is estimated from cyclic-prefix correlation and printed. `--derotate cp` applies it, and
  `--derotate <Hz>` applies a value you give.

## Selftest

```bash
python3 -B app_layer/apps/iq_streaming/selftest/test_iq.py          # everything
python3 -B app_layer/apps/iq_streaming/selftest/test_iq.py -v Layout
```

What it covers:
- **Layout.** Every block size and offset is checked against:
  - the spec 5.2 asserts;
  - a ctypes mirror of the C structs;
  - `ue_image/iqsnap_layout.json`, which the C side prints with `offsetof`/`sizeof`. This test skips loudly if the
    file is missing.
- **A Python mock writer** with the exact protocol, used for:
  - delivery, torn reads, wrap and loss, abandoned odd entries, corrupt and aborted entries;
  - every liveness class, including shrink, same-size refill, orphan and replace;
  - requests, pause ownership and the seqlock under load.
- **Transport against a real server** on 127.0.0.1 ephemeral ports: CRC error and resend, dedupe, reconnect with
  resend, bad meta, disk guard, retention, rebuild after a restart, and resume.
- **The CLI end to end**, also under `python3.9` when it is installed.
- **SigMF metadata and the JSON 64-bit rule**, with a round trip through `jq`.
- **Static checks:** the THP `madvise` and the T0.5 grep (no forbidden file operations on the ring, and pause words
  written only by the owner).
- **`iq_read.py`** on synthetic OFDM with a known CFO.
- **The run scripts:** each one's core refusal.
- **A C-written ring.** These tests run when the C side's `mock_writer` is found (or `IQSNAP_C_WRITER=/path` is
  set):
  - a ring snapshot parsed offline, with the payload formula checked;
  - the C writer and the CLI sender run together in a private user namespace (`ue_image/test/run_in_ns.sh`), so the
    sender's uid-0 and directory checks run unmodified and requests are served by the C code.

## Notes on choices not spelled out in the spec

- **Cores.** The sender runs on cores 14-19, not on spec 13.1's `GENERATOR_CORES` 8-13. Gate 0 (`GATE0_UE_HOST.md`)
  found 8-13 taken by the load generators and 14-19 free.
- **Attach copy size.** At attach the sender `pread`s all of page 0 (4096 B), not 512 B. This lets it check the
  state word at 0x200 (spec 5.4). A `pread` cannot raise SIGBUS either way.
- **SigMF day directory.** `YYYYMMDD` is the UTC date on which the server received the snapshot. The capture time
  is in `core:datetime`.
- **`wall_cal_spread_us`** is the median minus the minimum of the per-stamp offsets in the 10 s window. It shows how
  far a typical CLOCK_REALTIME stamp sits above the calibrated envelope (spec 13.7).
- **No `iq_status.py --gc`.** It is not built here. `iq_sender.py --status` prints the same ring and UE state.
