"""Persistent GPU inference server for HCC offload — runs ON an HCC GPU node.

The udp_yolo server (workstation, --infer-backend tcp://...) forwards each
completed JPEG here over a persistent TCP connection (through the SSH tunnel
login node -> compute node) and gets detections + per-stage timings back. The
model loads ONCE per job; per-frame cost is steady-state GPU time only. This is
the "allocate once, keep it alive" design — SLURM gates only the job start,
never a frame.

Wire protocol (big-endian, exact-read framing), one request/response per image:
  request : [u32 req_id][u8 flags][u8 jpeg_quality][u32 img_len][img bytes]
              flags bit0 = want annotated JPEG back
  response: [u32 req_id][u32 json_len][json][u32 ann_len][annotated bytes]
              json = {"ok", "n_dets", "boxes"(<=32), "decode_ms", "infer_ms",
                      "annotate_ms", "total_ms", "device", "host",
                      "batch_size", "batch_infer_ms", "batch_wait_ms"}
All remote times are DURATIONS on this host's clock (clock-skew-free by
construction); the workstation measures the offload wall time on its own clock
and derives network overhead = wall - total_ms. `total_ms` therefore covers
EVERYTHING server-side from "request fully received" to "response handed to the
kernel", INCLUDING batch queue wait — otherwise the client's
offload_net = wall - total_ms would silently absorb our batching delay and look
like network cost.

---------------------------------------------------------------------------
2026-08-12 OPTIMISATION PASS. Measured before this change (n46 OTA campaign):
    offload_wall p50 19.5 ms | offload_net p50 3.3 ms  => remote total 16.2 ms
    of which infer 9.7 ms — so ~6.5 ms/frame was NON-GPU work on this node,
    and a faster V100 could not help. Three changes:

  (2) DECODE: PIL Image.open(...).convert("RGB") -> cv2.imdecode (BGR ndarray,
      which is Ultralytics' native input, so no extra colour conversion or copy).
      Falls back to PIL if cv2 is unavailable.

  (3) PIPELINING: requests no longer execute on the connection thread. Reader
      threads enqueue jobs and a single batcher thread owns the GPU. With N
      client workers (= N connections, each blocking one request) there are up
      to N jobs resident, so the GPU is never idle waiting on one socket.

  (4) BATCHING: the batcher drains up to --batch-max jobs (waiting at most
      --batch-wait-ms for stragglers) and runs ONE model() call over the list.
      This is what actually uses a V100 — one 640x360 image at a time is the
      worst possible shape for it.

  NOTE batch size is bounded by concurrent in-flight requests, i.e. by the
  udp_yolo server's --workers. Running --batch-max 8 against --workers 2 will
  never batch more than 2. Set workers >= batch-max.
---------------------------------------------------------------------------

Run (inside the sbatch job):
  python3 hcc_infer_server.py --port 9300 --model /work/.../yolo11n.pt \
      --batch-max 8 --batch-wait-ms 4
Selftest anywhere (no GPU): PYTHONPATH=<stubs> python3 hcc_infer_server.py ...
"""
import argparse
import io
import json
import os
import queue
import socket
import struct
import sys
import threading
import time

from PIL import Image
from ultralytics import YOLO

try:                      # (2) cv2 is the fast decode path; PIL is the fallback
    import cv2
    import numpy as np
    HAVE_CV2 = True
except Exception:
    HAVE_CV2 = False

REQ_HDR = struct.Struct(">IBBI")     # req_id, flags, jpeg_quality, img_len
FLAG_ANNOTATED = 0x01


def recv_exact(conn, n):
    buf = b""
    while len(buf) < n:
        c = conn.recv(n - len(buf))
        if not c:
            return None
        buf += c
    return buf


def decode_image(img_bytes):
    """JPEG bytes -> array Ultralytics accepts. cv2 gives a BGR ndarray, which
    is its native input; PIL needs an RGB convert plus a copy. Returns
    (image, used_cv2)."""
    if HAVE_CV2:
        arr = cv2.imdecode(np.frombuffer(img_bytes, np.uint8), cv2.IMREAD_COLOR)
        if arr is not None:
            return arr, True
    return Image.open(io.BytesIO(img_bytes)).convert("RGB"), False


