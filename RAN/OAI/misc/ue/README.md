# ue — Indoor OTA + RFSIM UE (bench / non-ROS)

UE-side tooling for **indoor OTA** (srsRAN Quectel-modem bench) and **RFSIM** (simulated
radio) testing, plus general link characterization. Non-ROS.

## Contents
- `docs/UE_SETUP.md` — indoor srsRAN 5G UE bring-up: Quectel RM530N-GL modem, QMI/mmcli,
  manual `wwan0` plumbing, troubleshooting.
- `scripts/`
  - `ulg.sh ulc.sh ulm.sh ulm2.sh ulf.sh ul_test.sh` — uplink throughput probes
    (single-flow ceilings + contended 3-slice splits; auto-detect live tunnel IPs).
  - `attach_retry.sh` — persistent attach loop (recreate the UE until 3 tunnels).
  - `app3_ota.sh` — 3-app scenario (telemetry + UDP-YOLO + iperf) concurrent over the link.
  - `yolo_push.sh` — UDP-YOLO throughput sweep (pacing × concurrency).
  - `5g-dhcp.sh` — modem / DHCP helper.
- `img/` — local image pools these scripts use (e.g. `yolo_imgs/`). **gitignored** (per-host).

## App layer
These scripts drive a shared application layer (senders/servers) that is not part of this repository.
