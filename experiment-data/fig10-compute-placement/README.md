# Fig. 10: compute placement (Sec. V-E1)

eMBB-VA end-to-end latency, frame rate and throughput when the camera's inference runs at the Edge (GPU at the base
station), on the Campus HPC cluster, or at the DOE Leadership Computing Facility (LCF), over the air at a 60/30/10
policy (eMBB-VA / eMBB-BT / URLLC-RT). eMBB-BT and URLLC-RT terminate at the Edge in every run.

| file | what |
|---|---|
| `fig10_compute_placement.csv` | the data: one row per 120 s pass |
| `plot_fig10.py` | draws the figure: `python3 plot_fig10.py` (as printed) or `python3 plot_fig10.py --unrounded` |
| `fig10_compute_placement.pdf`, `.png` | the figure: the values as printed in the paper, drawn in its style (the script is a re-drawing, not the one that made the published artwork) |

## Setup

- Over the air: band n46, 40 MHz (106 PRB), USRP X300 at both ends, OAI gNB with SLED, Open5GS core.
- Tiers: Edge = NVIDIA RTX A2000 at the base station; Campus = HPC cluster with NVIDIA V100 GPUs; LCF = NERSC
  Perlmutter with NVIDIA A100 GPUs. The inference server is YOLO on GPU; frames reach a remote tier through the
  core over the campus or wide-area network.
- 120 s per pass; 52 uplink and 52 downlink passes per tier. Only passes that met the run checks are in the CSV.

## CSV columns

| column | meaning |
|---|---|
| `tier` | `Edge`, `Campus` or `LCF` |
| `direction` | `UL` or `DL` pass |
| `trial` | `trial01` ... `trial52` |
| `embb_va_mbps`, `embb_bt_mbps`, `urllc_rt_mbps` | delivered throughput, Mb/s (UL at the UPF, DL at the UE, each over its generator's own duration; URLLC-RT DL = echoes received) |
| `ran_rtt_p95_ms` | URLLC-RT telemetry round trip, 95th percentile over the pass (UL passes) |
| `network_p95_ms` | edge-to-tier network time per frame, 95th percentile (UL passes; 0 at the Edge) |
| `inference_p95_ms` | GPU inference time per frame, 95th percentile (UL passes) |
| `fps` | frames processed per second by the inference server (UL passes) |
| `frames_back_pct` | annotated frames received back at the UE / frames sent, % |

## Figure

(a) latency = RAN RTT p95 + network p95 + inference p95, stacked (a composed latency, not a measured end-to-end
time); (b) frames per second; (c) eMBB-VA UL and DL throughput. Values are means over the passes. As printed, the
RAN RTT is rounded to whole ms, the other latency parts and the throughput to 0.1, and the frame rate down to a whole
frame (67 / 90 / 89 for 67.8 / 90.0 / 89.7 fps); `--unrounded` draws the plain means (53.2 / 41.4 / 95.8 ms instead
of 53.5 / 41.6 / 96.2 ms).

Raw pass folders (about 2 GB) are not in this repository.
