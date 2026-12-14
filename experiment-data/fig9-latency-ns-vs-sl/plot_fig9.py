#!/usr/bin/env python3
"""Fig. 9: latency of each application under network slicing (NS) and sensor slicing (SL) as the eMBB-BT load increases.

    python3 plot_fig9.py          -> fig9_latency_ns_vs_sl.pdf / .png next to this file

Input: fig9_latency_ns_vs_sl.csv (this folder), one row per UE placement, scheme, trial and 8 s eMBB-BT step (50 trials
per placement and scheme, 13 steps), with the per-trial median one-way radio latency of each application and direction.
Each point is the mean over the trials of the per-trial median, rounded to 4 decimals as in the paper's pipeline; a
trial with no delivered message (empty cell) is left out of the mean. A point with no delivered message in any trial
is drawn as an "x" on the top edge of its panel. Rows: homogeneous / heterogeneous UEs; columns: applications; colour:
scheme; solid line + filled circle: DL; dashed line + open square: UL. The value at 60 Mb/s is printed next to the
point where it fits (labels that would overlap a line, a marker or another label are left out).
The published figure uses Liberation Sans; without it matplotlib falls back to another sans-serif font.
"""
import csv
import math
import os
import statistics as st

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt                       # noqa: E402
from matplotlib import font_manager                   # noqa: E402
from matplotlib.lines import Line2D                   # noqa: E402

for _f in font_manager.findSystemFonts():             # register Liberation Sans even if the font cache predates it
    if os.path.basename(_f).startswith('LiberationSans-'):
        font_manager.fontManager.addfont(_f)

HERE = os.path.dirname(os.path.abspath(__file__))
PLACEMENTS = ['homo', 'hetero']
ROW_LABEL = ['Homogeneous', 'Heterogeneous']
APPS = ['eMBB-VA', 'eMBB-LD', 'mMTC-MSG', 'URLLC-RT']
COLUMN = {'eMBB-VA': 'embb_va', 'eMBB-LD': 'embb_ld', 'mMTC-MSG': 'mmtc_msg', 'URLLC-RT': 'urllc_rt'}
XS = [float(x) for x in range(0, 65, 5)]             # total eMBB-BT load, Mb/s
COL = {'NS': '#1F5FBF', 'SL': '#D62728'}
GREY, SPINE, GRID = '#6B6B6B', '#BDBDBD', '#E6E6E6'
YLO, YHI = 1.0, 1.0e4

rows = list(csv.DictReader(open(os.path.join(HERE, 'fig9_latency_ns_vs_sl.csv'))))
V = {}                                                # (placement, dir, scheme, app, x) -> mean of per-trial p50, or None
for pl in PLACEMENTS:
    for sch in ('NS', 'SL'):
        sub = [r for r in rows if r['ue_placement'] == pl and r['scheme'] == sch]
        for app in APPS:
            for dr in ('dl', 'ul'):
                c = f'{COLUMN[app]}_{dr}_p50_ms'
                for x in XS:
                    v = [float(r[c]) for r in sub if float(r['bt_load_mbps']) == x and r[c] != '']
                    V[(pl, dr, sch, app, x)] = float('%.4f' % st.mean(v)) if v else None

plt.rcParams.update({
    'font.family': 'sans-serif', 'font.sans-serif': ['Liberation Sans', 'Arial', 'Helvetica', 'DejaVu Sans'],
    'font.size': 7, 'pdf.fonttype': 42, 'ps.fonttype': 42,          # embed TrueType fonts (no Type 3)
    'axes.linewidth': 0.6, 'xtick.major.width': 0.6, 'ytick.major.width': 0.6, 'xtick.major.size': 2.5,
    'ytick.major.size': 2.5, 'xtick.color': '#444444', 'ytick.color': '#444444', 'xtick.labelsize': 6.5,
    'ytick.labelsize': 6.5,
})


def fmt(v):
    if v is None:
        return 'none'
    if v >= 1000:
        return f'{v / 1000:.1f} s'
    if v >= 100:
        return f'{v:.0f}'
    return f'{v:.1f}'


def _ov(a, b):
    return not (a[2] <= b[0] or b[2] <= a[0] or a[3] <= b[1] or b[3] <= a[1])


