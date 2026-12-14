# Bulk Transfer: ending at an HPC node (not used in the paper)

In the paper, Bulk Transfer ends in the core: the UE's `iperf3 -c` talks to `iperf3 -s` in the core container. With `BULK_SERVER_TIER = "hcc"` or `"nersc"` in `../../../config.py`, the stream goes on to a datacenter instead. `../server.py` starts a relay in the core container on `IPERF_PORT`, and the relay copies every connection, through an ssh tunnel on the docker host, to `iperf3 -s` on an HPC node. The UE side does not change: the same client and the same `rm_ip.json`, but the rate it reports is now the rate that reached the datacenter. Uplink and downlink (`IPERF_REVERSE`) both work.

    UE iperf3 -c --SD8--> core: bulk_relay.py on IPERF_PORT --> docker host :9320 (hcc) / :9321 (nersc)
                                                          --ssh -L--> HPC node: iperf3 -s on :9324

| file | what it is |
|---|---|
| `bulk_relay.py` | the relay in the core container. Standard library only; it logs each connection with its byte counts to `/tmp/relay<port>.log` in the core |
| `bulk_sink_job.slurm` | the job on the HPC node: `iperf3 -s` on `HPC_SINK_NODE_PORTS["bulk_transfer"]`, CPU only (2 cores, 2 GB). It writes its node and port to `server_node.txt` |
| `bulk_hpc_up.sh` | bring-up from the workstation (the steps are in `../../../compute/hpc/sink_up.sh`, shared with LiDAR Transfer) |
| `test_bulk_relay.py` | loopback test: bytes both ways through the relay; with `BULK_TEST_IMAGE` set to the core image, also `../server.py` and real `iperf3` uplink and downlink through it |

## Bring-up

Log in yourself first (HCC: `ssh <HCC_SSH_HOST>`, password and Duo; NERSC: the daily sshproxy certificate). The script runs one ssh command per step through that login and never waits in a loop.

    apps/bulk_transfer/hpc/bulk_hpc_up.sh hcc --submit    # copy the job to ~/sled_hpc/bulk_transfer/ and submit it (bills while it runs)
    apps/bulk_transfer/hpc/bulk_hpc_up.sh hcc --status    # until it says RUNNING
    apps/bulk_transfer/hpc/bulk_hpc_up.sh hcc             # open the tunnel and run a 2 s iperf3 test through it
    # config.py: BULK_SERVER_TIER = "hcc", then ./server.sh and ./client.sh as usual
    apps/bulk_transfer/hpc/bulk_hpc_up.sh hcc --down      # close the tunnel, cancel the job

Use `nersc` in place of `hcc` for Perlmutter. The job is charged to `NERSC_CPU_ACCOUNT` from `site.env`, or else to `NERSC_ACCOUNT` without its `_g`.

## What to know

- The node needs `iperf3` on its PATH. It is on the HCC login node (`/usr/bin/iperf3`, checked 2026-11-30). It has not been checked on an HCC compute node or at NERSC; the job stops and says so if it is missing.
- One port, one test at a time: an iperf3 server takes one client at a time, so the tier relays `IPERF_PORT` only.
- The iperf3 server log is on the node (`~/sled_hpc/bulk_transfer/logs/bulk_iperf_<job>.log`); the UE still gets the server's view through `--get-server-output`.
- The rate is the smallest of the slice, the campus or WAN path and the node. Nothing here separates them; compare with a run on the `edge` tier.
- The tunnel is the same ssh pattern as the other HPC tiers here. Nothing here uses Globus.
- Verified on loopback only (`test_bulk_relay.py`, 2026-11-30). Not yet run over the air, at HCC or at NERSC.
