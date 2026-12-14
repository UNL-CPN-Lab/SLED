#!/usr/bin/env python3
# Code written by Anthropic Claude (Claude Code), direction by Avhi Biswas (2026).
"""cl_label_server.py: the CL slice's labeller, on 2 V100s at HCC (cl_label_job.slurm).

Every camera frame from the workstation's camera server (its "hcc" compute tier, tcp://10.55.0.1:9302 through the
ssh tunnel) is labelled by YOLO12x (best_weed.pt):

  * the reply goes straight back: the annotated image (boxes >= ANNOTATE_CONF) and the boxes, plus the latest
    training report ("train"), which the camera server forwards to the UE with the image;
  * the frame and its label go to the shared /work spool for the online trainer (cl_online_trainer.py), by the
    three-way rule in cl_policy.py: all boxes confident -> a training frame; any box uncertain -> set aside for
    human review (never trained on); no box -> a "no weeds" frame, capped at NEG_CAP_FRAC. Every HELDOUT_EVERY-th
    usable frame is held out for scoring instead.

Wire protocol: unchanged from compute/hpc/hcc_infer_server.py, so the camera server needs no new code path.
  request : [u32 req_id][u8 flags][u8 jpeg_quality][u32 img_len][img bytes]       flags bit0 = annotated reply
  response: [u32 req_id][u32 json_len][json][u32 ann_len][annotated bytes]
  json    : ok, n_dets, boxes (<= 32), decode_ms, infer_ms, annotate_ms, total_ms, device, host, batch_size,
            batch_infer_ms, batch_wait_ms, cl (this frame's decision), train (the latest training report summary)

One model copy per GPU (--devices 0,1), all pulling from one queue, so the two V100s take frames in turn.

    python cl_label_server.py serve --root <HCC_CL_ROOT> --devices 0,1
    python cl_label_server.py probe --host 127.0.0.1 --port 9302           (one tiny frame, prints the reply)
"""
import argparse
import base64
import collections
import hashlib
import json
import os
import queue
import socket
import struct
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
CL = os.path.dirname(HERE)
if CL not in sys.path:
    sys.path.insert(0, CL)

import cl_policy as P          # noqa: E402
import config_cl as C          # noqa: E402

REQ_HDR = struct.Struct(">IBBI")
FLAG_ANNOTATED = 0x01
# a valid 64x64 grey JPEG, for the probe (no image library needed on the workstation)
PROBE_JPEG = base64.b64decode(
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDABALDA4MChAODQ4SERATGCgaGBYWGDEjJR0oOjM9PDkzODdASFxOQERXRTc4UG1RV19i"
    "Z2hnPk1xeXBkeFxlZ2P/2wBDARESEhgVGC8aGi9jQjhCY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2Nj"
    "Y2NjY2NjY2P/wAARCABAAEADASIAAhEBAxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUF"
    "BAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVW"
    "V1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi"
    "4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3AAEC"
    "AxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVm"
    "Z2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq"
    "8vP09fb3+Pn6/9oADAMBAAIRAxEAPwAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooA"
    "KKKKACiiigAooooA/9k=")