class Placer:
    """Greedy value-label placement in display coordinates; drops labels that collide."""

    def __init__(self, fig, fs, mk_pt, off_pt, right_slack_pt, top_over_pt, fig_pad_pt):
        self.fig, self.fs, self.mk_pt, self.off_pt = fig, fs, mk_pt, off_pt
        self.right_slack_pt, self.top_over_pt, self.fig_pad_pt = right_slack_pt, top_over_pt, fig_pad_pt
        self.boxes, self.markers, self.cands, self.dropped, self.extra_boxes, self.lines = [], [], [], [], [], []

    def block(self, artist):
        self.fig.canvas.draw()
        bb = artist.get_window_extent(self.fig.canvas.get_renderer())
        self.extra_boxes.append((bb.x0, bb.y0, bb.x1, bb.y1))

    def line(self, ax, xs, ys):
        self.lines.append((ax, list(xs), list(ys)))

    def marker(self, ax, x, y):
        self.markers.append((ax, x, y))

    def add(self, priority, ax, x, y, text, color, prefs, tag):
        self.cands.append((priority, ax, x, y, text, color, prefs, tag))

    def run(self):
        self.fig.canvas.draw()
        r = self.fig.canvas.get_renderer()
        dpi = self.fig.dpi
        mk = self.mk_pt * dpi / 72
        mboxes = []
        for ax, x, y in self.markers:
            px, py = ax.transData.transform((x, y))
            mboxes.append((ax, x, y, (px - mk, py - mk, px + mk, py + mk)))
        samples = []                                  # every drawn line segment, sampled in log y
        for ax, xs, ys in self.lines:
            for (x0, y0), (x1, y1) in zip(zip(xs, ys), zip(xs[1:], ys[1:])):
                for k in range(41):
                    f = k / 40
                    xx = x0 + f * (x1 - x0)
                    yy = 10 ** (math.log10(y0) + f * (math.log10(y1) - math.log10(y0)))
                    samples.append(tuple(ax.transData.transform((xx, yy))))
        self.boxes.extend(self.extra_boxes)
        for pri, ax, x, y, text, color, prefs, tag in sorted(self.cands, key=lambda c: -c[0]):
            ok = False
            for p in prefs:
                o = self.off_pt
                off = {'above': (0, o), 'below': (0, -o), 'left': (-o - 1.3, 0), 'right': (o + 0.8, 0)}[p]
                va = {'above': 'bottom', 'below': 'top', 'left': 'center', 'right': 'center'}[p]
                ha = {'left': 'right', 'right': 'left'}.get(p, 'center')
                t = ax.annotate(text, (x, y), xytext=off, textcoords='offset points', ha=ha, va=va, fontsize=self.fs,
                                color=color, annotation_clip=False, zorder=6)
                bb = t.get_window_extent(r)
                box = (bb.x0 - 1, bb.y0 - 0.5, bb.x1 + 1, bb.y1 + 0.5)
                axbb = ax.get_window_extent(r)
                clash = any(_ov(box, b) for b in self.boxes)
                clash |= any(_ov(box, mb) for (a2, x2, y2, mb) in mboxes if not (a2 is ax and x2 == x and y2 == y))
                pt = dpi / 72
                clash |= any(box[0] + pt <= sx <= box[2] - pt and box[1] + pt <= sy <= box[3] - pt for sx, sy in samples)
                clash |= box[0] < axbb.x0 - 2 or box[2] > axbb.x1 + (self.right_slack_pt if p == 'right' else 3.5) * pt
                fbb = self.fig.bbox
                fp = self.fig_pad_pt * pt
                clash |= box[2] > fbb.x1 - fp or box[0] < fbb.x0 + fp or box[3] > fbb.y1 - fp
                clash |= box[3] > axbb.y1 + self.top_over_pt(ax) * pt or box[1] < axbb.y0
                if clash:
                    t.remove()
                    continue
                self.boxes.append(box)
                ok = True
                break
            if not ok:
                self.dropped.append(tag)


# ---- layout (7.0 x 3.4 in, outer padding 0.02 in, measured from the text extents)
W, H, PAD = 7.0, 3.4, 0.02
F_ANN, F_TICK, F_EXP, F_LAB, F_TITLE, F_LEG = 9.5, 10.5, 10.5, 16.0, 15.5, 15.0
F_XT, F_ROW, ROW_GAP_PT = 12.0, 11.5, 6.0
GAPX, GAPY = 0.085, 0.115
LW, MS, UL_MS, UL_MEW, X_MS = 1.35, 3.3, 2.4, 0.8, 3.8
XL = (-2.2, 77.0)
XLAB = 'eMBB-BT load (Mb/s)'
fig = plt.figure(figsize=(W, H))
r_ = fig.canvas.get_renderer()
pt = 1 / 72


