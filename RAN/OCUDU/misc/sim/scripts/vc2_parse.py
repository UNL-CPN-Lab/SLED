#!/usr/bin/env python3
"""Per-slice shares of one vc2_run.sh run: python3 vc2_parse.py runs/TAG [--csv out.csv]

Counted over the common sending window of each phase (windows.txt; the first UL_S / DL_S seconds), so that queues draining after the
senders stop do not favour the small slices (bridge.md, S2).
  UL MAC   : MAC SDU bytes per LCID in the gNB log ("UL rnti=... subPDUs: [lcid=N: len=L ...]", MAC info level), the primary UL number;
             LCID -> slice from the UE log ("Registered slice S -> LCID L w=W"). Not affected by the UPF's UDP receive-buffer drops.
  (OAI gNB: cumulative per-LCID RX counters of its MAC stats, see below)
  UL recv  : bytes the iperf3 server in the slice's UPF received (cross-check; lower bound while the UPF rmem is 212 KB).
  DL recv  : bytes the UE-side iperf3 client received (-R).
Simulation runs slower than real time, so Mbit/s here are wall-clock rates of the simulation; quote the shares (user rule 2026-10-08)."""
import json, re, sys, os, collections
run = sys.argv[1]; csv = sys.argv[sys.argv.index("--csv") + 1] if "--csv" in sys.argv else None
SL = [l.rstrip("\n").split("\t") for l in open(os.path.join(run, "slices.tsv"))]   # id name SD DNN subnet UPF weight tun
m = re.search(r"UL_S (\d+) DL_S (\d+)", open(os.path.join(run, "meta.txt")).read()); ULS, DLS = int(m.group(1)), int(m.group(2))
win = {}
for l in open(os.path.join(run, "windows.txt")):
    f = l.split()
    if len(f) == 3 and f[1] == "start_utc":
        h, mi, s = f[2].split(":"); win[f[0]] = int(h) * 3600 + int(mi) * 60 + float(s)
lc2slice = {}
for l in open(os.path.join(run, "ue_slice_map.txt"), errors="replace"):
    mm = re.search(r"Registered slice (\d+) -> LCID (\d+)", l)
    if mm: lc2slice[int(mm.group(2))] = mm.group(1)
def iperf_bytes(path, secs, side):
    """Bytes in the intervals that end within the first `secs` seconds. side 'server' = server_output_json, 'client' = local."""
    try: j = json.load(open(path))
    except Exception as e: return None
    if side == "server" and "server_output_json" not in j:
        # iperf3 3.9 servers send a text report: "[  5]   0.00-5.00   sec  10.2 MBytes  17.1 Mbits/sec  0.1 ms  12/345 (3.5%)"
        # (TCP, TRAFFIC=tcp: the same line without the jitter and loss fields)
        U = {"": 1, "K": 1024, "M": 1024 ** 2, "G": 1024 ** 3}; tot = 0.0
        for a, b, v, u in re.findall(r"\]\s+([\d.]+)-([\d.]+)\s+sec\s+([\d.]+)\s+([KMG]?)Bytes\s+[\d.]+\s+\S+/sec(?:\s+[\d.]+\s+ms\s+\d+/\d+)?", j.get("server_output_text", "")):
            if float(b) - float(a) < secs and float(b) <= secs + 0.5: tot += float(v) * U[u]   # skip the whole-run summary line
        return tot
    if side == "server": j = j.get("server_output_json", {})
    tot = 0.0
    for iv in j.get("intervals", []):
        s = iv["sum"]
        if s["end"] <= secs + 0.5: tot += s["bytes"]
    return tot
mac = collections.Counter(); macdl = collections.Counter(); t_ul = win.get("ul")
glog = os.path.join(run, "out", "gnb.log")
if t_ul is not None and os.path.exists(glog):
    for l in open(glog, errors="replace"):
        if "subPDUs" not in l: continue
        mm = re.match(r"\S+T(\d\d):(\d\d):(\d\d\.\d+)", l)
        if not mm: continue
        t = int(mm.group(1)) * 3600 + int(mm.group(2)) * 60 + float(mm.group(3))
        if "] UL rnti=" in l and t_ul <= t < t_ul + ULS:
            for lc, ln in re.findall(r"lcid=(\d+): len=(\d+)", l):
                if int(lc) >= 4: mac[int(lc)] += int(ln)