class Job(object):
    __slots__ = ("req_id", "conn", "lock", "flags", "quality", "blob",
                 "t_arrive", "t_deq")

    def __init__(self, req_id, conn, lock, flags, quality, blob, t_arrive):
        self.req_id = req_id
        self.conn = conn
        self.lock = lock
        self.flags = flags
        self.quality = quality
        self.blob = blob
        self.t_arrive = t_arrive     # request fully read off the socket
        self.t_deq = 0.0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=int(os.environ.get("HCC_INFER_PORT", "9300")))
    ap.add_argument("--model", default=os.environ.get("YOLO_W", "yolo11n.pt"))
    ap.add_argument("--csv", default="",
                    help="optional per-request CSV on this host (debug; the "
                         "workstation's timing CSV is the primary record)")
    ap.add_argument("--stats-every", type=int, default=100,
                    help="print a stats line every N requests")
    ap.add_argument("--batch-max", type=int, default=8,
                    help="(4) max images per model() call. Bounded in practice by "
                         "the client's --workers, since each worker keeps only one "
                         "request in flight")
    ap.add_argument("--batch-wait-ms", type=float, default=4.0,
                    help="(4) how long the batcher waits for stragglers after the "
                         "first job arrives. Trades a little latency for batch "
                         "size; 0 disables batching (immediate single-image calls)")
    args = ap.parse_args()

    t0 = time.time()
    model = YOLO(args.model)
    try:
        import torch
        device = torch.cuda.get_device_name(0) if torch.cuda.is_available() else "CPU"
    except Exception:
        device = "CPU"
    # Warm-up: burn CUDA context + cuDNN autotune NOW so the first real frame
    # is steady-state, not the ~7 s cold-start. Warm the BATCHED path too — a
    # batched call re-autotunes for the new input shape, so warming only the
    # single-image path leaves that cost on the first real batch.
    try:
        model(Image.new("RGB", (640, 640)), verbose=False)
        if args.batch_max > 1:
            model([Image.new("RGB", (640, 640))] * min(args.batch_max, 4), verbose=False)
    except Exception as e:
        print("warm-up failed (continuing): {}".format(e), flush=True)
    host = os.uname()[1]
    print("READY host={} device={} model={} decode={} batch_max={} batch_wait_ms={} "
          "startup_ms={:.0f}".format(host, device, args.model,
                                     "cv2" if HAVE_CV2 else "PIL",
                                     args.batch_max, args.batch_wait_ms,
                                     (time.time() - t0) * 1e3), flush=True)

    names = dict(model.names) if hasattr(model.names, "items") else {
        i: n for i, n in enumerate(model.names)}

    csv_fh = None
    csv_lock = threading.Lock()
    if args.csv:
        csv_fh = open(args.csv, "a", buffering=1)
        csv_fh.write("t_done_ns,req_id,bytes_in,ok,n_dets,decode_ms,infer_ms,"
                     "annotate_ms,total_ms,batch_size,peer\n")

    stats = {"n": 0, "infer_ms_sum": 0.0, "batch_sum": 0, "batches": 0}
    slock = threading.Lock()
    jobs = queue.Queue()

    def respond(job, ok, n_dets, boxes, ann, decode_ms, infer_ms, annotate_ms,
                batch_size, batch_infer_ms, wait_ms):
        total_ms = (time.time() - job.t_arrive) * 1e3
        meta = json.dumps({"ok": ok, "n_dets": n_dets, "boxes": boxes,
                           "decode_ms": round(decode_ms, 2),
                           "infer_ms": round(infer_ms, 2),
                           "annotate_ms": round(annotate_ms, 2),
                           "total_ms": round(total_ms, 2),
                           "batch_size": batch_size,
                           "batch_infer_ms": round(batch_infer_ms, 2),
                           "batch_wait_ms": round(wait_ms, 2),
                           "device": device, "host": host},
                          separators=(",", ":")).encode()
        pkt = (struct.pack(">II", job.req_id, len(meta)) + meta
               + struct.pack(">I", len(ann)) + ann)
        try:
            with job.lock:            # one sender at a time per connection
                job.conn.sendall(pkt)
        except OSError:
            return
        if csv_fh:
            with csv_lock:
                csv_fh.write("{},{},{},{},{},{:.2f},{:.2f},{:.2f},{:.2f},{},{}\n".format(
                    time.time_ns(), job.req_id, len(job.blob), ok, n_dets,
                    decode_ms, infer_ms, annotate_ms, total_ms, batch_size, ""))

    def run_batch(batch):
        """(3)+(4) one GPU call for the whole batch, then per-job annotate+reply."""
        t_dec0 = time.time()
        imgs, decoded_ok = [], []
        for j in batch:
            try:
                im, _ = decode_image(j.blob)
                imgs.append(im)
                decoded_ok.append(True)
            except Exception as e:
                imgs.append(None)
                decoded_ok.append(False)
                print("req {} decode failed: {}".format(j.req_id, e), flush=True)
        decode_ms_total = (time.time() - t_dec0) * 1e3

        live = [i for i, okd in enumerate(decoded_ok) if okd]
        results = [None] * len(batch)
        batch_infer_ms = 0.0
        if live:
            t_i0 = time.time()
            try:
                out = model([imgs[i] for i in live], verbose=False)
                for k, i in enumerate(live):
                    results[i] = out[k]
            except Exception as e:
                print("batch infer failed ({} imgs): {}".format(len(live), e), flush=True)
            batch_infer_ms = (time.time() - t_i0) * 1e3

        per_img_infer = batch_infer_ms / max(1, len(live))
        per_img_decode = decode_ms_total / max(1, len(batch))
        for i, j in enumerate(batch):
            r = results[i]
            ok, n_dets, boxes, ann, annotate_ms = (1 if r is not None else 0), 0, [], b"", 0.0
            if r is not None:
                try:
                    if r.boxes is not None:
                        n_dets = int(len(r.boxes))
                        for b in list(r.boxes)[:32]:
                            cls = int(b.cls[0])
                            boxes.append({"cls": cls, "name": names.get(cls, str(cls)),
                                          "conf": round(float(b.conf[0]), 3),
                                          "xyxy": [round(float(v), 1) for v in b.xyxy[0]]})
                    if j.flags & FLAG_ANNOTATED:
                        t_c = time.time()
                        try:
                            arr = r.plot()          # BGR ndarray with boxes drawn
                            q = max(1, min(100, j.quality or 80))
                            if HAVE_CV2:
                                okj, buf = cv2.imencode(
                                    ".jpg", arr, [int(cv2.IMWRITE_JPEG_QUALITY), q])
                                ann = buf.tobytes() if okj else b""
                            else:
                                bo = io.BytesIO()
                                Image.fromarray(arr[:, :, ::-1]).save(
                                    bo, format="JPEG", quality=q)
                                ann = bo.getvalue()
                        except Exception:
                            ann = b""               # stub/edge: no annotated image
                        annotate_ms = (time.time() - t_c) * 1e3
                except Exception as e:
                    ok = 0
                    print("req {} post failed: {}".format(j.req_id, e), flush=True)
            wait_ms = (j.t_deq - j.t_arrive) * 1e3
            respond(j, ok, n_dets, boxes, ann, per_img_decode, per_img_infer,
                    annotate_ms, len(batch), batch_infer_ms, wait_ms)

        with slock:
            stats["n"] += len(batch)
            stats["infer_ms_sum"] += batch_infer_ms
            stats["batches"] += 1
            stats["batch_sum"] += len(batch)
            if stats["n"] % max(1, args.stats_every) < len(batch):
                print("served {}  mean_batch={:.1f}  mean_batch_infer={:.1f} ms"
                      "  eff_per_img={:.1f} ms".format(
                          stats["n"], stats["batch_sum"] / stats["batches"],
                          stats["infer_ms_sum"] / stats["batches"],
                          stats["infer_ms_sum"] / stats["n"]), flush=True)

    def batcher():
        wait_s = max(0.0, args.batch_wait_ms / 1000.0)
        bmax = max(1, args.batch_max)
        while True:
            first = jobs.get()
            first.t_deq = time.time()
            batch = [first]
            if bmax > 1 and wait_s > 0:
                deadline = time.time() + wait_s
                while len(batch) < bmax:
                    left = deadline - time.time()
                    if left <= 0:
                        break
                    try:
                        j = jobs.get(timeout=left)
                    except queue.Empty:
                        break
                    j.t_deq = time.time()
                    batch.append(j)
            run_batch(batch)

    threading.Thread(target=batcher, daemon=True).start()

    def handle(conn, peer):
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        send_lock = threading.Lock()
        print("conn from {}:{}".format(*peer), flush=True)
        try:
            while True:
                hdr = recv_exact(conn, REQ_HDR.size)
                if hdr is None:
                    break
                req_id, flags, quality, ilen = REQ_HDR.unpack(hdr)
                img_bytes = recv_exact(conn, ilen)
                if img_bytes is None:
                    break
                # (3) hand off and go straight back to reading — the GPU is the
                # batcher's problem, not this socket's.
                jobs.put(Job(req_id, conn, send_lock, flags, quality,
                             img_bytes, time.time()))
        finally:
            conn.close()
            print("conn closed {}:{}".format(*peer), flush=True)

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((args.host, args.port))
    srv.listen(16)
    print("LISTENING {}:{}".format(args.host, args.port), flush=True)
    while True:
        conn, peer = srv.accept()
        threading.Thread(target=handle, args=(conn, peer), daemon=True).start()


if __name__ == "__main__":
    sys.exit(main())
