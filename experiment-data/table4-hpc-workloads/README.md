# Table IV: HPC-grade workloads (Sec. V-E2)

Three sensor slices at once over the air, at a 40/50/10 allocation: eMBB-CL (camera frames labelled on the Campus
HPC cluster while a detector trains online there), eMBB-IQ (IQ recordings stored at the edge, signal reports computed
at the DOE LCF) and URLLC-RT (telemetry echoed at the Edge).

| file | what |
|---|---|
| `table4_hpc_workloads.csv` | the data: one row per 120 s trial (50 trials) |
| `make_table4.py` | `python3 make_table4.py`: prints Table IV and the latencies of Sec. V-E2, writes `table4_hpc_workloads.md` |

## Setup

Over the air: band n46, 40 MHz (106 PRB), USRP X300 at both ends, OAI gNB with SLED, Open5GS core with one UPF per
slice. Campus HPC: 2 x NVIDIA V100 for labelling (YOLO12x) and 2 x V100 for online training (YOLO12n); LCF: NERSC
Perlmutter. 120 s per trial, 50 trials that passed the run checks.

## CSV columns

| column | meaning |
|---|---|
| `trial` | `trial01` ... `trial50` |
| `cam_fps_sent` | eMBB-CL frames sent per second |
| `cam_annotated_frac` | annotated frames received back at the UE / frames sent |
| `cam_ul_mbps` | eMBB-CL delivered uplink at the UPF, Mb/s (over the camera's own duration) |
| `cam_rtt_p50_ms`, `cam_rtt_p95_ms` | measured application round trip (UE -> edge -> HPC -> UE), ms |
| `iq_sent`, `iq_acked`, `iq_lost` | IQ recordings sent, acknowledged by the server, lost |
| `iq_ul_mbps` | eMBB-IQ delivered uplink at the UPF, Mb/s |
| `iq_age_ack_p50_ms`, `iq_age_ack_p95_ms` | IQ capture -> server acknowledgement, ms |
| `tel_sent`, `tel_lost` | telemetry messages sent, lost |
| `tel_rtt_p95_ms`, `tel_rtt_mean_ms` | telemetry echo round trip, ms |
| `tel_ul_mbps` | URLLC-RT delivered uplink at the UPF, Mb/s |
| `cl_net_p95_ms`, `cl_infer_p95_ms` | eMBB-CL edge -> HPC network time and inference time per frame, 95th percentile, ms |
| `cl_composed_ms` | `tel_rtt_mean_ms + cl_net_p95_ms + cl_infer_p95_ms` |

## Notes

- Table IV is reproduced exactly: 60.3 fps / 99.9 % / 18.1 Mb/s; 0 % loss / 100 % / 25.6 Mb/s; 29 ms / 100 % / 0.4 Mb/s.
- The eMBB-CL latency in the text (81 ms) is composed (telemetry RTT mean + network p95 + inference p95 = 80.7 ms),
  not a measured end-to-end time; the measured application round trip is 149 ms p50 / 220 ms p95.
- The eMBB-IQ latencies in the text (285 ms capture to signal report, 165 ms upload) cannot be computed from these
  data: per-recording report timestamps were not kept. The nearest measured quantity is capture -> server
  acknowledgement, 216 ms p50 / 368 ms p95.

Raw trial folders (about 160 MB) are not in this repository.