def _ext(txt, size, rot=0):
    t = fig.text(0, 0, txt, fontsize=size, rotation=rot)
    bb = t.get_window_extent(r_)
    t.remove()
    return bb.width / fig.dpi, bb.height / fig.dpi


w10, h10 = _ext('10', F_TICK)
wexp, hexp = _ext('4', F_EXP)
tick_w = w10 + wexp + 0.2 * pt
ylab_w = _ext('Latency (ms)', F_LAB, 90)[0]
row_w = max(_ext(l_, F_ROW, 90)[0] for l_ in ROW_LABEL)
xt_h = _ext('60', F_XT)[1]
xl_h = _ext(XLAB, F_LAB)[1]
ti_h = _ext('URLLC-RT', F_TITLE)[1]
leg_h = _ext('Uplink (UL)', F_LEG)[1]
TICKLEN, TICKPAD = 2.2 * pt, 1.5 * pt
left = PAD + row_w + ROW_GAP_PT * pt + ylab_w + 2.0 * pt + tick_w + TICKPAD + TICKLEN
bottom = PAD + xl_h + 1.5 * pt + xt_h + TICKPAD + TICKLEN
TITLE_PAD = (F_ANN + 0.5) * pt
top = PAD + leg_h + 2.0 * pt + ti_h + TITLE_PAD
aw = (W - left - PAD - 3 * GAPX) / 4
ah = (H - top - bottom - GAPY) / 2
axes = [[fig.add_axes([(left + c * (aw + GAPX)) / W, (bottom + (1 - r) * (ah + GAPY)) / H, aw / W, ah / H])
         for c in range(4)] for r in range(2)]
for r in range(2):
    for c in range(4):
        ax = axes[r][c]
        ax.set_yscale('log')
        ax.set_ylim(YLO, YHI)
        ax.set_xticks([0, 30, 60])
        ax.set_yticks([1, 10, 100, 1000, 10000])
        ax.yaxis.set_minor_locator(matplotlib.ticker.NullLocator())
        ax.grid(axis='y', color=GRID, lw=0.6, zorder=0)
        ax.set_axisbelow(True)
        for s in ('top', 'right'):
            ax.spines[s].set_visible(False)
        for s in ('left', 'bottom'):
            ax.spines[s].set_color(SPINE)
        ax.tick_params(colors=SPINE, labelcolor='#444444')
        if r == 0:
            ax.tick_params(labelbottom=False)
        ax.set_xlim(*XL)
        ax.tick_params(labelsize=F_TICK, length=TICKLEN * 72, pad=TICKPAD * 72)
        ax.tick_params(axis='x', labelsize=F_XT)
        ax.tick_params(labelleft=False)
# y tick labels of the left column: "10" + exponent as its own text; 10^0 only on the bottom row
for r in range(2):
    ax = axes[r][0]
    for k in (range(1, 5) if r == 0 else range(5)):
        ax.annotate('10', (0, 10 ** k), xycoords=('axes fraction', 'data'),
                    xytext=(-(TICKLEN + TICKPAD) * 72 - wexp * 72 - 0.2, 0), textcoords='offset points',
                    ha='right', va='center', fontsize=F_TICK, color='#444444', annotation_clip=False)
        ax.annotate(str(k), (0, 10 ** k), xycoords=('axes fraction', 'data'),
                    xytext=(-(TICKLEN + TICKPAD) * 72, 0.8), textcoords='offset points',
                    ha='right', va='baseline', fontsize=F_EXP, color='#444444', annotation_clip=False)
for c, app in enumerate(APPS):
    axes[0][c].set_title(app, fontsize=F_TITLE, color='#222222', pad=TITLE_PAD * 72)
y_mid = (bottom + ah + GAPY / 2) / H
x_ylab = left - TICKLEN - TICKPAD - tick_w - 2.0 * pt - ylab_w / 2
fig.text(x_ylab / W, y_mid, 'Latency (ms)', rotation=90, ha='center', va='center', fontsize=F_LAB, color='#333333')
x_row = x_ylab - ylab_w / 2 - ROW_GAP_PT * pt - row_w / 2
for r, lab in enumerate(ROW_LABEL):
    yc = (bottom + (1 - r) * (ah + GAPY) + ah / 2) / H
    fig.text(x_row / W, yc, lab, rotation=90, ha='center', va='center', fontsize=F_ROW, color=GREY, linespacing=1.05,
             multialignment='center')
