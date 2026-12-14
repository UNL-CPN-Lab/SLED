# config1-tdm — Credit-based TDM, 3 slices, 60/30/10

## What this scenario runs

- **Mode:** credit-based time-division multiplexing (TDM). Each DL slot
  is assigned to exactly one slice, chosen by weighted round-robin
  where each slice earns credit proportional to its `max_ratio` every
  slot and the highest-credit slice wins.
- **Slices:** three, one PDU session each on a single UE.
  - Slice SD=1, weight 60%, tunnel `oaitun_ue1`
  - Slice SD=8, weight 30%, tunnel `oaitun_ue1p2`
  - Slice SD=3, weight 10%, tunnel `oaitun_ue1p3`
- **Isolation:** hard. The gNB LCID filter drops any LCID whose slice
  ID doesn't match the slot's winner; a slot carries data from one
  slice only.

## Files in this directory

| File | Purpose |
|---|---|
| `mode.env` | gNB env vars — sets `TDM_ROUND_ROBIN=1`, disables FDM/multi-PDSCH |
| `slice_policy.json` | Per-slice `min_ratio` / `max_ratio` weights |
| `gnb.conf` | OAI gNB config (band 78, 106 PRB, RFSIM) |
| `ue.conf` | OAI nrUE config, 3 PDU sessions |
| `start-ue.sh` | UE entrypoint, brings up all PDU sessions and tunnels |
| `core/` | Open5GS configuration and subscriber database |

## Expected result

Running `./scripts/test-ratios.sh` with a healthy data plane yields a
per-slice throughput split within roughly ±5 pp of the policy targets
and an aggregate close to the single-slice DL baseline (~90–100 Mbps
in RF-sim on the reference host). Example:

```
Iface              SD   Policy%    Obs Mbps   Obs%       Delta pp
---------------------------------------------------------------
oaitun_ue1         1    60         62.4       62.4       +2.4
oaitun_ue1p2       8    30         28.7       28.7       -1.3
oaitun_ue1p3       3    10          8.9        8.9       -1.1

Aggregate: 100.0 Mbps
```

The aggregate matches the single-slice ceiling because pure TDM
serializes one slice per slot on the full BWP.

## Known confounder

The Open5GS UPF forwards DL more reliably to the last-established PDU
session than to earlier ones. When it flakes, the first-established
slice can be under-served and the last-established slice over-served
regardless of policy weights. Rerunning after
`docker rm -f gnb nrue open5gs-5gc` + `docker network prune -f`, then `docker compose up -d`, usually recovers a clean
split.
