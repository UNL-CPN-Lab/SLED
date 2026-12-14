#!/usr/bin/env python3
# Code written by Anthropic Claude (Claude Code), direction by Avhi Biswas (2026).
"""ownership_model.py — which slice owns each uplink slot, for any weight vector.

    python3 app_layer/rig/six_slice/ownership_model.py 30/10/10/50 --names SD1,SD8,SD3,SD6
    python3 app_layer/rig/six_slice/ownership_model.py 30/10/10/40/10 --names SD1,SD8,SD3,SD6,SD5 --mixed 0.29
    python3 app_layer/rig/six_slice/ownership_model.py --stage s4_iq        # weights from gen_patches.STAGES

This is an exact port of nr_ul_slice_index_for_slot()
(ran/as-built/openairinterface5g/openair2/LAYER2/NR_MAC_COMMON/nr_mac_common.c:4994), the
function BOTH the gNB (gNB_scheduler_ulsch.c:175) and the cap8 UE (nr_ue_scheduler.c:2472)
call. Facts it encodes, all read from source:

  * Inputs are the UE's ESTABLISHED data slices sorted by sid. sid = position in the gnb.conf
    snssaiList + 1 (gnb_config.c, `list[s + 1]->sid = s + 1`), so the UL rank order IS the
    snssaiList order. The bare {sst=1} entry has no DRB and never takes part.
  * Weights are the policy max_ratio of each slice, reduced by their GCD.
  * rank = index of the PUSCH slot among the UL-capable slots of the frame (k of them).
  * owner = the slice whose cumulative-weight interval holds (frame*k + rank) % sumw.
    So ownership is the same in every frame only when sumw divides k. With k = 10 that
    means every weight is a multiple of 10 (and they sum to 100). Anything else rotates
    from frame to frame; e.g. 40/20/20/20 reduces to 2/1/1/1 (sumw 5) and repeats twice
    per frame instead of forming contiguous blocks.

TDD on config4 (gnb.conf:110-114): 5 ms period, 5 DL slots, one mixed slot (6 DL + 4 UL
symbols), 4 UL slots. mu=1, 20 slots per frame. UL-capable slots: 5,6,7,8,9,15,16,17,18,19,
so k = 10 and ranks 0 and 5 are the mixed slots. A mixed slot carries about 0.2 of a full
slot of PUSCH (source estimate, PHASE1_PLAN section 1; map 7 says 0.29 — both are [E]).
Mb/s per full slot defaults to 7.5 (the 2026-08-19 fit) and is stale: re-derive it from a
same-session capacity_ul.sh run before trusting any Mb/s column.

On cap8 the uplink is in practice owner-or-nothing (PHASE1_PLAN section 1), so a slice that
trickles still occupies the slots it owns; this model reports ownership, not use.
"""
import argparse
import math
import os
import re
import sys

SLOTS_PER_FRAME = 20          # mu = 1
DEFAULT_MIXED = 0.2
DEFAULT_MBPS_PER_SLOT = 7.5

# dl_UL_TransmissionPeriodicity code -> period in ms (38.331 TDD-UL-DL-Pattern)
_PERIOD_MS = {0: 0.5, 1: 0.625, 2: 1.0, 3: 1.25, 4: 2.0, 5: 2.5, 6: 5.0, 7: 10.0}


def tdd_from_gnb_conf(path):
    """Return (ul_slots, mixed_slots) for one frame, read from a gnb.conf TDD block."""
    with open(path) as fp:
        txt = fp.read()

    def num(key):
        m = re.search(r"\b%s\s*=\s*(\d+)" % key, txt)
        if not m:
            raise ValueError("%s: %s not found" % (path, key))
        return int(m.group(1))

    per = _PERIOD_MS[num("dl_UL_TransmissionPeriodicity")]
    n_dl, n_ul, n_ul_sym = num("nrofDownlinkSlots"), num("nrofUplinkSlots"), num("nrofUplinkSymbols")
    slots_per_period = int(round(per * 2))      # mu=1: 2 slots per ms
    if slots_per_period <= 0 or SLOTS_PER_FRAME % slots_per_period:
        raise ValueError("unsupported TDD period %s ms" % per)
    # the slot after the DL slots is the mixed one; it is UL-capable only if it has UL symbols
    has_mixed = (n_dl + n_ul) < slots_per_period and n_ul_sym > 0
    ul, mixed = [], []
    for s in range(SLOTS_PER_FRAME):
        p = s % slots_per_period
        if p >= slots_per_period - n_ul:
            ul.append(s)
        elif has_mixed and p == n_dl:
            ul.append(s)
            mixed.append(s)
    return ul, mixed


