# config3-ota-x300-tdm — OTA (real radio) credit-based TDM, 3 slices, 60/30/10

Over-the-air port of `config1-tdm`: the same credit-based TDM slicing, but the
gNB and UE drive real **USRP X300** radios instead of the RF simulator. The gNB
runs on the GPC/workstation; the UE runs on **UE1** (its own X300).

**Band: n78 @ 3.6 GHz** (SSB 3610.56 MHz, Point A 3599.94 MHz, carrier centre
3619.02 MHz, 106 PRB @ 30 kHz = 40 MHz, TDD 7DL:2UL). Retuned from n46 on
2026-07-15 — 3.6 GHz is cleaner than n46/U-NII-2C, which shares spectrum with DFS
radar and Wi-Fi. **Both ends must match**; the UE was left on n46 for a while and
could never have synced.

## ⚠ REAL RF — safety gate
The gNB transmits the instant `nr-softmodem` starts. Do **not** bring up
`compose.yaml` until ALL of these are confirmed by a human:
1. Antenna (or cabled attenuator/load) connected to the X300 TX/RX port.
2. Band **n78 @ 3.6 GHz authorized** for OTA at this location (falls in CBRS,
   3550–3700 MHz; OAI does no DFS/LBT; experimental/site authorization required).
3. **3.6 GHz antennas fitted** — not the 5.5 GHz n46 parts, which would confound
   the link budget.
4. Personnel clear of the antenna; TX power appropriate (`att_tx=0` = UBX-160
   max ~31.5 dB — raise `att_tx` in `gnb.conf` to attenuate for a bench test).

## Slices (identical to config1-tdm)
| Slice | Weight | Tunnel | (planned app in phase 2) |
|---|---|---|---|
| SD=1 | 60% | `oaitun_ue1`   | YOLO video (bulk) |
| SD=8 | 30% | `oaitun_ue1p2` | iperf (bulk contender) |
| SD=3 | 10% | `oaitun_ue1p3` | telemetry (protected) |

`slice_policy.json` holds the `min_ratio`/`max_ratio` weights — **tune these**
for the app-layer phase (e.g. give telemetry a real `min_ratio` floor).

## Topology
- **GPC (base station):** `compose.yaml` → `open5gs` (bridge `core5g`,
  10.55.0.10) + `gnb` (`network_mode: host`, drives X300 @192.168.40.2,
  reaches AMF via host 10.55.0.1). Images `v2.1-tdm`.
- **UE1:** `compose-ue.yaml` → `ue` (`network_mode: host`, its own X300),
  `-C 3619020000 --band 78 --ssb 234`. Needs this folder + `.env` rsync'd to UE1.

## Bring-up order (only after the safety gate)
1. GPC + UE1 host prep (per-boot NIC/MTU/sysctl — see the header of each compose).
2. Tear down any rfsim stack first (it shares subnet 10.55.0.0/16):
   `ACTIVE_CONFIG=config1-tdm docker compose down`.
3. GPC: `ACTIVE_CONFIG=config3-ota-x300-tdm docker compose up -d` → gNB keys the radio.
4. UE1: `docker compose -f configs/config3-ota-x300-tdm/compose-ue.yaml up -d`;
   watch for `UE synchronized` + 3× `PDU Session ... Accept`.

## Tests
- **Phase 1 — ratio validation:** once 3 tunnels + data plane are up, run the
  repo `scripts/test-ratios.sh` (iperf3 across the 3 slices) → expect the 60/30/10
  split OTA (aggregate lower than rfsim, RF-limited by range/SNR).
- **Phase 2 — app-layer slicing:** map the real robot traffic onto the slices
  (telemetry / YOLO / iperf), tune `slice_policy.json` min/max, and measure
  per-slice latency + loss under contention. (Wired after phase 1 passes.)

## Differences vs config1-tdm (rfsim)
`gnb.conf`/`ue.conf` swap the `rfsimulator` block for the X300 `RUs` block
(`sdr_addrs`, and on the UE the required `A:0` subdev pin); the gNB moves to
`network_mode: host` with `GNB_IPV4_ADDRESS_FOR_NG_AMF = 10.55.0.1/16`; the UE
runs on a separate machine (`compose-ue.yaml`). Cell is band n78 @ 3.6 GHz, 106
PRB, 30 kHz, TDD 7DL:2UL — the same cell shape as the rfsim rig, so the two are
directly comparable; the slicing path is unchanged.

**Clock:** `clock_src`/`time_src = "internal"` on both ends is fine at n78 (the
measured campaign ran this way). At n46/5.5 GHz it is **not** — two internal
clocks drift too far apart to decode PBCH, and that band requires `"gpsdo"` on
both ends. See `OTA_TEST_REPORT.md`.
