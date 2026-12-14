#!/usr/bin/env python3
# Code written by Anthropic Claude, direction by Avhi Biswas (2026).
"""postprocess_metrics.py — THE official app-layer metrics digest.

Point it at any run directory; it finds every
app-layer artifact it knows and emits two tidy CSVs for postprocessing, plus a
human digest on stdout. Missing artifacts are skipped, never fatal — you get
whatever the run recorded.

  python3 app_layer/common/postprocess_metrics.py <run_dir> [-o <out_dir>]

Inputs discovered (recursively):
  udp_yolo_timing.csv          server per-image stage timing (both backends)
  *.txt/*.log/*.out containing "SUMMARY {json}" lines:
      udp_yolo server runs     (kind=udp_yolo_run_summary; per_source too)
      udp_yolo senders         (tag/offered_totals/phases/downlink/app_rtt_ms)
      robot/plain telemetry    (tag/rtt_ms/loss_pct/...)
  *_rtt.csv                    sender per-image app RTT
  *persec*.csv                 per-second per-slice UL/DL Mbps (optional capture)

Outputs (in -o, default <run_dir>/metrics):
  metrics_per_app.csv    one row per app/flow: offered+delivered fps & Mbps,
                         delivery %, RTT p50/p95/p99/mean/max + source of RTT,
                         loss %, stage p50/p95 (queue_wait, decode, infer,
                         annotate, offload_wall, offload_net, reply, service),
                         backend, remote_failures, send_errors, bytes up/down
  metrics_per_frame.csv  per-image tidy table: server stages (+ sender app RTT
                         joined on image_id when unambiguous)
"""
import argparse
import csv
import json
import os
import statistics as st
import sys


def pctl(sorted_vals, p):
    if not sorted_vals:
        return None
    k = (len(sorted_vals) - 1) * p
    f = int(k)
    c = min(f + 1, len(sorted_vals) - 1)
    if f == c:
        return float(sorted_vals[f])
    return float(sorted_vals[f] + (sorted_vals[c] - sorted_vals[f]) * (k - f))


def r2(x):
    return round(x, 2) if isinstance(x, (int, float)) and x is not None else x


def find_files(root):
    hits = {"timing": [], "summaries": [], "rtt": [], "persec": [], "sender": []}
    for dirpath, _dirs, files in os.walk(root):
        for fn in files:
            p = os.path.join(dirpath, fn)
            if fn == "udp_yolo_timing.csv":
                hits["timing"].append(p)
            elif fn.endswith("_rtt.csv"):
                hits["rtt"].append(p)
            elif "persec" in fn and fn.endswith(".csv"):
                hits["persec"].append(p)
            elif fn.endswith(".csv"):
                # sender per-image CSV: identified by its t_send_ns column
                try:
                    with open(p, errors="replace") as f:
                        hdr = f.readline()
                    if "t_send_ns" in hdr and "image_id" in hdr:
                        hits["sender"].append(p)
                except OSError:
                    pass
            elif fn.endswith((".txt", ".log", ".out", ".json")):
                hits["summaries"].append(p)
    return hits


def iter_summaries(paths):
    """Yield (path, dict) for every SUMMARY {...} line (and bare-JSON .json files).
    Deduplicated: the same summary often exists in both a stdout capture and the
    server's log file ('# SUMMARY ...') — identical payloads are yielded once."""
    seen = set()
    for p in paths:
        try:
            if p.endswith(".json"):
                try:
                    with open(p, errors="replace") as f:
                        d = json.load(f)
                except ValueError:
                    continue          # empty/partial/non-JSON .json (e.g. errored iperf)
                if isinstance(d, dict):
                    key = json.dumps(d, sort_keys=True)
                    if key not in seen:
                        seen.add(key)
                        yield p, d
                continue
            with open(p, errors="replace") as f:
                for ln in f:
                    i = ln.find("SUMMARY {")
                    if i >= 0:
                        try:
                            d = json.loads(ln[i + 8:])
                        except ValueError:
                            continue
                        key = json.dumps(d, sort_keys=True)
                        if key not in seen:
                            seen.add(key)
                            yield p, d
        except OSError:
            continue