x_c = (left + (4 * aw + 3 * GAPX) / 2) / W
fig.text(x_c, PAD / H, XLAB, ha='center', va='bottom', fontsize=F_LAB, color='#333333')
h = [Line2D([], [], color=COL[s], lw=2.0, label=s) for s in ('NS', 'SL')]
h += [Line2D([], [], color='#555555', lw=LW, marker='o', ms=MS + 0.5, mfc='#555555', mec='white', mew=0.6, label='DL'),
      Line2D([], [], color='#555555', lw=LW, ls='--', dashes=(3.0, 1.5), marker='s', ms=UL_MS + 0.4, mfc='white',
             mec='#555555', mew=UL_MEW, label='UL')]
fig.legend(handles=h, loc='upper center', bbox_to_anchor=(x_c, 1 - PAD / H), ncol=4, frameon=False, fontsize=F_LEG,
           borderaxespad=0, borderpad=0, labelspacing=0.15, handlelength=2.0, columnspacing=1.2, handletextpad=0.4)

placer = Placer(fig, fs=F_ANN, mk_pt=MS / 2 + 0.6, off_pt=3.2, right_slack_pt=3.5,
                top_over_pt=lambda a: (TITLE_PAD * 72 - 1.0) if a in axes[0] else (GAPY * 72 - 1.0), fig_pad_pt=PAD * 72)
for a in axes[0]:
    placer.block(a.title)
for r, pl in enumerate(PLACEMENTS):
    for c, app in enumerate(APPS):
        ax = axes[r][c]
        pts = []
        for dr, dash, mk, filled in (('dl', None, 'o', True), ('ul', (3.0, 1.5), 's', False)):
            for sch in ('NS', 'SL'):
                col = COL[sch]
                ys = [V[(pl, dr, sch, app, x)] for x in XS]
                kw = dict(color=col, lw=LW, marker=mk, ms=MS if filled else UL_MS, mfc=col if filled else 'white',
                          mec='white' if filled else col, mew=0.5 if filled else UL_MEW, zorder=4 if sch == 'SL' else 3,
                          clip_on=False)
                if dash:
                    kw.update(ls='--', dashes=dash)
                ax.plot(XS, [float('nan') if y is None else y for y in ys], **kw)
                run_x, run_y = [], []
                for x, y in zip(XS + [None], ys + [None]):
                    if y is None:
                        if len(run_x) > 1:
                            placer.line(ax, run_x, run_y)
                        run_x, run_y = [], []
                    else:
                        run_x.append(x)
                        run_y.append(y)
                        placer.marker(ax, x, y)
                miss = [x for x, y in zip(XS, ys) if y is None]
                if miss:                              # no message delivered in any trial: x on the top edge
                    ax.plot(miss, [YHI] * len(miss), marker='x', ms=X_MS, mew=1.2, color=col, ls='none', clip_on=False,
                            zorder=5)
                    for x in miss:
                        placer.marker(ax, x, YHI)
                pts.append((f'{pl}|{dr}|{sch}|{app}', sch, ys[-1]))
        # value labels at 60 Mb/s: the larger of two neighbours above, the smaller below; DL labels placed first
        for tg, sch, y in pts:
            none = y is None
            yv = YHI if none else y
            others = [YHI if o is None else o for (t2, _, o) in pts if t2 != tg]
            if none:
                prefs = ['below', 'left']
            else:
                nb = min(others, key=lambda o: abs(math.log10(o) - math.log10(yv)))
                prefs = (['above', 'below'] if yv >= nb else ['below', 'above']) + ['left', 'right']
            pri = 0.5 if none else yv + (1e5 if '|dl|' in tg else 0.0)
            placer.add(pri, ax, 60.0, yv, fmt(y), COL[sch], prefs, tg)
placer.run()
fig.canvas.draw()
tb = fig.get_tightbbox(fig.canvas.get_renderer())
assert tb.x0 >= -0.005 and tb.y0 >= -0.005 and tb.x1 <= W + 0.005 and tb.y1 <= H + 0.005, tb
for ext, kw in (('pdf', {}), ('png', dict(dpi=300))):
    out = os.path.join(HERE, f'fig9_latency_ns_vs_sl.{ext}')
    fig.savefig(out, **kw)
    print('wrote', os.path.relpath(out, HERE))
print('latency at 60 Mb/s (mean of per-trial medians; "none" = no message delivered in any trial):')
for pl in PLACEMENTS:
    for dr in ('dl', 'ul'):
        print(f'  {pl:6s} {dr.upper()}  ' + '  '.join(
            f"{app} NS {fmt(V[(pl, dr, 'NS', app, 60.0)])} / SL {fmt(V[(pl, dr, 'SL', app, 60.0)])}" for app in APPS))
print('value labels left out (overlap):', ', '.join(placer.dropped) or 'none')
