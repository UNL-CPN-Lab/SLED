# LiDAR Transfer (eMBB-LD)

A continuous multi-megabit stream of LiDAR scans, where sustaining the rate is the requirement.

| part | file | what it does |
|---|---|---|
| client (UE) | `client.py` | sends the files in `data/` in name order (looping), each cut into 1,400 B chunks with the same 14 B header Video Analytics uses, paced to `LIDAR_RATE_MBPS` on the `LIDAR_TUNNEL` slice; rebuilds the echoes and times each scan |
| server (core) | `server.py` | rebuilds each scan from its chunks, writes one CSV line per scan (`LIDAR_SERVER_LOG`), and echoes it back down the same slice when `LIDAR_ECHO` is on |
| data | `data/` | 200 scans of 65,000 B (47 chunks each), random bytes written by `python3 ../../common/make_pools.py` (not in git; only the size matters) |
| HPC end (not used in the paper) | `hpc/` | with `LIDAR_SERVER_TIER = "hcc"` or `"nersc"`, the server also sends each rebuilt scan to a sink on an HPC node that stores and acknowledges it; the echo to the UE is unchanged. See `hpc/README.md` |

Both files are thin: the sending, pacing, rebuilding and echo are `../../common/payload_stream.py`, shared with the
other payload app. Defaults: SD4, oaitun_ue1p4, 7.5 Mbit/s (paper Table II, 7-slice run). Add `"lidar"` to `APPS` in
`../../config.py` to run it with the others; `../../common/probe.py` checks its server first.

Results: `rm_lidar.json` (and a `SUMMARY` line) and `rm_lidar.csv` (one row per scan: id, send time, bytes,
chunks, round-trip time) from the client; the server prints its own `SUMMARY` (rebuilt, incomplete, delivery
ratio, received and echoed Mbit/s) when the stream goes quiet or on `docker stop`. A scan counts as delivered only
if every chunk arrives (raw UDP, no retransmission). The round-trip time runs from the first chunk sent to the last
echo chunk back, so it includes the scan's own sending time at the configured rate (65,000 B at 7.5 Mbit/s is
about 69 ms).

In the paper's runs this stream used the paper-era Video Analytics sender pointed at the payload pool, received by a
second gateway instance, `blob-srv` (`../../paper_harness/`).
