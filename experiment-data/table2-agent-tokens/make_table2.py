#!/usr/bin/env python3
"""Table II: agent token consumption by development activity, for the OAI and the OCUDU implementations of SLED.

    python3 make_table2.py        -> prints the table; writes table2_agent_tokens.md and table2_agent_tokens.tex here

Input: table2_agent_tokens.csv (this folder).
  OCUDU rows (source = computed): prompts, input and output tokens (millions) per activity; total = input + output,
  share = total / sum of all totals. Input includes cached input. Output is a lower bound (see README.md).
  OAI rows (source = as_printed): the values printed in the paper, including its total and share columns.
"""
import csv
import os

HERE = os.path.dirname(os.path.abspath(__file__))
rows = list(csv.DictReader(open(os.path.join(HERE, 'table2_agent_tokens.csv'))))


def block(stack):
    rs = [r for r in rows if r['stack'] == stack]
    if all(r['source'] == 'as_printed' for r in rs):
        return [(r['activity'], int(r['prompts']), float(r['input_mtok']), float(r['output_mtok']),
                 float(r['total_mtok']), float(r['share_pct'])) for r in rs]
    tot = [(r['activity'], int(r['prompts']), float(r['input_mtok']), float(r['output_mtok'])) for r in rs]
    grand = sum(i + o for _, _, i, o in tot)
    out = [(a, p, i, o, i + o, 100 * (i + o) / grand) for a, p, i, o in tot]
    out.append(('Total', sum(p for _, p, _, _ in tot), sum(i for _, _, i, _ in tot), sum(o for _, _, _, o in tot),
                grand, 100.0))
    return out


def n(x, dp):
    return f'{x:,.{dp}f}'


md = ['| Stack | Activity | Prompts | Input (M)* | Output (M) | Total (M) | Share (%) |', '|---|---|---:|---:|---:|---:|---:|']
tex = [r'\begin{tabular}{@{}c l r r r r r@{}}', r'\toprule',
       r' & \textbf{Activity} & \textbf{Prompts} & \textbf{Input (M)$^{*}$} & \textbf{Output (M)} & '
       r'\textbf{Total (M)} & \textbf{Share (\%)} \\', r'\midrule']
for stack in ('OAI', 'OCUDU'):
    b = block(stack)
    tex.append(r'\multirow{%d}{*}{\rotatebox[origin=c]{90}{\textbf{%s}}}' % (len(b), stack))
    for a, p, i, o, t, s in b:
        cells = [str(p), n(i, 1), f'{o:.2f}', n(t, 1), f'{s:.1f}' if s != 100 else '100']
        md.append(f'| {stack} | {a} | ' + ' | '.join(cells) + ' |')
        if a == 'Total':
            tex.append(r'\cmidrule(l){2-7}')
            tex.append(' & \\textbf{Total} & ' + ' & '.join(r'\textbf{%s}' % c for c in cells) + r' \\')
        else:
            tex.append(f' & {a} & ' + ' & '.join(cells) + r' \\')
    tex.append(r'\midrule' if stack == 'OAI' else r'\bottomrule')
tex.append(r'\end{tabular}')
md.append('')
md.append('*Includes cached input. OCUDU output is a lower bound. OAI rows as printed in the paper.')
open(os.path.join(HERE, 'table2_agent_tokens.md'), 'w').write('\n'.join(md) + '\n')
open(os.path.join(HERE, 'table2_agent_tokens.tex'), 'w').write('\n'.join(tex) + '\n')
print('\n'.join(md))
print('wrote table2_agent_tokens.md, table2_agent_tokens.tex')