def log(msg):
    print("%s cl_label: %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


def recv_exact(conn, n):
    buf = b""
    while len(buf) < n:
        c = conn.recv(n - len(buf))
        if not c:
            return None
        buf += c
    return buf


# ===================================================================================== the model (real or test)
class Pred(object):
    """One frame's prediction: boxes = [{cls, name, conf, xywhn, xyxy}] at conf >= CONF_FLOOR; raw = the model's
    own result object (used to draw the annotated image)."""
    __slots__ = ("boxes", "raw")

    def __init__(self, boxes, raw=None):
        self.boxes, self.raw = boxes, raw


class YoloTeacher(object):
    """YOLO12x on one GPU."""

    def __init__(self, path, device):
        from ultralytics import YOLO
        self.m = YOLO(path)
        self.device = device
        self.names = dict(self.m.names) if hasattr(self.m.names, "items") else dict(enumerate(self.m.names))
        if self.names != C.CLASS_NAMES:
            raise ValueError("teacher classes %r, expected %r" % (self.names, C.CLASS_NAMES))
        import numpy as np
        self.m(np.zeros((360, 640, 3), np.uint8), imgsz=C.TEACHER_IMGSZ, device=device, verbose=False)   # warm-up

    def predict(self, images):
        out = self.m(images, conf=C.CONF_FLOOR, imgsz=C.TEACHER_IMGSZ, device=self.device, verbose=False)
        preds = []
        for r in out:
            boxes = []
            if r.boxes is not None and len(r.boxes):
                for c, k, n, x in zip(r.boxes.conf.tolist(), r.boxes.cls.tolist(), r.boxes.xywhn.tolist(),
                                      r.boxes.xyxy.tolist()):
                    boxes.append({"cls": int(k), "name": self.names.get(int(k), str(int(k))), "conf": round(c, 4),
                                  "xywhn": [min(1.0, max(0.0, v)) for v in n], "xyxy": [round(v, 1) for v in x]})
            preds.append(Pred(boxes, r))
        return preds

    @staticmethod
    def plot(pred, min_conf):
        r = pred.raw
        if r.boxes is not None and len(r.boxes):
            r = r[r.boxes.conf >= min_conf]
        return r.plot()                                      # BGR ndarray with the boxes drawn


# ===================================================================================== the spool and the report
class Spool(object):
    """Writes labelled frames to the shared /work spool, in a writer thread (the reply never waits for the disk).
    A frame is ready for the trainer when its label file exists: the image is written first, then the label."""

    def __init__(self, root):
        self.d = C.spool_dirs(root)
        for k in ("train_img", "train_lbl", "held_img", "held_lbl", "aside"):
            os.makedirs(self.d[k], exist_ok=True)
        self.c = collections.Counter()
        self.lock = threading.Lock()
        self.seq = 0
        self.usable = 0
        self.aside = collections.deque(sorted(os.path.join(self.d["aside"], f)
                                              for f in os.listdir(self.d["aside"]) if f.endswith(".jpg")))
        self.pending_cache = (0.0, 0)
        self.q = queue.Queue(maxsize=1024)
        threading.Thread(target=self._writer, daemon=True).start()

    def pending(self):
        """Frames waiting for the trainer (re-counted at most every 2 s)."""
        t, n = self.pending_cache
        if time.time() - t > 2.0:
            n = sum(1 for f in os.listdir(self.d["train_lbl"]) if f.endswith(".txt"))
            self.pending_cache = (time.time(), n)
        return n

    def offer(self, blob, decision, kept, reason):
        """Queue a frame for the spool by its decision. Returns where it goes: train | heldout | aside | skipped."""
        with self.lock:
            self.seq += 1
            name = "%013d_%09d" % (int(time.time() * 1000), self.seq)
            self.c[decision] += 1
            if decision == P.REVIEW:
                where = "aside"
            elif decision == P.NEGATIVE and self.c["neg_used"] + 1 > P.max_negatives(self.c["acc_used"],
                                                                                    C.NEG_CAP_FRAC):
                self.c["neg_capped"] += 1
                return "skipped"
            else:
                self.usable += 1
                # held out by CONTENT, not by position: a looping camera pool (or a still scene) repeats the same
                # frame, and a position-based split would score the student on copies of frames it trained on
                if int(hashlib.sha1(blob).hexdigest()[:8], 16) % C.HELDOUT_EVERY == 0:
                    where = "heldout"
                elif self.pending() >= C.SPOOL_MAX_PENDING:
                    self.c["spool_full"] += 1
                    return "skipped"
                else:
                    where = "train"
                self.c["acc_used" if decision == P.ACCEPT else "neg_used"] += 1
        try:
            self.q.put_nowait((where, name, blob, P.yolo_label_text(kept), reason))
        except queue.Full:
            with self.lock:
                self.c["writer_full"] += 1
            return "skipped"
        return where

    def _write(self, path, data):
        tmp = path + ".tmp"
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)

    def _writer(self):
        while True:
            where, name, blob, label, reason = self.q.get()
            try:
                if where == "aside":
                    p = os.path.join(self.d["aside"], name)
                    self._write(p + ".jpg", blob)
                    self._write(p + ".json", json.dumps({"reason": reason}).encode())
                    self.aside.append(p + ".jpg")
                    while len(self.aside) > C.ASIDE_MAX:
                        old = self.aside.popleft()
                        for f in (old, old[:-4] + ".json"):
                            try:
                                os.remove(f)
                            except OSError:
                                pass
                else:
                    img, lbl = ("train_img", "train_lbl") if where == "train" else ("held_img", "held_lbl")
                    self._write(os.path.join(self.d[img], name + ".jpg"), blob)
                    self._write(os.path.join(self.d[lbl], name + ".txt"), label.encode())   # last: frame ready
                with self.lock:
                    self.c["written_" + where] += 1
            except OSError as e:
                with self.lock:
                    self.c["write_errors"] += 1
                if self.c["write_errors"] <= 3:
                    log("spool write failed: %s" % e)


