# config2-multi-upf-tdm — Credit-based TDM with per-slice UPF

## What this scenario runs

Same gNB scheduler as `config1-tdm` (credit-based weighted TDM, hard
isolation, 60/30/10 policy), but the Open5GS user plane is split:
each S-NSSAI gets its own `open5gs-upfd` in its own container, its
own GTP-U tunnel, its own TUN device, and its own UE IPv4 subnet.
This isolates the DL forwarding path per slice and eliminates the
single-UPF starvation observed in `config1-tdm`.

## Topology

```
gNB (10.55.0.20)
 └─ N3 GTP-U ──┬── UPF-S1 (10.55.0.11)  ogstun1  10.45.0.0/16  DNN=srsapn1  (SD=1, 60%)
               ├── UPF-S8 (10.55.0.12)  ogstun2  10.46.0.0/16  DNN=srsapn8  (SD=8, 30%)
               └── UPF-S3 (10.55.0.13)  ogstun3  10.47.0.0/16  DNN=srsapn3  (SD=3, 10%)

Control plane (AMF/SMF/NRF/…) lives in open5gs-cp at 10.55.0.10.
SMF selects the UPF by DNN filter (see core/open5gs-5gc.yml,
smf.pfcp.client.upf[]).
```

## Files in this directory

| File | Purpose |
|---|---|
| `mode.env` | Same as config1 — TDM_ROUND_ROBIN=1 on the gNB |
| `slice_policy.json` | 60/30/10 weights on SD=1/8/3 |
| `gnb.conf` | OAI gNB config, unchanged from config1 |
| `ue.conf` | 3 PDU sessions with distinct DNNs `srsapn1/8/3` |
| `start-ue.sh` | UE entrypoint (unchanged from config1) |
| `compose.yaml` | 6 services: CP + 3 UPFs + gNB + nrUE |
| `core/open5gs-5gc.yml` | CP config; SMF has 3 UPFs in `pfcp.client.upf[]` and 3 sessions/DNNs |
| `core/upf-s1.yaml` / `s8.yaml` / `s3.yaml` | Per-UPF configs (PFCP, GTP-U, TUN, subnet, DNN) |
| `core/startup-upf.sh` | UPF entrypoint: creates TUN, MASQUERADE, execs `open5gs-upfd` |
| `core/startup-core.sh` | CP entrypoint: launches the 5gc process + iperf3 servers |
| `core/add_user_slices.py` | Provisions three subscribers, each with three slice/DNN entries |
| `core/subscriber_db.csv` | Default subscribers written at container init |

## How the UPF selection works

1. UE requests three PDU sessions in `ue.conf`, each with a distinct
   S-NSSAI and DNN.
2. AMF forwards each PDU-session-establish to the SMF.
3. SMF reads `smf.pfcp.client.upf[]` and picks the UPF whose `dnn`
   filter matches the requested DNN (first-match).
4. SMF establishes a per-session N4 rule on the chosen UPF.
5. gNB is handed the chosen UPF's GTP-U endpoint (10.55.0.11 / 12 /
   13) and uses it as the DL destination for that PDU session.

No cross-slice TEID collisions because each UPF has its own TEID
namespace.

## Fix note (working configuration)

Each subscribed slice must list **both** the fallback DNN `srsapn`
and its per-slice DNN in the session array. If a slice only lists the
per-slice DNN, the AMF filters that slice out of the Allowed NSSAI
and the UE never sends the corresponding PDU session request. See
`core/add_user_slices.py` for the exact shape.

## Expected result

Because each PDU session has its own dedicated UPF and TUN, the
ratio-test result should track the policy weights closely on every
run — no more skew from the earlier-established sessions being
starved.

## Known open items

- Open5GS 2.7.x requires distinct DNNs to route by S-NSSAI. Direct
  `s_nssai` filter on `pfcp.client.upf` is not documented; we route
  by DNN and rely on the SMF's per-DNN mapping.
- PFCP association must complete before the first PDU-session
  establish, otherwise the SMF returns "no UPF available". The
  compose file uses `depends_on: condition: service_healthy` for
  each UPF to gate the gNB startup.
