# Bulk Transfer (eMBB-BT)

A backlogged TCP upload (or download) that fills whatever the slice gives it.

| part | file | what it does |
|---|---|---|
| client (UE) | `client.py` | runs `iperf3 -c` bound to the bulk slice (`IPERF_TUNNEL`) for `DURATION_S`; `IPERF_REVERSE` = downlink |
| server (core) | `server.py` | (re)starts `iperf3 -s` on `IPERF_SERVER_PORTS` inside the core container (`CORE_CONTAINER`) |
| data | — | iperf3 generates its own bytes |
| HPC end (not used in the paper) | `hpc/` | with `BULK_SERVER_TIER = "hcc"` or `"nersc"`, a relay in the core carries the stream on to `iperf3 -s` on an HPC node, so the rate is measured edge to datacenter; see `hpc/README.md` |

Settings: the `IPERF_*` entries and `BULK_SERVER_TIER` in `../../config.py`. Every paper run used the `edge` tier
(iperf3 in the core).
