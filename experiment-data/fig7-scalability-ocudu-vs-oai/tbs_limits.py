#!/usr/bin/env python3
"""Theoretical throughput limits of the V-C2 cell (n46/n78, 40 MHz, 106 PRB, 30 kHz SCS, SISO, TDD 5 ms: 5 DL slots + special slot
6D/4U symbols + 4 UL slots), from the TBS procedure of TS 38.214 clause 5.1.3.2 (PDSCH; PUSCH uses the same procedure, 6.1.4.2).
   python3 tbs_limits.py            -> table of slot TBS, per-second ceilings and per-slice limits for N = 3, 5, 7
Assumptions per system are listed in SYSTEMS below; the OCUDU slot layout is checked against TBS values logged by the gNB."""
import math

# TS 38.214 Table 5.1.3.1-1 (qam64) and 5.1.3.1-2 (qam256), top entries: (Qm, R x 1024)
MCS = {"qam64": {28: (6, 948), 27: (6, 910), 26: (6, 873)}, "qam256": {27: (8, 948), 26: (8, 916.5), 25: (8, 885)}}
TBS_TABLE = [24, 32, 40, 48, 56, 64, 72, 80, 88, 96, 104, 112, 120, 128, 136, 144, 152, 160, 168, 176, 184, 192, 208, 224, 240, 256,
             272, 288, 304, 320, 336, 352, 368, 384, 408, 432, 456, 480, 504, 528, 552, 576, 608, 640, 672, 704, 736, 768, 808, 848,
             888, 928, 984, 1032, 1064, 1128, 1160, 1192, 1224, 1256, 1288, 1320, 1352, 1416, 1480, 1544, 1608, 1672, 1736, 1800,
             1864, 1928, 2024, 2088, 2152, 2216, 2280, 2408, 2472, 2536, 2600, 2664, 2728, 2792, 2856, 2976, 3104, 3240, 3368,
             3496, 3624, 3752, 3824]   # TS 38.214 Table 5.1.3.2-1

def tbs(n_prb, n_symb, n_dmrs_re_per_prb, qm, r1024, n_oh=0, layers=1):
    """TBS in bits, TS 38.214 5.1.3.2 steps 1-4."""
    n_re_p = 12 * n_symb - n_dmrs_re_per_prb - n_oh
    n_re = min(156, n_re_p) * n_prb
    r = r1024 / 1024
    ninfo = n_re * r * qm * layers
    if ninfo <= 3824:
        n = max(3, math.floor(math.log2(ninfo)) - 6)
        ninfo_p = max(24, 2 ** n * math.floor(ninfo / 2 ** n))
        return next(t for t in TBS_TABLE if t >= ninfo_p)
    n = math.floor(math.log2(ninfo - 24)) - 5
    ninfo_p = max(3840, 2 ** n * round((ninfo - 24) / 2 ** n))
    if r <= 0.25:
        c = math.ceil((ninfo_p + 24) / 3816)
    elif ninfo_p > 8424:
        c = math.ceil((ninfo_p + 24) / 8424)
    else:
        c = 1
    return 8 * c * math.ceil((ninfo_p + 24) / (8 * c)) - 24

# Per system and direction: list of (slots per 5 ms, data symbols, overhead REs per PRB: DMRS + other) and the top MCS per table.
# OCUDU: symbols from the gNB log (PDSCH symb [1,14) and [1,6) in the special slot, PUSCH symb [0,14), no PUSCH in the special
# slot); overhead REs fitted so that this script reproduces all four logged full-band TBS exactly (DL 13569 / 10247 B, special
# 5252 / 3969 B, UL 13062 / 9737 B at 256QAM / 64QAM).
# OAI: its PHY/DMRS settings are not in a log we have, so two bounds: "OAI-same" = OCUDU's overheads plus PUSCH in the 4 UL symbols
# of the special slot (OAI config nrofUplinkSymbols = 4); "OAI-best" = minimum overhead (1 DMRS symbol = 12 RE DL and UL).
SYSTEMS = {
    "OCUDU":    {"dl": [(5, 13, 18), (1, 5, 6)], "ul": [(4, 14, 36)]},
    "OAI-same": {"dl": [(5, 13, 18), (1, 5, 6)], "ul": [(4, 14, 36), (1, 4, 12)]},
    "OAI-best": {"dl": [(5, 13, 12), (1, 5, 6)], "ul": [(4, 14, 12), (1, 4, 6)]},
    # OAI as run with our UE and no data in the special slot (gen-oai-nosp + patch 0011, 2026-11-05): PDSCH 13 symbols, 18 RE
    # overhead (gNB log: rb 0-27 MCS 27 TBS 3585 B = this formula; 106 PRB -> 13569 B), PUSCH 13 symbols (UE log) with one DMRS
    # CDM group without data (OAI gNB_scheduler_primitives.c:729, DCI 0_1) = 12 RE -> 14081 B; measured UL 83.5 Mb/s (receiver,
    # n=1) exceeds the 13062 B (81.7) ceiling, consistent only with this larger TBS.
    "OAI-nosp": {"dl": [(5, 13, 18)], "ul": [(4, 13, 12)]},
}
TOP_MCS = {"qam64": 28, "qam256": 27}
L2_EFF = 1448 / (1500 + 7)   # TCP payload / (IP packet + PDCP 3 B + RLC UM 1 B + MAC subheader 3 B), TCP MSS 1448

if __name__ == "__main__":
    print("check against the OCUDU gNB log, 106 PRB, top MCS, 256QAM / 64QAM: DL", tbs(106, 13, 18, 8, 948) // 8, "/", tbs(106, 13, 18, 6, 948) // 8,
          "B (log 13569 / 10247); special", tbs(106, 5, 6, 8, 948) // 8, "/", tbs(106, 5, 6, 6, 948) // 8, "B (log 5252 / 3969); UL",
          tbs(106, 14, 36, 8, 948) // 8, "/", tbs(106, 14, 36, 6, 948) // 8, "B (log 13062 / 9737)")
    lim = {}
    for name, s in SYSTEMS.items():
        for table in ("qam64", "qam256"):
            for d in ("dl", "ul"):
                qm, r = MCS[table][TOP_MCS[table]]
                bits = sum(k * tbs(106, sym, dm, qm, r) for k, sym, dm in s[d])   # per 5 ms
                phy = bits / 5e-3 / 1e6
                lim[(name, table, d)] = phy * L2_EFF
                print("%-5s %-6s %s: TBS %5.1f Mb/s, TCP payload ceiling %5.1f Mb/s (no HARQ retx, every slot full)" %
                      (name, table, d.upper(), phy, phy * L2_EFF))
    W = {3: [60, 30, 10], 5: [35, 20, 20, 15, 10], 7: [30, 15, 15, 10, 10, 10, 10]}
    print("\nper-slice limits = weight x TCP ceiling (Mb/s)")
    for name, table in (("OCUDU", "qam256"), ("OCUDU", "qam64"), ("OAI-best", "qam64"), ("OAI-best", "qam256")):
        for n, w in W.items():
            print("%-5s %-6s N=%d  UL %s  DL %s" % (name, table, n, " ".join("%5.1f" % (x / 100 * lim[(name, table, "ul")]) for x in w),
                                                   " ".join("%5.1f" % (x / 100 * lim[(name, table, "dl")]) for x in w)))
