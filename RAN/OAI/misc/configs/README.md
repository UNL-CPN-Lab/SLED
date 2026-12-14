# configs/ — deployment scenarios

Every subdirectory here is a complete deployment scenario: compose files, gNB and UE confs, the slice policy, core config, launch scripts, and a README of its own. The working rule of this project is that experiments change *which directory you deploy*, never the code — and each scenario froze a proven combination before the next variable was introduced, so whenever something regresses you can fall back to the previous configuration, which is known to attach and pass traffic. That fallback property has paid for itself repeatedly during the attach campaigns.

## The scenarios at a glance

| config | radio | band / carrier | core | TDD (DL/UL) | clock | status |
|---|---|---|---|---|---|---|
| `config1-tdm` | rfsim (no radio) | n78 sim | single UPF | 7/2 | — | sim smoke rig |
| `config2-multi-upf-tdm` | rfsim | n78 sim | 3 UPFs, one per slice | 7/2 | — | sim + sliced core |
| `config3-ota-x300-tdm` | X300 OTA | n78 ≈3.61 GHz | single UPF | 7/2 | internal | first over-the-air; the n78 fallback for handset tests |
| `config4-ota-multi-upf-tdm` | X300 OTA | n78 ≈3.61 GHz | 3 UPFs | 7/2 | external (OctoClock) | the merge — works OTA in both directions |
| **`config4-n46-5500`** | X300 OTA | **n46 @ 5508.30 MHz** | 3 UPFs | **5/4 UL-heavy** | external / GPSDO outdoors | **LIVE — everything since August runs here** |
| `config5-b210-tdm` | B210 over USB | n78 ≈3.61 GHz | 3 UPFs | 7/2 | internal | second-UE and phone-bench experiments |

## What each configuration added, and why it exists

`config1-tdm` is where credit-TDM slicing was first proven: three slices at 60/30/10 in the RF simulator, IQ over TCP, zero hardware variables. Everything else inherits its scheduler settings. This scenario and the whole compose-plus-`.env` runner concept are Alan Subedi's original work from July 5.

`config2-multi-upf-tdm` added the per-slice UPF core — each slice terminates on its own UPF, which is what makes per-slice delivered bytes directly readable from the `ogstun` interface counters. That measurement architecture is the backbone of every throughput number in the paper, and it carried forward into every later scenario. Alan's Allowed-NSSAI fix that first got all three slices attaching lives here too.

`config3-ota-x300-tdm` took config1 onto real radios: X300s over 10 GbE, band n78 around 3.61 GHz, internal clocking. The early OTA attach debugging happened in this configuration. It stays relevant for one hard reason — n78 is the only band in this testbed a commercial handset can join (nothing ships standalone n46), so any phone demo must redeploy this configuration instead of the live n46 one.

`config4-ota-multi-upf-tdm` is config3 crossed with config2: over the air *and* the sliced core, on a shared OctoClock reference. Its own README calls it "the combination that actually works over the air for BOTH directions", which is exactly why it became the parent of the live config. Its launch scripts also auto-detect the X300 NIC and take it out of NetworkManager's hands — the defense against the NM-wipes-the-radio-IP failure that has bitten this fleet more than once.

`config4-n46-5500` is that parent retuned to band n46 at 5508.30 MHz — unlicensed spectrum, so the campaign can transmit at will — and it accumulated all the field wisdom of the August campaigns: the 25 MHz LO offset that frees the full 106-PRB carrier from the DC spur, the UL-heavy 5DL/4UL frame, zeroCorrelationZoneConfig 13, the PA/LNA/BPF gain pairings, GPSDO clocking for outdoor work, and the gpio softmodem binary kept as the actuation demo's rebuild artifact. Every ratio-sweep and three-tier result was produced from this directory. It is the live config: the running gNB mounts its `gnb.conf` and `slice_policy.json` directly.

`config5-b210-tdm` swaps the network-attached X300 UE for a USB B210 (`type=b200`) and carries the second-UE and phone-bench line — the PUCCH0-DTX-20 phone fix, the RF-B subdev selection, and the no-PA gain set.

## How deployment actually works — read this, not `.env`

The top-level `.env` file still says `ACTIVE_CONFIG=config1-tdm`; the only remaining consumer is `scripts/test-ratios.sh` (rfsim). Real deployments name the scenario explicitly, with `--env-file` supplying image names only:

    docker compose --env-file <repo>/.env -f configs/<scenario>/compose.yaml up -d

Policy changes on the live rig are a file edit plus `docker restart gnb` — never `docker compose down`, which wipes the core's subscriber state.

## Ground truths

The rig, not this folder, is the source of truth: field tunings land in the running configs first and were last synced to git on 2026-08-19. The rfsim configurations (config1, config2) need no radio and run anywhere, which keeps them the safe place to smoke-test scheduler changes before spending OTA time. On authorship: Alan Subedi built config1, config2 and the scenario-runner concept; config3 onward is Avhi — the July commits appear under the name "Apala", which is the same person.

## Design rule (2026-08-19)

config1 and config2 are the canonical truth: Alan Subedi's scheduler design and the slicing architecture. Scenarios 3, 4 and 5 are adaptations for different radio environments, and they may differ from the baseline **only** in radio-facing parameters — carrier frequency and band, gains and RF-chain settings, TDD pattern, clocking, and radio addressing. The scheduler mode (`mode.env`), the slice policy shape and its canonical 60/30/10 resting state, the NSSAI definitions, and the core slice provisioning follow the baseline everywhere. Slice ratios are an experiment variable that scripts may change during a run (`set_ratio_and_attach.sh`), but configs are committed at the canonical resting state. Slot redistribution is the scheduler's job and only applies to slots a slice genuinely is not using — floors are honoured whenever a slice is backlogged.
