#!/usr/bin/env python3
"""Table IV: HPC-grade workloads at a 40/50/10 allocation (eMBB-CL / eMBB-IQ / URLLC-RT), and the latencies Sec. V-E2
quotes.

    python3 make_table4.py        -> prints the table and the latencies; writes table4_hpc_workloads.md here

Input: table4_hpc_workloads.csv (this folder), one row per 120 s over-the-air trial (50 trials).
  eMBB-CL  (Campus HPC)  measured = camera frames sent per second; delivered = annotated frames back / frames sent;
                         UL = delivered at the UPF / camera duration
  eMBB-IQ  (LCF)         measured = recordings lost / sent; delivered = acknowledged / sent; UL as above
  URLLC-RT (Edge)        measured = telemetry echo RTT p95; delivered = echoes received / sent; UL as above
Means over the trials; loss and delivery ratios are pooled over all trials.
The eMBB-CL latency in the text (81 ms) is composed: telemetry RTT mean + network p95 (edge -> HPC) + inference p95.
The eMBB-IQ latencies in the text (285 ms capture to signal report, 165 ms upload) cannot be computed from these data:
no per-recording report timestamps were kept. The nearest measured quantity, capture -> server acknowledgement, is printed.
"""
import csv
import os
import statistics as st

HERE = os.path.dirname(os.path.abspath(__file__))
R = list(csv.DictReader(open(os.path.join(HERE, 'table4_hpc_workloads.csv'))))
m = lambda c: st.mean(float(r[c]) for r in R)
s = lambda c: sum(float(r[c]) for r in R)

iq_sent, iq_acked, iq_lost = s('iq_sent'), s('iq_acked'), s('iq_lost')
tel_sent, tel_lost = s('tel_sent'), s('tel_lost')
pct = lambda x: f'{x:.1f}'.rstrip('0').rstrip('.') if abs(x - 100) < 0.05 else f'{x:.1f}'
rows = [
    ('eMBB-CL', 'Campus HPC', '60 fps', f"{m('cam_fps_sent'):.1f} fps", f"{100 * m('cam_annotated_frac'):.1f}",
     f"{m('cam_ul_mbps'):.1f}"),
    ('eMBB-IQ', 'LCF', '0% loss', f'{100 * iq_lost / iq_sent:.0f}% loss', pct(100 * iq_acked / iq_sent),
     f"{m('iq_ul_mbps'):.1f}"),
    ('URLLC-RT', 'Edge', '<=30 ms', f"{m('tel_rtt_p95_ms'):.0f} ms", pct(100 * (tel_sent - tel_lost) / tel_sent),
     f"{m('tel_ul_mbps'):.1f}"),
]
L = [f'Table IV (mean over {len(R)} trials)', '',
     '| Slice | Compute location | Required | Measured | Delivered (%) | UL (Mbps) |', '|---|---|---|---|---:|---:|']
L += ['| ' + ' | '.join(r) + ' |' for r in rows]
L += ['', 'Latencies quoted in Sec. V-E2 (ms, mean over trials):', '',
      f"- eMBB-CL composed (telemetry RTT mean + network p95 + inference p95): {m('cl_composed_ms'):.1f}"
      f" = {m('tel_rtt_mean_ms'):.1f} + {m('cl_net_p95_ms'):.1f} + {m('cl_infer_p95_ms'):.1f}",
      f"- eMBB-CL measured application round trip: p50 {m('cam_rtt_p50_ms'):.1f}, p95 {m('cam_rtt_p95_ms'):.1f}",
      f"- eMBB-IQ capture -> server acknowledgement: p50 {m('iq_age_ack_p50_ms'):.1f}, p95 {m('iq_age_ack_p95_ms'):.1f}"
      ' (the text\'s 285 ms and 165 ms are not computable from these data)',
      f"- URLLC-RT echo RTT p95: {m('tel_rtt_p95_ms'):.1f}",
      f'- eMBB-IQ recordings: {iq_sent:.0f} sent, {iq_acked:.0f} acknowledged, {iq_lost:.0f} lost; '
      f'telemetry: {tel_sent:.0f} sent, {tel_lost:.0f} lost']
open(os.path.join(HERE, 'table4_hpc_workloads.md'), 'w').write('\n'.join(L) + '\n')
print('\n'.join(L))
print('wrote table4_hpc_workloads.md')