def train_summary(report, stats, now=None):
    """The short training report that rides in every reply (a few hundred bytes)."""
    now = time.time() if now is None else now
    if not report and not stats:
        return None
    s = {"v": 1, "note": "vs YOLO12x labels, not ground truth"}
    if stats:
        s.update({k: stats.get(k) for k in ("steps", "frames_trained", "lag_s", "frames_per_s", "loss")})
        s["stats_age_s"] = round(now - float(stats.get("t", now)), 1)
    ev = (report or {}).get("eval") or {}
    if ev:
        s["eval"] = {k: ev.get(k) for k in ("map50", "map", "precision", "recall", "frames")}
        s["eval"]["map50_per_class"] = {k: v.get("map50") for k, v in (ev.get("per_class") or {}).items()}
        s["eval"]["delta_map50"] = (report.get("delta") or {}).get("map50")
        s["eval_age_s"] = round(now - float(report.get("t", now)), 1)
    return s


class Reports(object):
    """The trainer's progress file and the scorer's report, re-read at most every REPORT_REFRESH_S."""

    def __init__(self, root):
        self.dir = C.spool_dirs(root)["reports"]
        self.t = 0.0
        self.cached = None

    @staticmethod
    def _load(path):
        try:
            with open(path) as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return None

    def summary(self):
        if time.time() - self.t >= C.REPORT_REFRESH_S:
            self.t = time.time()
            self.cached = train_summary(self._load(os.path.join(self.dir, "latest_report.json")),
                                        self._load(os.path.join(self.dir, "trainer_stats.json")))
        return self.cached


# ===================================================================================== the server
class Job(object):
    __slots__ = ("req_id", "conn", "lock", "flags", "quality", "blob", "t_arrive", "t_deq")

    def __init__(self, req_id, conn, lock, flags, quality, blob, t_arrive):
        self.req_id, self.conn, self.lock, self.flags = req_id, conn, lock, flags
        self.quality, self.blob, self.t_arrive, self.t_deq = quality, blob, t_arrive, 0.0


