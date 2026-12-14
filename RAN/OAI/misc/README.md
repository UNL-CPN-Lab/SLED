# SLED — OTA 5G network slicing with multi-tier compute

An OpenAirInterface 5G SA testbed that does credit-TDM network slicing over the air on band n46 (5.5 GHz, USRP X300s), carries a real robotic application across the slices (camera → YOLO inference → actuation, plus robot telemetry), and places the inference on any of three compute tiers — a local A2000, the campus HCC cluster (V100), or NERSC Perlmutter (A100) — behind one unchanged radio.This file is the map.

## Layout

| directory | what it holds |
|---|---|
| `configs/` | the deployment scenarios — config1/2 are Alan Subedi's canonical rfsim baseline, config3–5 adapt it to real radios and bands; `config4-n46-5500` is the live config. Doctrine and per-scenario rationale in its README |
| `core-config/` | legacy shared Open5GS core — superseded by per-scenario cores, kept as the documented ancestor of the per-slice-subnet design |
| `dockerfiles/`, `full-build.sh`, `quick-build.sh` | image builds — `full-build.sh` compiles the repository root (the OAI source tree) into a fresh gNB image via `dockerfiles/Dockerfile.gnb`, `quick-build.sh` is the incremental ninja loop for scheduler edits |
| `scripts/` | test utilities: the rfsim acceptance test (`testbed-health.sh`), ratio validation, tunnel-wait helper, registry push |
| `ue/` | the Quectel-modem handset bench: n78 modem bring-up docs and UE-side test scripts |
| `ran/` | provenance of the production scheduler source: the exact tree inside the `v2.1-tdm` images (credit-TDM v8.5.0 — built from a commit that exists in no repo history) now lives at the repository root; `as-built-ue/` holds the one UE-only file difference, and `vs-vanilla/` documents the 2,525-line diff against upstream OAI, file by file. Scheduler changes start at the repository root |

Deployment is always explicit: `docker compose --env-file .env -f configs/<scenario>/compose.yaml up -d`. The `.env` `ACTIVE_CONFIG` switcher is legacy.

## The three-machine fleet

The workstation runs gNB + core + edge GPU; `audrey` is the UE host (X300 s/n 347D532); `avhi` is the former outdoor gNB host. Fleet machines carry rsync-managed copies, not git checkouts — hosts are identified by machine-id, never by IP. Access details live in `ue_inventory.txt`, deliberately outside this repo.

## Big binary, not included

`configs/config4-n46-5500/nr-uesoftmodem-gpio` (46 MB) is the GPIO-patched UE binary and the sole rebuild path for the actuation demo image. It is not included in this repository — only its source change is, in `ran/as-built-ue/`.

## History

The repo consolidated several research generations: an early byte-budget line, an rfsim hard-isolation line (FDM + UL slot-filter, retired 2026-08-19), and the surviving credit-TDM SLED line. The retired generations' code, configs, and deployment stacks were removed from the branch tip in the 2026-08-19 cleanup and live on in git history; `origin/alan/oai-slicing-v8.2.0` holds the FDM reference and `ul-weighted-slice-prototype` holds the validated cross-UE UL enforcement prototype. Authorship: commits under "Apala" are Avhi under an earlier identity; Alan Subedi built the scenario-runner foundation.
