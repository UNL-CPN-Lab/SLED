# LiDAR Transfer: ending at an HPC node (not used in the paper)

In the paper, the LiDAR scans end in the core: `../server.py` rebuilds each scan, logs it and echoes it back to the UE. With `LIDAR_SERVER_TIER = "hcc"` or `"nersc"` in `../../../config.py`, the server also sends each rebuilt scan, through an ssh tunnel on the docker host, to a sink on an HPC node, which stores it and acknowledges it. The echo to the UE does not wait for the node, so every radio-side number (delivery, echo, round-trip time) is the same as on the `edge` tier, and the datacenter leg is measured on its own.

    UE --SD4 scans--> core: ../server.py (rebuild, log, echo) --> Forwarder --> docker host :9322 (hcc) / :9323 (nersc)
                                                                         --ssh -L--> HPC node: lidar_sink.py serve on :9325

| file | what it is |
|---|---|
| `lidar_sink.py` | both ends. In the core, `Forwarder` sends scans from its own thread over one TCP connection and never blocks the radio side. On the node, `serve` stores each scan and replies with its own timings. `ping` checks a sink. Standard library only; the node side runs on Python 3.6 or newer |
| `lidar_sink_job.slurm` | the job on the HPC node, CPU only (2 cores, 2 GB). Scans go to `LIDAR_SINK_STORE`, by default `$PSCRATCH` (NERSC) or `$WORK` (HCC) `/sled_lidar_sink/`, one `.bin` file and one `.csv` index per connection, about 110 MB per 120 s run at 7.5 Mbit/s. `LIDAR_SINK_STORE=none` only acknowledges |
| `lidar_hpc_up.sh` | bring-up from the workstation (the steps are in `../../../compute/hpc/sink_up.sh`, shared with Bulk Transfer) |
| `test_lidar_sink.py` | loopback test with a live sink and with a dead one |

Wire format, one request and one reply per scan: `[u32 payload_id][u32 length][scan]`, then `[u32 payload_id][u32 json_length][json]`, where the json holds `ok`, `bytes`, `store_ms`, `total_ms` and `host`. `total_ms` is measured on the node, so the network time is the core's wall time minus `total_ms`, with no clock sync needed.

## Results

- `LIDAR_SINK_LOG` (`server_log/lidar_sink.log`): one row per acknowledged scan with `t_ack_ns, payload_id, bytes, queue_ms, wall_ms, node_total_ms, net_ms`.
- The server's `SUMMARY` gets a `sink` block: submitted, acknowledged, failed, dropped (queue over `LIDAR_SINK_QUEUE`), waiting, bytes, and wall and network p50 / p95. On the `edge` tier the SUMMARY is unchanged.
- If the node cannot be reached, the server says so at start and counts every scan as a sink failure. It tries again every 5 s and never stores anything in the node's place.

## Bring-up

Log in yourself first (HCC: `ssh <HCC_SSH_HOST>`, password and Duo; NERSC: the daily sshproxy certificate). The script runs one ssh command per step through that login and never waits in a loop.

    apps/lidar/hpc/lidar_hpc_up.sh hcc --submit    # copy the job and lidar_sink.py to ~/sled_hpc/lidar/ and submit it (bills while it runs)
    apps/lidar/hpc/lidar_hpc_up.sh hcc --status    # until it says RUNNING
    apps/lidar/hpc/lidar_hpc_up.sh hcc             # open the tunnel and ping the sink through it
    # config.py: LIDAR_SERVER_TIER = "hcc", then ./server.sh and ./client.sh as usual
    apps/lidar/hpc/lidar_hpc_up.sh hcc --down      # close the tunnel, cancel the job

Use `nersc` in place of `hcc` for Perlmutter. The job is charged to `NERSC_CPU_ACCOUNT` from `site.env`, or else to `NERSC_ACCOUNT` without its `_g`.

Message Log uses the same server code (`../../../common/payload_stream.py`), so it could use a sink the same way, but it has no tier setting. The tunnel is the same ssh pattern as the other HPC tiers here; nothing here uses Globus. Verified on loopback only (`test_lidar_sink.py`, 2026-11-30); not yet run over the air, at HCC or at NERSC.