class LabelServer(object):
    def __init__(self, teachers, spool, reports, host_name=None):
        import cv2
        import numpy as np
        self.cv2, self.np = cv2, np
        self.teachers = teachers                             # one per GPU
        self.spool, self.reports = spool, reports
        self.jobs = queue.Queue()
        self.c = collections.Counter()
        self.lock = threading.Lock()
        self.host = host_name or os.uname()[1]
        for k, t in enumerate(teachers):
            threading.Thread(target=self._batcher, args=(t, k), daemon=True).start()

    def _batcher(self, teacher, k):
        wait_s, bmax = C.BATCH_WAIT_MS / 1000.0, max(1, C.BATCH_MAX)
        while True:
            first = self.jobs.get()
            first.t_deq = time.time()
            batch = [first]
            deadline = time.time() + wait_s
            while len(batch) < bmax:
                left = deadline - time.time()
                if left <= 0:
                    break
                try:
                    j = self.jobs.get(timeout=left)
                except queue.Empty:
                    break
                j.t_deq = time.time()
                batch.append(j)
            self._run(teacher, k, batch)

    def _run(self, teacher, k, batch):
        t0 = time.time()
        imgs = [self.cv2.imdecode(self.np.frombuffer(j.blob, self.np.uint8), self.cv2.IMREAD_COLOR) for j in batch]
        decode_ms = (time.time() - t0) * 1e3 / len(batch)
        live = [i for i, im in enumerate(imgs) if im is not None]
        preds = [None] * len(batch)
        t1 = time.time()
        if live:
            try:
                for i, p in zip(live, teacher.predict([imgs[i] for i in live])):
                    preds[i] = p
            except Exception as e:
                log("GPU %d: batch of %d failed: %r" % (k, len(live), e))
        batch_infer_ms = (time.time() - t1) * 1e3
        train = self.reports.summary()
        for j, p in zip(batch, preds):
            ok, boxes, ann, annotate_ms, cl = 0, [], b"", 0.0, None
            if p is not None:
                ok = 1
                boxes = [{kk: b[kk] for kk in ("cls", "name", "conf", "xyxy")}
                         for b in p.boxes if b["conf"] >= C.ANNOTATE_CONF][:32]
                decision, kept, reason = P.classify(p.boxes, C.HIGH, C.LOW, C.CLASS_NAMES)
                cl = {"decision": decision, "to": self.spool.offer(j.blob, decision, kept, reason)}
                if j.flags & FLAG_ANNOTATED:
                    t2 = time.time()
                    try:
                        okj, buf = self.cv2.imencode(".jpg", teacher.plot(p, C.ANNOTATE_CONF),
                                                     [int(self.cv2.IMWRITE_JPEG_QUALITY), max(1, min(100, j.quality or 80))])
                        ann = buf.tobytes() if okj else b""
                    except Exception:
                        ann = b""
                    annotate_ms = (time.time() - t2) * 1e3
            meta = json.dumps({"ok": ok, "n_dets": len(boxes), "boxes": boxes, "decode_ms": round(decode_ms, 2),
                               "infer_ms": round(batch_infer_ms / max(1, len(live)), 2),
                               "annotate_ms": round(annotate_ms, 2),
                               "total_ms": round((time.time() - j.t_arrive) * 1e3, 2), "batch_size": len(batch),
                               "batch_infer_ms": round(batch_infer_ms, 2),
                               "batch_wait_ms": round((j.t_deq - j.t_arrive) * 1e3, 2),
                               "device": "gpu%d" % k, "host": self.host, "cl": cl, "train": train},
                              separators=(",", ":")).encode()
            pkt = struct.pack(">II", j.req_id, len(meta)) + meta + struct.pack(">I", len(ann)) + ann
            try:
                with j.lock:
                    j.conn.sendall(pkt)
            except OSError:
                pass
        with self.lock:
            self.c["frames"] += len(batch)
            self.c["gpu%d" % k] += len(batch)
            if self.c["frames"] % 600 < len(batch):
                log("frames %d (%s) spool %s" % (self.c["frames"], ", ".join("gpu%d %d" % (i, self.c["gpu%d" % i])
                                                                             for i in range(len(self.teachers))),
                                                 dict(self.spool.c)))

    def handle(self, conn, peer):
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        send_lock = threading.Lock()
        log("connection from %s:%d" % peer)
        try:
            while True:
                hdr = recv_exact(conn, REQ_HDR.size)
                if hdr is None:
                    break
                req_id, flags, quality, ilen = REQ_HDR.unpack(hdr)
                blob = recv_exact(conn, ilen)
                if blob is None:
                    break
                self.jobs.put(Job(req_id, conn, send_lock, flags, quality, blob, time.time()))
        finally:
            conn.close()

    def listen(self, port, host="0.0.0.0"):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((host, port))
        srv.listen(16)

        def loop():
            while True:
                try:
                    conn, peer = srv.accept()
                except OSError:
                    return
                threading.Thread(target=self.handle, args=(conn, peer), daemon=True).start()
        threading.Thread(target=loop, daemon=True).start()
        return srv


def probe(host, port, timeout=30.0):
    s = socket.create_connection((host, port), timeout=timeout)
    try:
        s.sendall(REQ_HDR.pack(1, FLAG_ANNOTATED, 80, len(PROBE_JPEG)) + PROBE_JPEG)
        req_id, n = struct.unpack(">II", recv_exact(s, 8))
        meta = json.loads(recv_exact(s, n).decode())
        (alen,) = struct.unpack(">I", recv_exact(s, 4))
        if alen:
            recv_exact(s, alen)
        meta["annotated_bytes"] = alen
        return meta
    finally:
        s.close()


def main(argv=None):
    ap = argparse.ArgumentParser(description="CL slice labeller (YOLO12x) at HCC")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("serve")
    a.add_argument("--root", default=C.HCC_ROOT)
    a.add_argument("--port", type=int, default=C.LABEL_PORT)
    a.add_argument("--model", default=None, help="default <root>/models/%s" % C.TEACHER_MODEL)
    a.add_argument("--devices", default="0,1", help="GPU indices, one model copy each")
    b = sub.add_parser("probe")
    b.add_argument("--host", default="127.0.0.1")
    b.add_argument("--port", type=int, default=C.WORKSTATION_TUNNEL_PORT)
    args = ap.parse_args(argv)
    if args.cmd == "probe":
        print(json.dumps(probe(args.host, args.port)))
        return 0
    model = args.model or os.path.join(C.spool_dirs(args.root)["models"], C.TEACHER_MODEL)
    t0 = time.time()
    teachers = [YoloTeacher(model, int(d)) for d in args.devices.split(",") if d.strip()]
    srv = LabelServer(teachers, Spool(args.root), Reports(args.root))
    srv.listen(args.port)
    log("LISTENING port %d model %s on %d GPU(s), ready in %.0f s" % (args.port, model, len(teachers), time.time() - t0))
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    sys.exit(main())
