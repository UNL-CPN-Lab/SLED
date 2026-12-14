#!/usr/bin/env python3
"""Fig. 8: two-slice downlink eMBB-VA frame latency (a) and frames delivered (b) as the eMBB-BT offered load increases,
network slicing (NS), ORANSlice and sensor slicing (SL); DL, 70/30, eMBB-VA at 52 fps.

    python3 plot_fig8.py          -> fig8_two_slice_ns_oranslice_sl.pdf / .png next to this file

Input: fig8_two_slice_ns_oranslice_sl.csv (this folder), one row per scheme, trial and 8 s eMBB-BT step (50 trials per
scheme, 13 steps of 0, 5, ..., 60 Mb/s). Each point is the mean over the 50 trials of the per-trial step value (median
eMBB-VA frame latency, % of eMBB-VA frames delivered), rounded to 4 decimals as in the paper's pipeline. The 95 %
confidence intervals of the mean (Student t, n - 1 dof) are drawn as in the published figure: thin bars in the line
colour, hidden under the markers at every point.
"""
import csv
import math
import os
import statistics as st

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt                       # noqa: E402
from matplotlib.lines import Line2D                   # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
RATES = [float(r) for r in range(0, 65, 5)]
XI = list(range(len(RATES)))
SCHEMES = ['NS', 'ORANSlice', 'SL']                   # drawing and legend order
LABEL = {'NS': 'Network Slicing (NS)', 'ORANSlice': 'ORANSlice', 'SL': 'Sensor Slicing (SL)'}
COL = {'NS': '#1F5FBF', 'ORANSlice': '#7A7A7A', 'SL': '#D62728'}
MK = {'NS': '^', 'ORANSlice': 's', 'SL': 'o'}
Z = {'NS': 2, 'ORANSlice': 3, 'SL': 4}
T95 = {50: 2.0095752371292397}                        # Student t (0.975, n - 1 dof)

rows = list(csv.DictReader(open(os.path.join(HERE, 'fig8_two_slice_ns_oranslice_sl.csv'))))


def r4(x):
    return float('%.4f' % x)                          # 4 decimals, as the paper's pipeline stored them


def stats(scheme, rate, col):
    v = [float(r[col]) for r in rows if r['scheme'] == scheme and float(r['bt_offered_mbps']) == rate]
    m, n = st.mean(v), len(v)
    h = T95.get(n, 2.0) * st.stdev(v) / math.sqrt(n)
    return r4(m), r4(m - h), r4(m + h), n


S = {}
for s in SCHEMES:
    lat = [stats(s, x, 'va_latency_p50_ms') for x in RATES]
    dlv = [stats(s, x, 'va_delivered_pct') for x in RATES]
    S[s] = dict(lat=[v[0] for v in lat], lat_lo=[v[1] for v in lat], lat_hi=[v[2] for v in lat],
                dlv=[v[0] for v in dlv], dlv_lo=[v[1] for v in dlv], dlv_hi=[v[2] for v in dlv], n=[v[3] for v in lat])

plt.rcParams.update({'font.size': 8, 'axes.linewidth': 0.6, 'xtick.major.width': 0.6, 'ytick.major.width': 0.6,
                     'xtick.minor.width': 0.4, 'ytick.minor.width': 0.4, 'xtick.labelsize': 7, 'ytick.labelsize': 7,
                     'legend.fontsize': 7, 'pdf.fonttype': 42, 'ps.fonttype': 42,   # embed TrueType fonts (no Type 3)
                     'axes.spines.top': False, 'axes.spines.right': False})


def ci_bars(ax, s, y, log):
    lo = [max(m - l, 0.0) for m, l in zip(S[s][y], S[s][y + '_lo'])]
    hi = [max(h - m, 0.0) for m, h in zip(S[s][y], S[s][y + '_hi'])]
    if log:                                           # log axis: never below 0
        lo = [min(l, m * 0.999) for l, m in zip(lo, S[s][y])]
    ax.errorbar(XI, S[s][y], yerr=[lo, hi], fmt='none', ecolor=COL[s], elinewidth=0.6, capsize=1.4, capthick=0.6,
                zorder=Z[s], clip_on=False)


fig, (a1, a2) = plt.subplots(2, 1, figsize=(3.5, 2.8), sharex=True, gridspec_kw=dict(height_ratios=[1.35, 1]))
for s in SCHEMES:
    a1.plot(XI, S[s]['lat'], color=COL[s], lw=1.2, zorder=Z[s], marker=MK[s], ms=3.0)
    a2.plot(XI, S[s]['dlv'], color=COL[s], lw=1.2, clip_on=False, zorder=Z[s], marker=MK[s], ms=3.0)
    ci_bars(a1, s, 'lat', log=True)
    ci_bars(a2, s, 'dlv', log=False)
a1.set_yscale('log')
a1.set_ylim(1, 1e4)
a1.grid(alpha=0.3, lw=0.5, which='major', axis='y')
a2.set_ylim(0, 121)
a2.set_yticks([0, 25, 50, 75, 100])
a2.grid(alpha=0.3, lw=0.5, axis='y')
a2.set_xlim(-0.5, len(RATES) - 0.5)
a2.set_xticks(XI)
a2.set_xticklabels(['%g' % r for r in RATES])
a2.set_xlabel('eMBB-BT offered load (Mb/s)', fontsize=8)
a1.set_ylabel('eMBB-VA frame\nlatency (ms)')
a2.set_ylabel('eMBB-VA frames\ndelivered (%)')
for ax, t in ((a1, '(a)'), (a2, '(b)')):
    ax.text(1.0, 1.0, t, transform=ax.transAxes, fontsize=8, va='top', ha='right', fontweight='bold')
handles = [Line2D([], [], color=COL[s], marker=MK[s], ms=3.5, lw=1.2, label=LABEL[s]) for s in SCHEMES]
a2.legend(handles=handles, frameon=False, loc='lower left', bbox_to_anchor=(0.0, 0.0), ncol=2, handlelength=1.6,
          columnspacing=0.8, handletextpad=0.4, borderaxespad=0.15, fontsize=6.3)
fig.align_ylabels([a1, a2])
fig.tight_layout(pad=0.25, h_pad=0.4)
for ext, kw in (('png', dict(dpi=300)), ('pdf', {})):
    out = os.path.join(HERE, f'fig8_two_slice_ns_oranslice_sl.{ext}')
    fig.savefig(out, **kw)
    print('wrote', os.path.relpath(out, HERE))
for s in SCHEMES:
    print(f"{LABEL[s]:21s} n = {min(S[s]['n'])}; latency (ms) {' '.join(f'{v:.1f}' for v in S[s]['lat'])}")
    print(f"{'':21s} delivered (%) {' '.join(f'{v:.0f}' for v in S[s]['dlv'])}")
