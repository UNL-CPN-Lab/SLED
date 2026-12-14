# Fig. 7: scalability, OCUDU and OAI (Sec. V-C2)

Per-slice allocation and achieved UL / DL throughput for one UE with N = 3, 5 and 7 sensor slices, on the OCUDU gNB
and on the OAI gNB, both with SLED, in RF simulation.

| file | what |
|---|---|
| `fig7_scalability_ocudu_vs_oai.csv` | the data: one row per run, slice and direction |
| `plot_fig7.py` | draws the figure: `python3 plot_fig7.py` |
| `tbs_limits.py` | transport block sizes and throughput ceilings of the two cells (TS 38.214 5.1.3.2); `python3 tbs_limits.py` prints them |
| `fig7_scalability_ocudu_vs_oai.pdf`, `.png` | the figure (all runs) |
| `fig7_scalability_ocudu_vs_oai_as_printed.pdf`, `.png` | `--as-printed`: the first submitted version, with the OAI runs finished by 2026-11-06 06:09 (n = 24 / 23 / 23) |

## Setup

- One x86 workstation, everything in Docker: Open5GS core with one UPF per slice, the gNB, and the OAI nrUE (rfsim
  radio, CPU). OCUDU (ZeroMQ radio, CPU L1) reaches the UE through a ZeroMQ-to-rfsim IQ bridge; the OAI gNB runs the
  rfsim server itself. Code, configurations and scripts: [`RAN/OCUDU/`](../../RAN/OCUDU/) (README, "Running the
  Fig. 7 set-up").
- Cell: band n46, 40 MHz (106 PRB), 30 kHz SCS, TDD 5 ms, 256QAM, SISO. Weights: N = 3: 60/30/10;
  N = 5: 35/20/20/15/10; N = 7: 30/15/15/10/10/10/10 (slices SL1 ... SLN in descending allocation).
- Traffic: one iperf3 UDP flow per slice (1472 B datagrams), offered above the slice's share, so every slice is
  backlogged. Each run: 240 s of wall time uplink, then 240 s downlink (the simulator runs at about half real time).
- Runs: OCUDU 50 / 36 / 36 for N = 3 / 5 / 7, OAI 35 / 35 / 35. Runs that froze or lost a slice were repeated and are
  not in the CSV.
- OAI gNB: the paper's SLED OAI gNB image `oai-gnb-slicing:v2.2-pcellfix-e1ap8` with one change,
  `NO_MIXED_SLOT_DATA=1`: no PDSCH in the mixed slot, so every DL data slot has the same size and the slot shares equal
  the byte shares ([`RAN/OCUDU/misc/oai-gnb/`](../../RAN/OCUDU/misc/oai-gnb/)). [`RAN/OAI/`](../../RAN/OAI/) holds a
  later version of the SLED OAI source; the patch applies to it, but that version was not rerun for this figure.
- UE: the same binary for both gNBs, OAI nrUE 2026.w39 with the SLED UE changes and six fixes
  ([`RAN/OCUDU/misc/ue/patches/`](../../RAN/OCUDU/misc/ue/patches/)).

## CSV columns

| column | meaning |
|---|---|
| `stack` | `OCUDU` or `OAI` (the gNB) |
| `N` | number of slices on the UE |
| `trial` | run name (`N3-t7`; `-r1` = the repeat of a failed run) |
| `finished_local` | when the run's result was written (local time, CST); selects the as-printed subset |
| `slice` | `SL1` ... `SLN`, descending allocation |
| `sd` | the slice's S-NSSAI SD |
| `allocation_pct` | the slice's weight, % |
| `direction` | `UL` or `DL` |
| `mbps` | throughput, Mb/s per simulated second: UL counted at the gNB MAC, DL received at the UE; wall-clock rate divided by the run's simulator clock factor |

## Figure

Bars are means over the runs (rounded to 0.001 Mb/s before plotting, as in the paper's pipeline). The dashed tick
of each bar is the slice's theoretical limit: allocation x the cell's UDP payload ceiling at 256QAM, every slot full
and no retransmission, one line for both stacks (per direction the larger of the two ceilings: UL 88.0 Mb/s, the OAI
cell's 13-symbol PUSCH; DL 114.2 Mb/s, the OCUDU cell's 5 full slots plus the special-slot PDSCH).

The paper text quotes the mean error between a slice's throughput and its allocation share of the measured total:
0.9 % (OAI) and 1.4 % (OCUDU), from all the runs in this CSV. The first submitted figure drew the OAI bars from the
runs finished by 06:09 on 2026-11-06 (`--as-printed`); 14 of its 30 OAI labels differ from the full set by at most
0.7 Mb/s.

Raw run folders (gNB, UE and bridge logs, iperf3 JSON; about 0.5 GB per run) are not in this repository.