def stage_stats(rows, col):
    vals = sorted(float(r[col]) for r in rows if r.get(col) not in ("", None))
    if not vals:
        return {}
    return {"p50": r2(pctl(vals, 0.5)), "p95": r2(pctl(vals, 0.95))}


STAGES = ("reassembly_ms", "queue_wait_ms", "decode_ms", "infer_ms", "annotate_ms",
          "offload_wall_ms", "offload_net_ms", "reply_ms", "service_ms")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("run_dir")
    ap.add_argument("-o", "--out", default="", help="output dir (default <run_dir>/metrics)")
    args = ap.parse_args()
    root = os.path.abspath(args.run_dir)
    out_dir = args.out or os.path.join(root, "metrics")
    os.makedirs(out_dir, exist_ok=True)

    hits = find_files(root)

    # ---------------- per-frame: server timing rows (+ sender RTT join) -------
    frame_rows = []
    for p in hits["timing"]:
        with open(p) as f:
            for row in csv.DictReader(f):
                row["_file"] = os.path.relpath(p, root)
                frame_rows.append(row)
    rtt_by_iid = {}
    for p in hits["rtt"]:
        with open(p) as f:
            for row in csv.DictReader(f):
                try:
                    rtt_by_iid.setdefault(row["image_id"], []).append(
                        (float(row["rtt_ms"]), int(row.get("t_reply_ns") or 0)))
                except (KeyError, ValueError):
                    pass

    # sender per-image send anchors: image_id -> [(t_send_ns, t_send_end_ns, file)]
    send_by_iid = {}
    for p in hits["sender"]:
        rel = os.path.relpath(p, root)
        with open(p) as f:
            for row in csv.DictReader(f):
                try:
                    ts, te = int(row.get("t_send_ns") or 0), int(row.get("t_send_end_ns") or 0)
                    if ts > 0:
                        send_by_iid.setdefault(row["image_id"], []).append((ts, te, rel))
                except (KeyError, ValueError):
                    pass

    # ---- path decomposition: join server anchors with sender anchors ---------
    # Same-host clock only (rfsim: containers share the kernel clock). Legs:
    #   ul_first_ms    send-start -> first chunk seen at server (UL head)
    #   ul_delivery_ms send-start -> reassembly complete        (full UL window)
    #   dl_ms          reply-send start -> reply reassembled at sender (DL leg)
    #   e2e_ms         send-start -> reply reassembled          (~ app RTT)
    # Clock sanity: negative UL beyond -2 ms => different clocks (OTA) -> blank.
    path_samples = {}   # sender file -> {leg: [values]}
    clock_suspect = 0
    for row in frame_rows:
        iid = row.get("image_id")
        t_first = int(row.get("t_first_ns") or 0)
        t_enq = int(row.get("t_enq_ns") or 0)
        t_rstart = int(row.get("t_reply_start_ns") or 0)
        cands = [c for c in send_by_iid.get(iid, ())
                 if t_first and c[0] and -2e6 < t_first - c[0] < 60e9]
        if not cands and send_by_iid.get(iid):
            clock_suspect += 1
        if not cands:
            continue
        ts, te, sfile = min(cands, key=lambda c: abs(t_first - c[0]))
        row["t_send_ns"] = ts
        row["ul_first_ms"] = r2((t_first - ts) / 1e6)
        if t_enq:
            row["ul_delivery_ms"] = r2((t_enq - ts) / 1e6)
        # reply match: image_ids restart per pass/run, so pick the reply whose
        # arrival is in THIS send's window (not "the only one with this iid")
        rp = [r_ for r_ in rtt_by_iid.get(iid, ())
              if r_[1] and 0 < r_[1] - ts < 60e9]
        if len(rp) == 1 and t_rstart:
            dl = (rp[0][1] - t_rstart) / 1e6
            if dl > -2:                      # clock/pairing sanity
                row["dl_ms"] = r2(dl)
                row["e2e_ms"] = r2((rp[0][1] - ts) / 1e6)
        d = path_samples.setdefault(sfile, {})
        for leg in ("ul_first_ms", "ul_delivery_ms", "dl_ms", "e2e_ms"):
            if row.get(leg) not in ("", None):
                d.setdefault(leg, []).append(float(row[leg]))

    per_frame_path = os.path.join(out_dir, "metrics_per_frame.csv")
    with open(per_frame_path, "w", newline="") as f:
        cols = ["t_done_ns", "image_id", "src_ip", "src_port", "backend", "status",
                "n_dets", "bytes_img"] + list(STAGES) + \
               ["bytes_up", "bytes_down", "app_rtt_ms",
                "t_send_ns", "ul_first_ms", "ul_delivery_ms", "dl_ms", "e2e_ms", "_file"]
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for row in frame_rows:
            iid = row.get("image_id")
            ms = rtt_by_iid.get(iid)
            row["app_rtt_ms"] = r2(ms[0][0]) if ms and len(ms) == 1 else ""
            w.writerow(row)

    # ---------------- per-app rows --------------------------------------------
    apps = []      # list of dicts -> metrics_per_app.csv

    # (a) server side: one row per (timing file, src_ip, backend)
    by_src = {}
    for row in frame_rows:
        key = (row["_file"], row.get("src_ip", "?"), row.get("backend", "?"))
        by_src.setdefault(key, []).append(row)
    for (fp, src, backend), rows in sorted(by_src.items()):
        ok = [r for r in rows if r.get("status") == "2"]
        tspan = [int(r["t_done_ns"]) for r in rows if r.get("t_done_ns", "").isdigit()]
        dur = (max(tspan) - min(tspan)) / 1e9 if len(tspan) > 1 else 0.0
        a = {"role": "server", "name": "{}@{}".format(backend, src), "file": fp,
             "backend": backend, "src_ip": src,
             "frames": len(rows), "frames_ok": len(ok),
             "delivered_fps": r2(len(ok) / dur) if dur > 0 else "",
             "bytes_up": sum(int(r.get("bytes_up") or 0) for r in rows),
             "bytes_down": sum(int(r.get("bytes_down") or 0) for r in rows)}
        for stg in STAGES:
            s = stage_stats(rows, stg)
            a[stg.replace("_ms", "") + "_p50"] = s.get("p50", "")
            a[stg.replace("_ms", "") + "_p95"] = s.get("p95", "")
        apps.append(a)

    # (b) SUMMARY JSON producers
    for path, d in iter_summaries(hits["summaries"]):
        rel = os.path.relpath(path, root)
        if d.get("kind") in ("udp_yolo_run_summary", "udp_yolo_lifetime_totals"):
            if d.get("kind") == "udp_yolo_lifetime_totals":
                continue
            n, ap_, g = d.get("network", {}), d.get("application", {}), d.get("gpu", {})
            apps.append({
                "role": "server_run", "name": "udp_yolo_run", "file": rel,
                "frames": ap_.get("images_seen"), "frames_ok": ap_.get("images_completed"),
                "delivered_fps": ap_.get("completed_fps"),
                "delivery_pct": r2(100.0 * ap_["frame_delivery_ratio"])
                if ap_.get("frame_delivery_ratio") is not None else "",
                "mbps_ul": n.get("received_payload_mbps"),
                "chunk_loss_pct": n.get("chunk_loss_pct"),
                "kernel_drops": n.get("kernel_udp_drops"),
                "queue_dropped": g.get("queue_dropped_images"),
                "remote_failures": g.get("remote_failures"),
                "svc_ema_ms": g.get("service_ema_ms"),
                "mbps_dl": (d.get("reply") or {}).get("reply_dl_mbps"),
            })
            for ip_, pm in (d.get("per_source") or {}).items():
                pn, pa, pg = pm.get("network", {}), pm.get("application", {}), pm.get("gpu", {})
                apps.append({
                    "role": "server_run_src", "name": "udp_yolo_run@{}".format(ip_),
                    "file": rel, "src_ip": ip_,
                    "frames": pa.get("images_seen"), "frames_ok": pa.get("images_completed"),
                    "delivered_fps": pa.get("completed_fps"),
                    "delivery_pct": r2(100.0 * pa["frame_delivery_ratio"])
                    if pa.get("frame_delivery_ratio") is not None else "",
                    "mbps_ul": pn.get("received_payload_mbps"),
                    "chunk_loss_pct": pn.get("chunk_loss_pct"),
                    "queue_dropped": pg.get("queue_dropped_images"),
                    "remote_failures": pg.get("remote_failures"),
                    "mbps_dl": (pm.get("reply") or {}).get("reply_dl_mbps"),
                })
        elif d.get("kind") == "payload_stream_server":   # LiDAR / Message Log server
            e = d.get("echo") or {}
            apps.append({
                "role": "server_run", "name": d.get("tag", "payload") + "_server", "file": rel,
                "frames": d.get("payloads_seen"), "frames_ok": d.get("payloads_completed"),
                "delivered_fps": r2(d["payloads_completed"] / d["duration_s"]) if d.get("duration_s") else "",
                "delivery_pct": r2(100.0 * d["delivery_ratio"]) if d.get("delivery_ratio") is not None else "",
                "mbps_ul": d.get("received_payload_mbps"), "mbps_dl": e.get("dl_mbps")})
        elif "offered_totals" in d:                     # udp_yolo sender
            tot = d["offered_totals"]
            row = {"role": "sender", "name": d.get("tag", "sender"), "file": rel,
                   "frames": tot.get("images_sent"),
                   "offered_fps": r2(tot["images_sent"] / tot["elapsed_s"])
                   if tot.get("elapsed_s") else "",
                   "mbps_ul": tot.get("offered_payload_mbps"),
                   "send_errors": tot.get("send_errors")}
            dl = d.get("downlink") or {}
            if dl:
                row["mbps_dl"] = dl.get("dl_mbps")
                row["frames_ok"] = dl.get("annotated_images_recv")
                if row["frames"]:
                    row["delivery_pct"] = r2(100.0 * dl.get("annotated_images_recv", 0)
                                             / row["frames"])
            rtt = d.get("app_rtt_ms") or {}
            if rtt:
                row.update({"rtt_src": "app(UL+server+DL)", "rtt_n": rtt.get("n"),
                            "rtt_p50": rtt.get("p50"), "rtt_p95": rtt.get("p95"),
                            "rtt_p99": rtt.get("p99"), "rtt_mean": rtt.get("mean"),
                            "rtt_max": rtt.get("max")})
            apps.append(row)
        elif "rtt_ms" in d and ("loss_pct" in d or "lost" in d):   # telemetry
            rtt = d.get("rtt_ms") or {}
            apps.append({
                "role": "telemetry", "name": d.get("tag", "telem"), "file": rel,
                "frames": d.get("sent"), "frames_ok": d.get("recv"),
                "offered_fps": d.get("rate_hz"),
                "mbps_ul": r2((d.get("uplink_kbps") or 0) / 1e3),
                "loss_pct": d.get("loss_pct"),
                "rtt_src": "echo", "rtt_p50": rtt.get("p50"), "rtt_p95": rtt.get("p95"),
                "rtt_p99": rtt.get("p99"), "rtt_mean": rtt.get("mean"),
                "rtt_max": rtt.get("max")})

    # (b2) path-decomposition rows (one per sender file that joined)
    for sfile, legs in sorted(path_samples.items()):
        row = {"role": "path", "name": "path:" + os.path.basename(sfile), "file": sfile,
               "frames": len(legs.get("ul_first_ms", legs.get("e2e_ms", [])))}
        for leg, vals in legs.items():
            sv = sorted(vals)
            base = leg.replace("_ms", "")
            row[base + "_p50"] = r2(pctl(sv, 0.5))
            row[base + "_p95"] = r2(pctl(sv, 0.95))
        apps.append(row)

    # (c) per-second capture files -> mean/p95 Mbps per column
    for p in hits["persec"]:
        try:
            with open(p) as f:
                rows = [r for r in csv.DictReader(f)]
        except OSError:
            continue
        if not rows:
            continue
        for col in rows[0]:
            if col == "time_s" or not (col.endswith("_UL") or col.endswith("_DL")):
                continue
            vals = sorted(float(r[col]) for r in rows if r.get(col) not in ("", None))
            if not vals or sum(vals) == 0:
                continue
            apps.append({"role": "persec", "name": col, "file": os.path.relpath(p, root),
                         "mbps_ul" if col.endswith("_UL") else "mbps_dl": r2(st.mean(vals)),
                         "mbps_p95": r2(pctl(vals, 0.95))})

    per_app_path = os.path.join(out_dir, "metrics_per_app.csv")
    cols = ["role", "name", "file", "src_ip", "backend", "frames", "frames_ok",
            "offered_fps", "delivered_fps", "delivery_pct", "mbps_ul", "mbps_dl",
            "mbps_p95", "chunk_loss_pct", "loss_pct", "kernel_drops", "queue_dropped",
            "remote_failures", "send_errors", "svc_ema_ms",
            "rtt_src", "rtt_n", "rtt_p50", "rtt_p95", "rtt_p99", "rtt_mean", "rtt_max",
            "bytes_up", "bytes_down"] + \
        [s.replace("_ms", "") + q for s in STAGES for q in ("_p50", "_p95")] + \
        [leg + q for leg in ("ul_first", "ul_delivery", "dl", "e2e")
         for q in ("_p50", "_p95")]
    with open(per_app_path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for a in apps:
            w.writerow(a)

    # ---------------- digest ---------------------------------------------------
    print("run dir : {}".format(root))
    print("found   : {} timing csv, {} sender csv, {} rtt csv, {} persec csv, {} summary sources".format(
        len(hits["timing"]), len(hits["sender"]), len(hits["rtt"]), len(hits["persec"]),
        len(set(p for p, _ in iter_summaries(hits["summaries"])))))
    print("frames  : {} rows -> {}".format(len(frame_rows),
                                           os.path.relpath(per_frame_path, root)))
    print("apps    : {} rows -> {}".format(len(apps), os.path.relpath(per_app_path, root)))
    for a in apps:
        if a["role"] in ("sender", "telemetry", "server_run_src"):
            print("  [{:<14}] {:<22} fps={}/{} deliv={}% UL={} DL={} loss={} rtt p50/p95/p99={}/{}/{} ms".format(
                a["role"], a["name"],
                a.get("delivered_fps", a.get("offered_fps", "")), a.get("offered_fps", ""),
                a.get("delivery_pct", ""), a.get("mbps_ul", ""), a.get("mbps_dl", ""),
                a.get("loss_pct", a.get("chunk_loss_pct", "")),
                a.get("rtt_p50", "-"), a.get("rtt_p95", "-"), a.get("rtt_p99", "-")))
        elif a["role"] == "path":
            print("  [path          ] {:<22} n={} UL(first/full) p50={}/{} ms  DL p50={} ms  e2e p50/p95={}/{} ms".format(
                a["name"], a.get("frames", ""),
                a.get("ul_first_p50", "-"), a.get("ul_delivery_p50", "-"),
                a.get("dl_p50", "-"), a.get("e2e_p50", "-"), a.get("e2e_p95", "-")))
    if clock_suspect:
        print("  ! {} frames had send-anchors but no clock-consistent match "
              "(different hosts/clocks? OTA?) — path legs blanked for those".format(
                  clock_suspect))
    return 0


if __name__ == "__main__":
    sys.exit(main())
