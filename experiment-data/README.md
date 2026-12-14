# Experiment data

The data behind the paper's figures and tables: one folder per item, each with its CSV, the script that turns it into
the figure or table, the output, and a README (setup, columns, units, how the numbers were measured).

Regenerate everything:

```bash
python3 regenerate_all.py        # Python 3.8+ with matplotlib
```

| Folder | Paper item | Contents | Script |
|---|---|---|---|
| [`fig6-resource-allocation/`](fig6-resource-allocation/) | Fig. 6: per-slice OTA UL/DL throughput under five slice policies (Sec. V-C1) | one CSV: 500 passes of 120 s + 2 capacity runs | `plot_fig6.py` |
| [`fig7-scalability-ocudu-vs-oai/`](fig7-scalability-ocudu-vs-oai/) | Fig. 7: per-slice UL/DL throughput with N = 3, 5, 7 slices, OCUDU and OAI (Sec. V-C2) | one CSV: 122 OCUDU + 105 OAI RF-simulation runs | `plot_fig7.py` |
| [`fig8-two-slice-ns-oranslice-sl/`](fig8-two-slice-ns-oranslice-sl/) | Fig. 8: two-slice DL latency and delivery ratio, network slicing / ORANSlice / sensor slicing (Sec. V-D1) | one CSV | `plot_fig8.py` |
| [`fig9-latency-ns-vs-sl/`](fig9-latency-ns-vs-sl/) | Fig. 9: latency of each application under network slicing (NS) and sensor slicing (SL) as the eMBB-BT load increases (Sec. V-D2) | one CSV | `plot_fig9.py` |
| [`fig10-compute-placement/`](fig10-compute-placement/) | Fig. 10: compute placement, eMBB-VA latency, frame rate and throughput (Sec. V-E1) | one CSV: 312 passes of 120 s | `plot_fig10.py` |
| [`table2-agent-tokens/`](table2-agent-tokens/) | Table II: agent token consumption by development activity (Sec. IV-A) | one CSV: 15 rows | `make_table2.py` |
| [`table4-hpc-workloads/`](table4-hpc-workloads/) | Table IV: HPC-grade workloads at 40/50/10 (Sec. V-E2) | one CSV: 50 trials of 120 s | `make_table4.py` |

Conventions in the single-CSV folders:

- **Delivered, not offered.** Uplink throughput is counted where the data leaves the RAN (the slice's UPF over the
  air, the gNB MAC in simulation), downlink where it arrives (the UE), each over the generator's own duration.
- **One row per run** for the figures and Table IV (Figs. 8 and 9: one row per trial and eMBB-BT step): the script
  computes every plotted or printed value from those rows. Table II is one row per development activity (its README
  says how the tokens were counted).
- **As printed.** The scripts reproduce the published figures, including their rounding; the README says where the
  paper rounded, and the script has an option to draw the plain values.
- Figures are written as PDF with embedded TrueType fonts, and as PNG.

The raw run folders of these items (radio, core and application logs: about 5 GB over the air, about 0.5 GB per
simulation run; about 1.1 GB for Fig. 8 and 2.3 GB for Fig. 9) are not in this repository.
