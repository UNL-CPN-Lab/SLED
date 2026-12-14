# Fig. 6: resource allocation policy (Sec. V-C1)

Per-slice uplink and downlink throughput over the air under five slice policies (eMBB-VA / eMBB-BT / URLLC-RT =
80/10/10, 60/30/10, 45/45/10, 30/60/10, 10/80/10), one UE with three sensor slices on the OAI gNB with SLED.

| file | what |
|---|---|
| `fig6_resource_allocation.csv` | the data: one row per pass, plus the two uplink capacity runs |
| `plot_fig6.py` | draws the figure from the CSV: `python3 plot_fig6.py` |
| `fig6_resource_allocation.pdf`, `.png` | the figure as printed in the paper |

## Setup

- Over the air: band n46, 40 MHz (106 PRB), 30 kHz SCS, TDD; USRP X300 at both ends; Open5GS core with one UPF per slice.
- Workloads: eMBB-VA camera frames with YOLO inference on the Campus HPC tier (paced at 1.10x the slice's measured
  ceiling, so the slice is always backlogged), eMBB-BT greedy iperf3 TCP, URLLC-RT 50 Hz telemetry (0.4 Mb/s uplink,
  echoed back).
- 120 s per pass; 50 uplink and 50 downlink passes per policy (2026-09-30 to 2026-10-02). Only passes that met the
  run checks (link up the whole pass, every generator ran to the end) are in the CSV.

## CSV columns

| column | meaning |
|---|---|
| `row_type` | `pass` (one 120 s pass) or `ul_capacity` (all three slices saturated, 60/30/10; gives the uplink capacity) |
| `policy` | eMBB-VA-eMBB-BT-URLLC-RT allocation in %, e.g. `60-30-10` |
| `direction` | `UL` or `DL` |
| `trial` | pass number within the policy (`trial01` ...), or `capacity1` / `capacity2` |
| `embb_va_mbps`, `embb_bt_mbps`, `urllc_rt_mbps` | delivered throughput of each slice, Mb/s |

Delivered, not offered: uplink = bytes received at the slice's UPF tunnel, downlink = bytes received at the UE, each
divided by the duration its own generator reports. URLLC-RT downlink = the telemetry echoes the UE received.

## Figure

Markers are the means over the 50 passes; bars are 95 % confidence intervals of the mean (Student t). The dashed
target is, in the uplink, the slice's share of the uplink symbols times the measured uplink capacity (49.7 Mb/s, mean
of the two capacity runs; the first slice also owns the 3-symbol special slot, so 60/30/10 gives 52.7/35.5/11.8 % of
the symbols), and in the downlink the ratio times 61.3 Mb/s. The script rounds each mean and standard deviation to
4 decimals before plotting, as the paper's pipeline did; the output is pixel-identical to the published figure.

Raw pass folders (gNB, UE, UPF and application logs; about 3 GB) are not in this repository.
