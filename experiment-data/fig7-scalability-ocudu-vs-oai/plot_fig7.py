#!/usr/bin/env python3
"""Fig. 7: per-slice allocation (Alc, %) and achieved UL / DL throughput for one UE with N = 3, 5, 7 sensor slices,
OCUDU gNB (blue) and OAI gNB (red), RF simulation.

    python3 plot_fig7.py               -> fig7_scalability_ocudu_vs_oai.pdf / .png next to this file
    python3 plot_fig7.py --as-printed  -> the first submitted version: OAI runs finished by 2026-11-06 06:09 (n = 24/23/23)

Input: fig7_scalability_ocudu_vs_oai.csv (this folder), one row per run, slice and direction. Throughput is per
simulated second (Mb/s of the simulated 40 MHz cell), UDP, 1472 B datagrams, every slice backlogged; UL is counted at the
gNB MAC, DL at the UE. Bars are the mean over the runs of each N (OCUDU n = 50/36/36, OAI n = 35/35/35),
rounded to 0.001 Mb/s as in the paper's pipeline (it decides one label: OCUDU N = 7 SL2 UL 11.7495 -> 11.8).
Dashed tick per bar: the slice's theoretical limit = allocation x the cell's UDP payload ceiling at 256QAM, one line for
both stacks: per direction the larger of the two cells' ceilings (tbs_limits.py, TS 38.214 5.1.3.2, every slot full,
no HARQ retransmission): UL 88.0 Mb/s (OAI's 13-symbol PUSCH), DL 114.2 Mb/s (OCUDU's 5 full slots + special-slot PDSCH).
"""
import csv
import datetime
import os
import statistics as st
import sys

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt                       # noqa: E402
from matplotlib.lines import Line2D                   # noqa: E402
from matplotlib.patches import Patch                  # noqa: E402

matplotlib.rcParams['pdf.fonttype'] = 42              # embed TrueType fonts (no Type 3)
matplotlib.rcParams['ps.fonttype'] = 42

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from tbs_limits import MCS, SYSTEMS, TOP_MCS, tbs    # noqa: E402

AS_PRINTED = '--as-printed' in sys.argv[1:]
CUTOFF = datetime.datetime(2026, 11, 6, 6, 9, 0)

rows = list(csv.DictReader(open(os.path.join(HERE, 'fig7_scalability_ocudu_vs_oai.csv'))))
if AS_PRINTED:
    rows = [r for r in rows if r['stack'] != 'OAI' or datetime.datetime.fromisoformat(r['finished_local']) <= CUTOFF]

# mean per (stack, N, direction, slice); allocation per slice
val, alloc = {}, {}
for r in rows:
    if r['mbps'] != '':
        val.setdefault((r['stack'], int(r['N']), r['direction'].lower(), int(r['slice'][2:]) - 1), []).append(float(r['mbps']))
    alloc.setdefault((r['stack'], int(r['N']), int(r['slice'][2:]) - 1), int(r['allocation_pct']))
mean = {k: round(st.mean(v), 3) for k, v in val.items()}   # the paper's pipeline aggregated to 0.001 Mb/s first
runs = {(s, n): len({r['trial'] for r in rows if r['stack'] == s and int(r['N']) == n}) for s in ('OCUDU', 'OAI')
        for n in (3, 5, 7)}


def ceiling(system, d):     # UDP payload ceiling of one cell, Mb/s
    bits = sum(k * tbs(106, sym, oh, *MCS['qam256'][TOP_MCS['qam256']]) for k, sym, oh in SYSTEMS[system][d])
    return bits / 5e-3 / 1e6 * 1472 / 1507


LIMIT = {d: max(ceiling('OCUDU', d), ceiling('OAI-nosp', d)) for d in ('ul', 'dl')}
Ns = sorted({n for (s, n, d, i) in mean if s == 'OCUDU'})