DEFAULT_UL_SLOTS = [5, 6, 7, 8, 9, 15, 16, 17, 18, 19]
DEFAULT_MIXED_SLOTS = [5, 15]


def _gcd_reduce(weights):
    w = [x if x > 0 else 1 for x in weights]
    g = 0
    for x in w:
        g = math.gcd(g, x)
    g = g or 1
    return [x // g for x in w]


def slice_index_for_rank(frame, rank, k, weights):
    """Exact port of nr_ul_slice_index_for_slot() once the rank is known."""
    w = _gcd_reduce(list(weights)[:8])
    sumw = sum(w)
    if sumw <= 0:
        return -1
    pos = (frame * k + rank) % sumw
    cum = 0
    for i, x in enumerate(w):
        cum += x
        if pos < cum:
            return i
    return len(w) - 1


def ownership(weights, ul_slots=None, mixed_slots=None, frames=None):
    """Return dict with per-frame owners, stability flag and the cycle length."""
    ul_slots = ul_slots or DEFAULT_UL_SLOTS
    mixed_slots = mixed_slots if mixed_slots is not None else DEFAULT_MIXED_SLOTS
    k = len(ul_slots)
    sumw = sum(_gcd_reduce(weights))
    cycle = sumw // math.gcd(k, sumw)          # frames until (frame*k) % sumw repeats
    nfr = frames or cycle
    owners = [[slice_index_for_rank(f, r, k, weights) for r in range(k)] for f in range(nfr)]
    mixed_ranks = [ul_slots.index(s) for s in mixed_slots if s in ul_slots]
    return {"k": k, "sumw": sumw, "cycle_frames": cycle, "stable": cycle == 1,
            "owners": owners, "mixed_ranks": mixed_ranks, "ul_slots": ul_slots}


def summarize(weights, names, mixed_value=DEFAULT_MIXED, mbps_per_slot=DEFAULT_MBPS_PER_SLOT,
              ul_slots=None, mixed_slots=None):
    """Per-slice ranks (frame 0), slot-equivalents averaged over the cycle, worst frame."""
    o = ownership(weights, ul_slots, mixed_slots)
    n = len(weights)
    rows = []
    for i in range(n):
        per_frame = []
        full_min = None
        for fr in o["owners"]:
            ranks = [r for r, x in enumerate(fr) if x == i]
            full = [r for r in ranks if r not in o["mixed_ranks"]]
            per_frame.append(sum(mixed_value if r in o["mixed_ranks"] else 1.0 for r in ranks))
            full_min = len(full) if full_min is None else min(full_min, len(full))
        ranks0 = [r for r, x in enumerate(o["owners"][0]) if x == i]
        seq = sum(per_frame) / len(per_frame)
        rows.append({"name": names[i], "weight": weights[i], "ranks_frame0": ranks0,
                     "slots_frame0": [o["ul_slots"][r] for r in ranks0],
                     "slot_eq": seq, "mbps": seq * mbps_per_slot,
                     "min_full_slots_any_frame": full_min})
    return o, rows


def violations(weights, names, telemetry="SD3", ul_slots=None, mixed_slots=None):
    """The PHASE1_PLAN 6.3 / section 7 rules. Empty list = OK."""
    bad = []
    if len(weights) != len(names):
        bad.append("weights/names length mismatch")
        return bad
    o, rows = summarize(weights, names, ul_slots=ul_slots, mixed_slots=mixed_slots)
    if not o["stable"]:
        bad.append("ownership rotates every frame (sumw %d does not divide k=%d); use multiples of 10"
                   % (o["sumw"], o["k"]))
    for r in rows:
        if r["min_full_slots_any_frame"] < 1:
            what = "only mixed rank(s)" if r["ranks_frame0"] else "no rank"
            bad.append("%s owns no full UL slot in some frame (%s)" % (r["name"], what))
    if telemetry in names:
        r = rows[names.index(telemetry)]
        if r["min_full_slots_any_frame"] < 1:
            bad.append("%s sits only on a mixed rank (0 or 5)" % telemetry)
    return bad


def format_table(weights, names, mixed_value=DEFAULT_MIXED, mbps_per_slot=DEFAULT_MBPS_PER_SLOT,
                 ul_slots=None, mixed_slots=None, title=None):
    o, rows = summarize(weights, names, mixed_value, mbps_per_slot, ul_slots, mixed_slots)
    out = []
    if title:
        out.append(title)
    out.append("weights %s  (GCD-reduced sumw %d, k=%d, %s)" % (
        "/".join(str(w) for w in weights), o["sumw"], o["k"],
        "stable: same owners every frame" if o["stable"]
        else "ROTATES: cycle of %d frames" % o["cycle_frames"]))
    out.append("| slice | weight | ranks (frame 0) | slots | slot-eq/frame | Mb/s [E] |")
    out.append("|---|---|---|---|---|---|")
    for r in rows:
        rk = ",".join(("%d*" % x) if x in o["mixed_ranks"] else str(x) for x in r["ranks_frame0"])
        out.append("| %s | %d | %s | %s | %.1f | ~%.1f |" % (
            r["name"], r["weight"], rk or "-", ",".join(map(str, r["slots_frame0"])) or "-",
            r["slot_eq"], r["mbps"]))
    out.append("rank -> owner (frame 0): " + " ".join(
        "%d%s:%s" % (rk, "*" if rk in o["mixed_ranks"] else "", names[ix])
        for rk, ix in enumerate(o["owners"][0])))
    out.append("(* = mixed slot, %.2f of a full slot; Mb/s at %.1f per full slot, stale until "
               "re-measured)" % (mixed_value, mbps_per_slot))
    v = violations(weights, names, ul_slots=ul_slots, mixed_slots=mixed_slots)
    out.append("rules: " + ("OK (every slice owns a full UL slot; SD3 not mixed-only)" if not v
                            else "VIOLATED: " + "; ".join(v)))
    return "\n".join(out)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("weights", nargs="?", help="e.g. 30/10/10/50, in snssaiList order")
    ap.add_argument("--names", help="comma list, same order (default S1..Sn)")
    ap.add_argument("--stage", help="take order and weights from gen_patches.STAGES")
    ap.add_argument("--mixed", type=float, default=DEFAULT_MIXED)
    ap.add_argument("--mbps-per-slot", type=float, default=DEFAULT_MBPS_PER_SLOT)
    ap.add_argument("--gnb-conf", help="read the TDD pattern from this gnb.conf")
    a = ap.parse_args(argv)
    ul, mixed = (tdd_from_gnb_conf(a.gnb_conf) if a.gnb_conf else (None, None))
    if a.stage:
        sys.dont_write_bytecode = True
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import gen_patches as G
        st = G.STAGES[a.stage]
        weights, names = list(st["weights"]), list(st["order"])
    else:
        if not a.weights:
            ap.error("give weights or --stage")
        weights = [int(x) for x in re.split(r"[/,: ]+", a.weights.strip()) if x]
        names = a.names.split(",") if a.names else ["S%d" % (i + 1) for i in range(len(weights))]
    print(format_table(weights, names, a.mixed, a.mbps_per_slot, ul, mixed))
    return 1 if violations(weights, names, ul_slots=ul, mixed_slots=mixed) else 0


if __name__ == "__main__":
    sys.exit(main())