# OAI gNB (GNB_KIND=oai): no per-PDU lines, but cumulative MAC SDU bytes per LCID every 128 frames ("UE 8b0f: LCID 9: TX 3 RX 75
# bytes", docker timestamps); UL MAC = RX at the last sample before the window end minus RX at the last sample before its start
# (user 2026-11-05: OAI UL at the gNB MAC like OCUDU's, the UPF receiver loses bytes once a bearer stalls above the MAC)
if not mac and t_ul is not None:
    for name in ("gnb_final.log", "gnb.log"):
        g2 = os.path.join(run, "out", name)
        if not os.path.exists(g2): continue
        first, lastv = {}, {}
        for l in open(g2, errors="replace"):
            if ": LCID" not in l: continue
            mm = re.match(r"\S*T(\d\d):(\d\d):(\d\d\.\d+)\S*\s+UE \w+: LCID\s+(\d+): TX\s+\d+ RX\s+(\d+) bytes", l)
            if not mm: continue
            t = int(mm.group(1)) * 3600 + int(mm.group(2)) * 60 + float(mm.group(3)); lc, rx = int(mm.group(4)), int(mm.group(5))
            if lc < 4: continue
            if t <= t_ul: first[lc] = rx
            if t <= t_ul + ULS: lastv[lc] = rx
        for lc in lastv:
            if lc in first: mac[lc] = lastv[lc] - first[lc]
        if mac: break
# Simulation clock per phase (the test team's rule, 2026-10-29): sim seconds / wall seconds from the bridge's per-second lines
# ("[bridge] wall 147s  sim: dl 102.272s ul 102.272s"). The bridge's "speed N.NNx" field is NOT this factor. Under load the bridge
# simulation runs at about 0.5x real time (pilot-N3: 0.48 UL, 0.52 DL), so a phase is a FREEZE only if the factor is < 0.25 (half the
# normal rate; the test team's OAI-rfsim threshold of 0.5 does not fit this transport) or the phase ran past its duration + 45 s.
import time as _t
def _hms(x): h, mi, s_ = x.split(":"); return int(h) * 3600 + int(mi) * 60 + float(s_)
b0 = None
for l in open(os.path.join(run, "windows.txt")):
    f = l.split()
    if len(f) == 2 and f[0] == "bridge_start_utc": b0 = _hms(f[1])
if b0 is None:   # older runs: the bridge started at the first run.log line (local time)
    m0 = re.search(r"(\d\d):(\d\d):(\d\d)\]", open(os.path.join(run, "run.log")).readline())
    off = -_t.timezone if not _t.localtime().tm_isdst else -_t.altzone
    b0 = (int(m0.group(1)) * 3600 + int(m0.group(2)) * 60 + int(m0.group(3)) - off) % 86400 if m0 else None
bw = []
bl = os.path.join(run, "out", "bridge.log")
if os.path.exists(bl):
    for l in open(bl, errors="replace"):
        mm = re.match(r"\[bridge\] wall (\d+)s\s+sim: dl ([\d.]+)s ul ([\d.]+)s", l)
        if mm: bw.append((int(mm.group(1)), float(mm.group(3))))
ends = {}
for l in open(os.path.join(run, "windows.txt")):
    f = l.split()
    if len(f) == 3 and f[1] == "end_utc": ends[f[0]] = _hms(f[2])
clock = {}
for ph, secs in (("ul", ULS), ("dl", DLS)):
    if ph not in win or b0 is None or not bw: continue
    a = (win[ph] - b0) % 86400; b = a + secs   # times are UTC clock times without a date: a phase after midnight UTC wraps
    pts = [x for x in bw if a <= x[0] <= b]
    fac = (pts[-1][1] - pts[0][1]) / (pts[-1][0] - pts[0][0]) if len(pts) > 1 and pts[-1][0] > pts[0][0] else None
    over = (ends[ph] - win[ph]) % 86400 if ph in ends else None
    clock[ph] = (fac, over, "FREEZE" if (fac is not None and fac < 0.25) or (over is not None and over > secs + 20 + 25) else "ok")