BLUE, RED = '#1f6fd8', '#d62728'
XLIM = {'ul': (0, 54, [0, 20, 40]), 'dl': (0, 75, [0, 20, 40, 60])}
FS = dict(tick=7, ylab=7, title=7.5, value=4.5, xlab=7, legend=7.5, group=7.5)   # pt; one IEEE column
fig, axes = plt.subplots(1, 2, figsize=(3.5, 4.0), sharey=True)
h = 0.38   # bar height; the two bars of a slice sit at y - h/2 (OCUDU) and y + h/2 (OAI)
for ax, d, title in ((axes[0], 'ul', 'UL'), (axes[1], 'dl', 'DL')):
    y = 0
    ticks, labels, seps = [], [], []
    for bi, n in enumerate(Ns):
        for i in range(n):
            a = alloc[('OCUDU', n, i)]
            bars = [(y - h / 2, mean[('OCUDU', n, d, i)], BLUE)]
            if ('OAI', n, d, i) in mean:
                bars.append((y + h / 2, mean[('OAI', n, d, i)], RED))
            for yy, v, col in bars:
                tick = a / 100 * LIMIT[d]
                ax.barh(yy, v, height=h * 0.95, color=col, zorder=2)
                ax.text(max(v, tick) + XLIM[d][1] * 0.012, yy, '%.1f' % v, va='center', ha='left', fontsize=FS['value'],
                        color=col, fontweight='bold')
                ax.plot([tick, tick], [yy - h / 2, yy + h / 2], ls='--', color='black', lw=0.7, zorder=3)
            ticks.append(y)
            labels.append('SL%d (%d%%)' % (i + 1, a))
            y += 1
        if bi < len(Ns) - 1:
            seps.append(y - 0.5 + 0.3)
            y += 0.6
    for s in seps:
        ax.axhline(s, color='#9A9A9A', lw=0.7)
    ax.spines['top'].set_visible(False)
    ax.spines['right'].set_visible(False)
    ax.set_title(title, fontsize=FS['title'], fontweight='bold')
    ax.set_xlim(XLIM[d][0], XLIM[d][1])
    ax.set_xticks(XLIM[d][2])
    ax.tick_params(axis='x', labelsize=FS['tick'])
    ax.tick_params(axis='y', labelsize=FS['ylab'])
    ax.grid(axis='x', color='0.9', lw=0.5, zorder=0)
    ax.set_axisbelow(True)
    ax.set_yticks(ticks)
    ax.set_yticklabels(labels)
axes[0].set_ylim(-0.7, y - 0.3)
axes[0].invert_yaxis()
y = 0
for n in Ns:   # "N = k" group labels at the left
    axes[0].text(-0.74, y + (n - 1) / 2, 'N = %d' % n, transform=axes[0].get_yaxis_transform(), rotation=90,
                 va='center', ha='center', fontsize=FS['group'])
    y += n + 0.6
fig.legend(handles=[Patch(color=BLUE, label='OCUDU'), Patch(color=RED, label='OAI'),
                    Line2D([0], [0], ls='--', color='black', label='Theoretical limit')],
           loc='upper center', ncol=3, fontsize=FS['legend'], frameon=False, bbox_to_anchor=(0.55, 1.01),
           handlelength=1.6, columnspacing=1.2)
fig.tight_layout(rect=(0.035, 0.03, 1, 0.965), w_pad=0.4)
p0, p1 = axes[0].get_position(), axes[1].get_position()   # one shared x label under both panels
fig.text((p0.x0 + p1.x1) / 2, p0.y0 - 0.055, 'Throughput (Mb/s)', ha='center', va='top', fontsize=FS['xlab'])
out = os.path.join(HERE, 'fig7_scalability_ocudu_vs_oai' + ('_as_printed' if AS_PRINTED else ''))
fig.savefig(out + '.png', dpi=400, bbox_inches='tight', pad_inches=0.03)
fig.savefig(out + '.pdf', bbox_inches='tight', pad_inches=0.03)
print('wrote', os.path.basename(out) + '.png', os.path.basename(out) + '.pdf')
print('limit lines (Mb/s):', {d: round(v, 1) for d, v in LIMIT.items()})
print('runs per N:', {f'{s} N={n}': c for (s, n), c in runs.items()})
