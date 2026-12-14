# config4-n46-5500 — OTA n46 @ 5.5 GHz, TDM slicing, 3 slices, PER-SLICE UPF (LIVE CONFIG)

**This is the configuration the rig actually runs.** Everything since August 2026 — the indoor five-point ratio sweep, the three-tier compute placement runs, and (with clock_src flipped to gpsdo) the outdoor campaign — ran from this directory. It is the n46/5.5 GHz retune of `config4-ota-multi-upf-tdm`: same three-UPF core and credit-TDM scheduler, different band, TDD pattern, and RF tuning.

## The cell

Band **n46 @ 5508.30 MHz** (SSB `absoluteFrequencySSB = 766656`), 106 PRB @ 30 kHz = 40 MHz, TDD **5 DL / 1 mixed / 4 UL** (UL 42.9% of symbols — the 2026-08-07 sweet spot; 6 UL gained nothing). `tune-offset = 25000000.0` at the root of `gnb.conf` moves the X300's DC spur out of band, which is what lets `ul_prbblacklist` stay disabled and the full 106 PRB carry uplink. `zeroCorrelationZoneConfig = 13` — drift here (it was silently 2 for a while) aliases PRACH preambles and kills attach.

## Field-tuned values you must not casually "clean up"

Each of these was set by measurement, not taste; the inline comments in `gnb.conf` carry the evidence:

| value | why |
|---|---|
| `pucch0_dtx_threshold = 40` | at the default 100 the gNB declared the UE's real-world PUCCH as DTX even at 40 dB SNR → no SR/CSI → UL scheduler stuck at MCS 0 / 5 PRB → uplink delivered 0. The scheduler was never buggy; the gNB was deaf to the control channel (rfsim delivers PUCCH perfectly, which is why rfsim never showed it) |
| `prach_dtx_threshold = 120` | at 150 the gNB detected ZERO preambles outdoors (observed energies max ~55); the outdoor failure mode was timing accuracy, not detection |
| `att_tx = 30`, `att_rx = 19` | 2026-08-07 bracketing with the 5 GHz antennas: PRACH at target with att_rx 19; att_tx backoff experiments showed the link is interference/margin-limited at 5.5 GHz, not PA-compression-limited |
| `clock_src = "external"`, `time_src = "internal"` | OctoClock 10 MHz into REF-IN on BOTH X300s, no PPS needed for a single gNB↔UE pair. Two free-running TCXOs drift too far apart at 5.5 GHz. **Outdoors** (no OctoClock) switch both ends to `"gpsdo"`. If REF-IN is uncabled the softmodem exits at UHD init — that is the first thing to check on an instant-death bring-up |

The second structural fix this config carries over from its n78 parent: **one UPF per slice** (SD1→upf-s1/10.45, SD8→upf-s8/10.46, SD3→upf-s3/10.47), so a crossed attach cannot silently swallow a slice's traffic the way a single shared UPF can. The RRC-level crossed attach itself (a PDU session occasionally not establishing → only 2 tunnels) is not fixed by this — retry the UE cold until all three tunnels land on 10.45/10.46/10.47.

## Slices

| Slice | Weight (resting) | Tunnel | App |
|---|---|---|---|
| SD=0x1 | 60% | `oaitun_ue1` | camera → YOLO (GPU vision) |
| SD=0x8 | 30% | `oaitun_ue1p2` | iperf3 TCP (bulk contender) |
| SD=0x3 | 10% | `oaitun_ue1p3` | telemetry (protected) |

`slice_policy.json` holds the weights. In-session ratio changes are a file edit plus `docker restart gnb` — **never** `docker compose down`, which wipes the core's subscriber SQN state.

## Topology and bring-up

- **Workstation (base station):** `compose.yaml` → CP `open5gs-5gc` @10.55.0.10 + `upf-s1/s8/s3` @10.55.0.11-13 (bridge `core5g`) + `gnb` (`network_mode: host`, X300 @192.168.40.2 over 10 GbE). Images per repo `.env` (`v2.1-tdm` / `v2.0-tdm`).
- **audrey (UE):** `compose-ue.yaml` → `ue` container, its own X300 (s/n 347D532). audrey carries its own clone of this repo.
- **Second UE (B210 control experiments, runs on the workstation):** `compose-ue-b210.yaml`.

The sanctioned paths are this directory's compose file invoked explicitly with `--env-file`, or the root include (`ACTIVE_CONFIG=config4-n46-5500 docker compose up -d ...`). If another scenario's stack is up first, clear it with `docker rm -f <names>` + `docker network prune -f`, not compose down.

## ⚠ REAL RF — safety gate

The gNB transmits the instant `nr-softmodem` starts. Before `up`: antenna (or attenuator/load) on the X300 TX/RX port, the n46 5.5 GHz PA+LNA+BPF chain fitted at both ends, personnel clear. n46 is unlicensed U-NII spectrum shared with DFS radar and Wi-Fi — OAI does no DFS/LBT, so operate within your site authorization.

## Results

The measured results for this config (ratio sweep, Mode B three-tier, outdoor campaign) are not included in this repository. The n78-era validation of the parent config (60/30/10 both directions, the 8.5× no-slicing collapse control) is summarized in `../config4-ota-multi-upf-tdm/README.md`.