rows = []
for sid, nm, sd, dnn, sub, upf, w, tun in SL:
    lcids = [lc for lc, s in lc2slice.items() if s == sid]
    ulmac = sum(mac[lc] for lc in lcids) if lcids else None
    ulr = iperf_bytes(os.path.join(run, "ul_s%s.json" % sid), ULS, "server")
    dlr = iperf_bytes(os.path.join(run, "dl_s%s.json" % sid), DLS, "client") if DLS else None
    rows.append(dict(id=sid, name=nm, sd=sd, w=int(w), lcid=",".join(map(str, lcids)), ulmac=ulmac, ulr=ulr, dlr=dlr))
def share(key):
    v = [r[key] for r in rows]
    if any(x is None for x in v) or not sum(v): return [None] * len(v)
    return [100 * x / sum(v) for x in v]
for key, secs in (("ulmac", ULS), ("ulr", ULS), ("dlr", DLS)):
    for r, s in zip(rows, share(key)): r[key + "_pct"] = s; r[key + "_mbps"] = None if r[key] is None else 8 * r[key] / 1e6 / secs
f = lambda x, d=1: "  -  " if x is None else ("%.*f" % (d, x))
print("run %s  N=%d  UL %d s  DL %d s  (shares in %%; Mbit/s are simulation wall-clock rates)" % (os.path.basename(run.rstrip("/")), len(rows), ULS, DLS))
print("%-3s %-7s %-4s %-6s %-5s | %-14s | %-14s | %-14s" % ("id", "slice", "SD", "weight", "LCID", "UL MAC % Mb/s", "UL recv % Mb/s", "DL recv % Mb/s"))
for r in rows:
    print("%-3s %-7s %-4s %-6d %-5s | %6s %7s | %6s %7s | %6s %7s" % (r["id"], r["name"], r["sd"], r["w"], r["lcid"] or "?",
          f(r["ulmac_pct"]), f(r["ulmac_mbps"], 2), f(r["ulr_pct"]), f(r["ulr_mbps"], 2), f(r["dlr_pct"]), f(r["dlr_mbps"], 2)))
for ph, (fac, over, v) in clock.items():
    print("clock %s: sim/wall %s, phase took %s s wall -> %s" % (ph, "?" if fac is None else "%.2f" % fac, "?" if over is None else "%.0f" % over, v))
for ph, key in (("ul", "ulmac_mbps" if any(r["ulmac"] for r in rows) else "ulr_mbps"), ("dl", "dlr_mbps")):   # no MAC column (OAI gNB): UL at the receiver
    fac = clock.get(ph, (None,))[0]
    if fac and all(r[key] is not None for r in rows):
        print("%s total per simulated second: %.1f Mbit/s (wall-clock %.1f / factor %.2f)" % (ph.upper(), sum(r[key] for r in rows) / fac, sum(r[key] for r in rows), fac))
tot = lambda k: None if any(r[k] is None for r in rows) else sum(r[k] for r in rows)
print("total                         | %14s | %14s | %14s" % (f(tot("ulmac_mbps"), 2), f(tot("ulr_mbps"), 2), f(tot("dlr_mbps"), 2)))
if csv:
    new = not os.path.exists(csv)
    with open(csv, "a") as o:
        if new: o.write("run,N,slice_id,slice,SD,weight,ul_mac_pct,ul_mac_mbps,ul_recv_pct,ul_recv_mbps,dl_recv_pct,dl_recv_mbps\n")
        for r in rows:
            o.write(",".join(str(x) for x in [os.path.basename(run.rstrip("/")), len(rows), r["id"], r["name"], r["sd"], r["w"],
                    f(r["ulmac_pct"], 2), f(r["ulmac_mbps"], 3), f(r["ulr_pct"], 2), f(r["ulr_mbps"], 3), f(r["dlr_pct"], 2), f(r["dlr_mbps"], 3)]).replace("  -  ", "") + "\n")
