"""
UDP YOLO server — chunked image reassembly, NO retransmission.

Runs in the core netns (same trick as the HTTP yolo + telemetry servers) so the
UE reaches it over the RAN at the data-plane gateway <host>:<port>/udp.

Why UDP: with HTTP/TCP a congested link only shows up as added latency, because
TCP retransmits hide the loss. Over raw UDP a lost datagram is lost for good —
one missing chunk means the JPEG cannot be reassembled and that image's
inference never happens. That converts link contention into *visible
application data loss*, which is the point of the slicing argument.

MEASUREMENT MODEL (2026-07-16) — does chunk loss explain the frame collapse?
----------------------------------------------------------------------------
This server is the AUTHORITATIVE measurement point for
  1. UDP chunk delivery      [network]
  2. image reconstruction    [application]
  3. GPU performance         [gpu]        (queue drops are NOT network loss)
The sender is authoritative only for OFFERED load (chunks / bytes sent).

An image of N chunks reconstructs only if ALL N chunks arrive. With a chunk
delivery probability p, the expected frame delivery is

    P(image complete) ~= p ** N        (e.g. p = 0.96, N = 67  ->  ~7%)

so a small UDP loss rate predicts an order-of-magnitude frame collapse.
At every run end the server prints

    predicted_frame_ratio = chunk_delivery_ratio ** mean_chunks_per_image

next to the OBSERVED frame delivery ratio. If the two agree, the frame
collapse is explained by network-layer chunk loss alone — not by an
application bug. That comparison is the single most important output.

Accounting rules:
  * an image is identified by (src_ip, src_port, image_id) — never id alone
  * on FIRST sight of an image: images_seen++, chunks_expected += total_chunks
  * only a NEW chunk index bumps chunks_received_unique / bytes_received;
    duplicates are counted separately, and chunks arriving for already
    completed / timed-out images count as duplicates (they never re-open
    accounting)
  * queue drops and decode failures happen AFTER complete reception — they
    are [gpu] metrics and are never counted as network loss
  * kernel socket-buffer drops are read via SO_RXQ_OVFL ancillary data
    (fallback: the drops column of /proc/net/udp)
  * a "run" = traffic delimited by --summary-idle seconds of silence; a
    SUMMARY JSON line is emitted at each run end and on shutdown (^C/SIGTERM)

QUEUED ARCHITECTURE (2026-07-15, per-source fairness 2026-08-11)
------------------------------------------------------------------------
The receive path NEVER blocks on inference. The recv loop reassembles an
image, drops it on a queue, and goes straight back to recvmsg(). Separate GPU
worker thread(s) drain the queues at the GPU's own pace, so the UE can push at
line rate and measured throughput is a property of the SLICE, not the GPU.

Queueing is PER SOURCE (src_ip = slice/UPF), drained round-robin: each source
gets its own bounded queue (--queue-max each), and workers take one image from
the next non-empty source in rotation. A flooding slice therefore fills and
drops from ITS OWN queue only — it cannot evict a quiet slice's images or
monopolise the GPU. Without this, the server itself manufactured cross-slice
interference that no RAN-side isolation could prevent, poisoning any
app-QoE-vs-slicing measurement. Overflow policy is unchanged: when a source's
queue is full its new images are DROPPED and counted — dropping, never
throttling.

GPU-RATE ADMISSION (2026-08-11): the queue holds only as much work as the GPU
can actually process. Each source may buffer at most --queue-budget-ms of GPU
time (depth x live EMA of measured per-image service time, fed back by the
workers); anything past that is overflow, refused AT ARRIVAL and counted in
queue_dropped_images. Self-calibrating — no configured fps assumptions: a
faster GPU admits a deeper queue, a slower GPU (or CPU fallback) admits less,
and a queued image is never older than ~budget_ms when the GPU reaches it.
Disabled automatically in --transfer-only (no GPU to protect) and by
--queue-budget-ms 0 (count cap only).

Wire format, request datagram (big-endian):
    [0:4]   image_id      uint32
    [4:8]   chunk_idx     uint32
    [8:12]  total_chunks  uint32
    [12:14] payload_len   uint16
    [14:14+payload_len]   JPEG bytes for this chunk
Header = 14 bytes, payload <= 1400 -> datagram <= 1414 (safe under 1500 MTU).

Response datagram (big-endian), sent by the worker after inference:
    [0:4]  image_id      uint32
    [4:5]  status        uint8   (2=complete+decoded, 1=complete+decode_fail,
                                   0=incomplete/timed out, 3=dropped, queue full)
    [5:9]  n_received    uint32
    [9:13] n_total       uint32
    [13:17] n_detections uint32
    [17:21] inference_ms  float32

Per-image CSV log: t_done_ns,image_id,n_recv,n_total,status,inference_ms,src_ip,src_port

Run:
    python3 server.py --port 9100 --log /app/log/udp_yolo_server.log
    python3 server.py --queue-max 512 --workers 1        # queue tuning
    python3 server.py --no-reply                          # pure fire-and-forget
    python3 server.py --summary-idle 30                   # run-boundary detection
"""

import argparse
import collections
import io
import json
import os
import queue
import signal
import socket
import struct
import sys
import threading
import time
from datetime import datetime

from PIL import Image
from ultralytics import YOLO

REQ_HDR = struct.Struct(">IIIH")     # image_id, chunk_idx, total_chunks, payload_len
RESP = struct.Struct(">IBIIIf")      # image_id, status, n_recv, n_total, n_dets, inf_ms

MODEL_NAME = os.environ.get("YOLO_MODEL", "yolo12n.pt")
IMAGE_TIMEOUT_S = float(os.environ.get("UDP_IMAGE_TIMEOUT", "12"))

SO_RXQ_OVFL = 40                # linux socket(7); not exposed by the socket module
UDP_IP_OVERHEAD = 28            # 8 B UDP + 20 B IPv4 per datagram (wire accounting)
DONE_TTL_S = 2 * IMAGE_TIMEOUT_S  # absorb late stragglers for completed/reaped images

COUNTER_KEYS = (
    "images_seen", "images_completed", "images_timeout",
    "chunks_expected", "chunks_received_unique",
    "duplicate_chunks", "malformed_chunks",
    "bytes_received",            # UNIQUE payload bytes (the network delivery metric)
    "raw_bytes_received",        # all datagram bytes incl. headers/dups/malformed
    "datagrams_received",
    "queue_dropped_images", "gpu_inferred_images", "decode_failures",
    "remote_failures",           # offload backend unreachable / errored (never silent)
    "reply_images_sent", "reply_chunks_sent", "reply_bytes_sent",  # DL (annotated mode)
)


def read_proc_udp_drops(port):
    """Fallback kernel-drop counter: sum the drops column of /proc/net/udp[6]
    for sockets bound to `port`. Returns None if unreadable."""
    total = None
    for path in ("/proc/net/udp", "/proc/net/udp6"):
        try:
            with open(path) as f:
                next(f)
                for line in f:
                    parts = line.split()
                    if len(parts) < 13:
                        continue
                    lport = int(parts[1].rsplit(":", 1)[1], 16)
                    if lport == port:
                        total = (total or 0) + int(parts[-1])
        except (OSError, ValueError, IndexError, StopIteration):
            continue
    return total


class FairQueue:
    """Per-source bounded FIFO queues drained round-robin — the slice-isolation
    queue. put_nowait(ip, item) raises queue.Full only on THAT source's limits,
    so one flooding slice can never evict or starve another slice's images;
    get() serves sources in rotation, one image each.

    GPU-rate admission (budget_ms > 0): a source may buffer at most budget_ms
    worth of GPU work — depth x EMA of the measured per-image service time
    (note_service() fed by the workers). The queue therefore only ever holds
    what the GPU can process within the budget; everything past that is
    overflow, refused AT ARRIVAL (queue.Full -> dropped + counted) instead of
    silently aging in a deep buffer. Self-calibrating: a faster GPU admits a
    deeper queue, a slower one (or CPU fallback) admits less. Until the first
    image completes the EMA is 0 and only the count cap bounds admission."""

    def __init__(self, per_source_max, budget_ms=0.0):
        self.max = per_source_max
        self.budget_ms = float(budget_ms)
        self.ema_ms = 0.0      # EMA of worker service time per image (ms)
        self.q = {}            # src_ip -> deque of items
        self.order = []        # round-robin rotation of known src_ips
        self.rr = 0
        self.cv = threading.Condition()

    def note_service(self, ms):
        """Workers report each image's service time; EMA (alpha=0.2) tracks it."""
        with self.cv:
            self.ema_ms = ms if self.ema_ms == 0.0 else 0.8 * self.ema_ms + 0.2 * ms

    def work_ms(self, ip=None):
        """Queued GPU work in ms — one source's, or the deepest source's."""
        with self.cv:
            if ip is not None:
                return len(self.q.get(ip) or ()) * self.ema_ms
            return max((len(d) for d in self.q.values()), default=0) * self.ema_ms

    def put_nowait(self, ip, item):
        with self.cv:
            d = self.q.get(ip)
            if d is None:
                d = self.q[ip] = collections.deque()
                self.order.append(ip)
            if len(d) >= self.max:
                raise queue.Full
            if self.budget_ms > 0 and self.ema_ms > 0 \
                    and len(d) * self.ema_ms >= self.budget_ms:
                raise queue.Full          # GPU-time budget: overflow refused at arrival
            d.append(item)
            self.cv.notify()

    def get(self):
        with self.cv:
            while True:
                n = len(self.order)
                for k in range(n):
                    ip = self.order[(self.rr + k) % n]
                    d = self.q[ip]
                    if d:
                        self.rr = (self.rr + k + 1) % n
                        return d.popleft()
                self.cv.wait()

    def qsize(self):
        with self.cv:
            return sum(len(d) for d in self.q.values())


REMOTE_REQ = struct.Struct(">IBBI")   # req_id, flags, jpeg_quality, img_len
REMOTE_FLAG_ANNOTATED = 0x01


class RemoteInfer:
    """Persistent framed-TCP client to an hcc_offload/hcc_infer_server.py
    instance (typically 127.0.0.1/host-bridge-IP through the SSH tunnel to the
    HCC GPU node). One instance PER WORKER THREAD — blocking request/response
    on its own connection; reconnects once per call on failure, then raises
    (failures are counted upstream, never silently retried into local mode)."""

    def __init__(self, host, port, timeout_s=10.0):
        self.addr = (host, port)
        self.timeout_s = timeout_s
        self.sock = None
        self.req_id = 0

    def _connect(self):
        s = socket.create_connection(self.addr, timeout=3.0)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        s.settimeout(self.timeout_s)
        self.sock = s

    def _recv_exact(self, n):
        buf = b""
        while len(buf) < n:
            c = self.sock.recv(n - len(buf))
            if not c:
                raise ConnectionError("remote closed")
            buf += c
        return buf

    def close(self):
        try:
            if self.sock:
                self.sock.close()
        except OSError:
            pass
        self.sock = None

    def call(self, blob, want_annotated, quality):
        """Returns (meta dict, annotated bytes, wall_ms, bytes_up, bytes_down).
        Raises on failure after one reconnect attempt."""
        self.req_id = (self.req_id + 1) & 0xFFFFFFFF
        flags = REMOTE_FLAG_ANNOTATED if want_annotated else 0
        req = REMOTE_REQ.pack(self.req_id, flags, int(quality) & 0xFF, len(blob)) + blob
        last_err = None
        for attempt in (1, 2):
            try:
                if self.sock is None:
                    self._connect()
                t0 = time.time()
                self.sock.sendall(req)
                rid, jlen = struct.unpack(">II", self._recv_exact(8))
                meta = json.loads(self._recv_exact(jlen).decode())
                (alen,) = struct.unpack(">I", self._recv_exact(4))
                ann = self._recv_exact(alen) if alen else b""
                wall_ms = (time.time() - t0) * 1e3
                if rid != self.req_id:
                    raise ConnectionError("req_id mismatch (got {} want {})".format(
                        rid, self.req_id))
                return meta, ann, wall_ms, len(req), 12 + jlen + alen
            except (OSError, ValueError, ConnectionError, json.JSONDecodeError) as e:
                last_err = e
                self.close()
        raise ConnectionError("remote inference failed: {}".format(last_err))


def fmt_pct(x):
    return "{:6.2f}%".format(x * 100.0) if x is not None else "   n/a"


def compute_metrics(c, duration, inflight, kernel_drops, kernel_drops_source):
    """Turn a counter delta + duration into the [network]/[application]/[gpu]
    metric tree. `c` maps COUNTER_KEYS -> counts for the window."""
    dur = max(duration, 1e-9)
    exp = c["chunks_expected"]
    uniq = c["chunks_received_unique"]
    cdr = (float(uniq) / exp) if exp else None
    seen = c["images_seen"]
    fdr = (float(c["images_completed"]) / seen) if seen else None
    mean_chunks = (float(exp) / seen) if seen else None
    pred = (cdr ** mean_chunks) if (cdr is not None and mean_chunks) else None
    wire_bytes = c["raw_bytes_received"] + UDP_IP_OVERHEAD * c["datagrams_received"]
    return {
        "duration_s": round(dur, 3),
        "network": {
            "datagrams_received": c["datagrams_received"],
            "bytes_received": c["bytes_received"],
            "raw_datagram_bytes": c["raw_bytes_received"],
            "wire_bytes": wire_bytes,
            "received_payload_mbps": round(c["bytes_received"] * 8 / dur / 1e6, 3),
            "received_wire_mbps": round(wire_bytes * 8 / dur / 1e6, 3),
            "chunks_expected": exp,
            "chunks_received_unique": uniq,
            "duplicate_chunks": c["duplicate_chunks"],
            "malformed_chunks": c["malformed_chunks"],
            "chunk_delivery_ratio": round(cdr, 6) if cdr is not None else None,
            "chunk_loss_pct": round(100.0 * (1.0 - cdr), 4) if cdr is not None else None,
            "kernel_udp_drops": kernel_drops,
            "kernel_udp_drops_source": kernel_drops_source,
        },
        "application": {
            "images_seen": seen,
            "images_completed": c["images_completed"],
            "images_timeout": c["images_timeout"],
            "images_inflight": inflight,
            "frame_delivery_ratio": round(fdr, 6) if fdr is not None else None,
            "completed_fps": round(c["images_completed"] / dur, 3),
            "mean_chunks_per_image": round(mean_chunks, 2) if mean_chunks else None,
            "predicted_frame_ratio": round(pred, 6) if pred is not None else None,
            "observed_frame_ratio": round(fdr, 6) if fdr is not None else None,
        },
        "gpu": {
            "gpu_inferred_images": c["gpu_inferred_images"],
            "queue_dropped_images": c["queue_dropped_images"],
            "decode_failures": c["decode_failures"],
            "remote_failures": c["remote_failures"],
        },
        "reply": {
            "reply_images_sent": c["reply_images_sent"],
            "reply_chunks_sent": c["reply_chunks_sent"],
            "reply_bytes_sent": c["reply_bytes_sent"],
            "reply_dl_mbps": round(c["reply_bytes_sent"] * 8 / dur / 1e6, 3),
        },
    }


def print_run_summary(m, queue_depth, queue_max):
    n, a, g = m["network"], m["application"], m["gpu"]
    print("=" * 78, flush=True)
    print("UDP-YOLO RUN SUMMARY  (reason={}, {:.1f}s)".format(
        m.get("reason", "?"), m["duration_s"]))
    print("[network]     datagrams={}  unique_payload={:.2f} MB  wire={:.2f} MB".format(
        n["datagrams_received"], n["bytes_received"] / 1e6, n["wire_bytes"] / 1e6))
    print("              received_payload={:.2f} Mbps  received_wire={:.2f} Mbps".format(
        n["received_payload_mbps"], n["received_wire_mbps"]))
    print("              chunks: expected={} unique={} dup={} malformed={}".format(
        n["chunks_expected"], n["chunks_received_unique"],
        n["duplicate_chunks"], n["malformed_chunks"]))
    print("              chunk_delivery={}  chunk_loss={}  kernel_udp_drops={} ({})".format(
        fmt_pct(n["chunk_delivery_ratio"]),
        "{:.3f}%".format(n["chunk_loss_pct"]) if n["chunk_loss_pct"] is not None else "n/a",
        n["kernel_udp_drops"], n["kernel_udp_drops_source"]))
    print("[application] images: seen={} completed={} timeout={} inflight={}".format(
        a["images_seen"], a["images_completed"], a["images_timeout"],
        a["images_inflight"]))
    print("              frame_delivery={}  completed_fps={:.2f}".format(
        fmt_pct(a["frame_delivery_ratio"]), a["completed_fps"]))
    if a["predicted_frame_ratio"] is not None:
        print("  >>> p^N CHECK: p={:.5f}  N={:.1f}  ->  predicted {} vs observed {} <<<".format(
            n["chunk_delivery_ratio"], a["mean_chunks_per_image"],
            fmt_pct(a["predicted_frame_ratio"]).strip(),
            fmt_pct(a["observed_frame_ratio"]).strip()))
    print("[gpu]         inferred={} queue_dropped={} decode_fail={} queue_end={} (cap {}/src)"
          " svc_ema={}ms budget={}ms".format(
              g["gpu_inferred_images"], g["queue_dropped_images"], g["decode_failures"],
              queue_depth, queue_max,
              g.get("service_ema_ms", "-"), g.get("queue_budget_ms", "-")))
    for ip_, pm in sorted(m.get("per_source", {}).items()):
        pn, pa, pg, pr = pm["network"], pm["application"], pm["gpu"], pm["reply"]
        print("[src {:15s}] recv={:6.2f} Mbps frames={}/{} ({}) fps={:5.1f} inferred={} qdrop={} replyDL={:.2f} Mbps".format(
            ip_, pn["received_payload_mbps"], pa["images_completed"], pa["images_seen"],
            fmt_pct(pa["frame_delivery_ratio"]).strip(), pa["completed_fps"],
            pg["gpu_inferred_images"], pg["queue_dropped_images"], pr["reply_dl_mbps"]))
    print("=" * 78, flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=int(os.environ.get("UDP_YOLO_PORT", 9100)))
    ap.add_argument("--log", default=os.environ.get("UDP_YOLO_LOG", "/app/log/udp_yolo_server.log"))
    ap.add_argument("--rcvbuf", type=int, default=16 * 1024 * 1024,
                    help="SO_RCVBUF so the kernel never drops before the link does")
    ap.add_argument("--queue-max", type=int, default=int(os.environ.get("UDP_YOLO_QUEUE", "512")),
                    help="hard cap on images queued PER SOURCE (per slice/UPF); "
                         "when a source's queue is full, ITS new images are DROPPED "
                         "(counted) rather than throttling the receive path — other "
                         "sources' queues are unaffected (fair round-robin drain)")
    ap.add_argument("--queue-budget-ms", type=float,
                    default=float(os.environ.get("UDP_YOLO_QUEUE_BUDGET_MS", "500")),
                    help="GPU-rate admission: each source may buffer at most this many "
                         "ms of GPU work (queue depth x live EMA of per-image service "
                         "time). The queue holds only what the GPU can process within "
                         "the budget; overflow is refused at arrival (dropped + counted "
                         "as queue_dropped_images). Self-calibrates to the actual GPU. "
                         "0 disables (count cap only).")
    ap.add_argument("--workers", type=int, default=int(os.environ.get("UDP_YOLO_WORKERS", "1")),
                    help="GPU inference worker threads draining the queue")
    ap.add_argument("--no-reply", action="store_true",
                    help="fire-and-forget: never reply (alias for --reply-mode none)")
    ap.add_argument("--reply-mode", choices=["none", "summary", "annotated"], default="summary",
                    help="none = no DL; summary = 21-byte detection counts; "
                         "annotated = chunked annotated JPEG + per-box annotation JSON "
                         "(a real downlink governed by the slice)")
    ap.add_argument("--reply-chunk", type=int, default=1400,
                    help="DL chunk payload bytes (annotated mode)")
    ap.add_argument("--reply-pace-us", type=float, default=0.0,
                    help="sleep between DL chunks in annotated mode (0 = line-rate)")
    ap.add_argument("--reply-quality", type=int, default=80,
                    help="JPEG quality of the returned annotated image (annotated mode)")
    ap.add_argument("--infer-backend", default=os.environ.get("UDP_YOLO_BACKEND", "local"),
                    help="'local' = YOLO on this host's GPU (default). "
                         "'tcp://HOST:PORT' = forward completed JPEGs to a remote "
                         "hcc_offload/hcc_infer_server.py (e.g. the HCC GPU node "
                         "through the SSH tunnel) and reply from its detections; "
                         "no local model is loaded. From inside a container netns "
                         "use the HOST's bridge IP, not 127.0.0.1. Ignored with "
                         "--transfer-only.")
    ap.add_argument("--remote-timeout", type=float, default=10.0,
                    help="per-image response timeout (s) for the remote backend")
    ap.add_argument("--timing-csv", default=os.environ.get("UDP_YOLO_TIMING_CSV", "auto"),
                    help="per-image stage-timing CSV (reassembly, queue wait, decode, "
                         "infer, annotate, offload wall/net, reply, service; with "
                         "src_ip/src_port slice attribution). 'auto' = "
                         "<dir of --log>/udp_yolo_timing.csv; '' disables")
    ap.add_argument("--stats-every", type=float, default=2.0, help="stats print interval (s)")
    ap.add_argument("--summary-idle", type=float,
                    default=float(os.environ.get("UDP_YOLO_SUMMARY_IDLE", "30")),
                    help="seconds of datagram silence that end a run and emit its "
                         "SUMMARY JSON (keep > sender --resp-timeout)")
    ap.add_argument("--transfer-only", action="store_true",
                    help="generic blob/message transfer: skip YOLO decode+inference "
                         "entirely (no model load, no GPU). Reassembly is still measured "
                         "([network] chunk delivery, [application] reconstruction); every "
                         "completed blob counts as delivered. For the non-image sensor "
                         "tiers (text/log, GIF, LiDAR, audio). Respects --reply-mode: "
                         "none/summary = no DL, annotated = echo the received blob back "
                         "on the DL (per-slice downlink load, still no GPU/decode).")
    args = ap.parse_args()
    if args.no_reply:
        args.reply_mode = "none"
    # transfer-only respects --reply-mode: none = pure UL (no DL); annotated = echo the
    # received blob back on the DL (per-slice downlink load, still no GPU/decode).

    # Inference backend: local model, remote forwarder, or none (transfer-only).
    remote_addr = None
    if not args.transfer_only and args.infer_backend != "local":
        if not args.infer_backend.startswith("tcp://"):
            print("bad --infer-backend {!r} (want 'local' or 'tcp://HOST:PORT')".format(
                args.infer_backend), file=sys.stderr)
            return 2
        hp = args.infer_backend[len("tcp://"):]
        rhost, rport = hp.rsplit(":", 1)
        remote_addr = (rhost, int(rport))

    if args.transfer_only:
        model = None
        _dev = "none (transfer-only: no decode/inference)"
        print("Transfer-only mode — YOLO model NOT loaded; measuring blob delivery only.",
              flush=True)
    elif remote_addr is not None:
        model = None
        _dev = "remote {}:{}".format(*remote_addr)
        print("Remote-inference mode — YOLO model NOT loaded here; forwarding "
              "completed JPEGs to {}:{} (workers each hold one connection).".format(
                  *remote_addr), flush=True)
    else:
        print("Loading model {} ...".format(MODEL_NAME), flush=True)
        model = YOLO(MODEL_NAME)
        # Warm-up inference AT LOAD: initializes CUDA context + cuDNN on the loader thread
        # before any cpuset/pinning changes or traffic — a cgroup migration landing between
        # model load and first worker inference can poison the context ("device busy").
        try:
            model(Image.new("RGB", (64, 64)), verbose=False)
            print("Model warm-up inference OK", flush=True)
        except Exception as e:
            print("Model warm-up inference FAILED: {}".format(e), flush=True)
        try:
            import torch
            _dev = torch.cuda.get_device_name(0) if torch.cuda.is_available() else "CPU"
        except Exception:
            _dev = "CPU"
    print("Model ready - inference device: {}".format(_dev), flush=True)

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, args.rcvbuf)
    except OSError:
        pass
    # Kernel-drop visibility: SO_RXQ_OVFL attaches the socket's cumulative drop
    # count as ancillary data on every received datagram.
    rxq_ovfl = True
    try:
        sock.setsockopt(socket.SOL_SOCKET, SO_RXQ_OVFL, 1)
    except OSError:
        rxq_ovfl = False
    sock.bind((args.host, args.port))
    # Decide the fallback source AFTER bind, otherwise read_proc_udp_drops() runs
    # before this socket has a /proc/net/udp row and always returns None.
    kdrop_source = "SO_RXQ_OVFL" if rxq_ovfl else (
        "/proc/net/udp" if read_proc_udp_drops(args.port) is not None else None)
    anc_space = socket.CMSG_SPACE(8)

    log_fh = None
    if args.log:
        os.makedirs(os.path.dirname(args.log) or ".", exist_ok=True)
        log_fh = open(args.log, "a", buffering=1)
        log_fh.write("# udp_yolo_server start {} bind {}:{} queue_max={} workers={} kdrops={}\n".format(
            datetime.now().isoformat(timespec="microseconds"), args.host, args.port,
            args.queue_max, args.workers, kdrop_source))
        log_fh.write("t_done_ns,image_id,n_recv,n_total,status,inference_ms,src_ip,src_port\n")

    # GPU-time admission budget (0 = disabled; transfer-only has no GPU to protect)
    queue_budget_ms = 0.0 if args.transfer_only else args.queue_budget_ms
    print("UDP YOLO listening on {}:{}  (queue_max={}/src budget={}ms workers={} reply={} kernel_drops={})".format(
        args.host, args.port, args.queue_max, queue_budget_ms, args.workers,
        not args.no_reply, kdrop_source or "unavailable"), flush=True)

    # ---- shared state -------------------------------------------------------
    # per-source (per-slice) queues, RR drain, GPU-time admission budget
    infer_q = FairQueue(args.queue_max, budget_ms=queue_budget_ms)
    S = {k: 0 for k in COUNTER_KEYS}
    images = {}   # (src_ip, src_port, image_id) -> {"chunks", "total", "addr", "t0"}
    done = {}     # (src_ip, src_port, image_id) -> t_done; absorbs late duplicates
    kd = {"cum": 0}                       # latest cumulative kernel drop count
    run = {"active": False, "t0": 0.0, "t_last": 0.0, "snap": None, "kd0": 0, "ps_snap": None}
    t_server_start = time.time()
    mlock = threading.Lock()              # guards S, images, done, kd, run, PS

    PS = {}   # per-source (src_ip) counters — multi-UE attribution; additive to S
    def ps(ip):
        d = PS.get(ip)
        if d is None:
            d = PS[ip] = {k: 0 for k in COUNTER_KEYS}
        return d

    def bump(k, n=1, ip=None):
        with mlock:
            S[k] += n
            if ip is not None:
                ps(ip)[k] += n

    names_map = {} if model is None else (
        dict(model.names) if hasattr(model.names, "items") else {
            i: n for i, n in enumerate(model.names)})

    # ---- DL reply: none / summary / chunked annotated image ------------------
    train_saved = {"t": 0.0}

    def save_train_report(train):
        """CL slice: keep the newest training report from the HCC labeller next to the log (at most 1/s)."""
        if time.time() - train_saved["t"] < 1.0:
            return
        train_saved["t"] = time.time()
        path = os.path.join(os.path.dirname(os.path.abspath(args.log)) if getattr(args, "log", None) else "/app/log",
                            "latest_train_report.json")
        try:
            with open(path + ".tmp", "w") as fh:
                json.dump(train, fh, indent=1)
            os.replace(path + ".tmp", path)
        except OSError:
            pass

    def send_reply(image_id, addr, status, n_total, n_dets, inf_ms, boxes, annotated, train=None):
        if train:
            save_train_report(train)
        if args.reply_mode == "none":
            return
        if args.reply_mode == "summary":
            try:
                sock.sendto(RESP.pack(image_id, status, n_total, n_total, n_dets, float(inf_ms)), addr)
            except OSError:
                pass
            return
        # annotated: reassemblable blob = [u32 meta_len][meta json][annotated jpeg],
        # chunked with the SAME header the uplink uses so the client reassembles it.
        reply = {"image_id": image_id, "status": status, "n_dets": n_dets,
                 "inf_ms": round(inf_ms, 1), "boxes": boxes}
        if train:                                   # CL slice: the latest training report rides with every image
            reply["train"] = train
        meta = json.dumps(reply, separators=(",", ":")).encode()
        payload = struct.pack(">I", len(meta)) + meta + annotated
        cp = max(1, args.reply_chunk)
        nch = max(1, (len(payload) + cp - 1) // cp)
        for idx in range(nch):
            seg = payload[idx * cp:(idx + 1) * cp]
            try:
                sock.sendto(REQ_HDR.pack(image_id, idx, nch, len(seg)) + seg, addr)
                with mlock:
                    S["reply_chunks_sent"] += 1
                    S["reply_bytes_sent"] += len(seg)
                    d = ps(addr[0])
                    d["reply_chunks_sent"] += 1
                    d["reply_bytes_sent"] += len(seg)
            except OSError:
                pass
            if args.reply_pace_us and (idx + 1) < nch:
                time.sleep(args.reply_pace_us / 1e6)
        bump("reply_images_sent", ip=addr[0])

    # ---- per-image stage-timing CSV (the detailed record; slice-attributable) --
    timing_path = args.timing_csv
    if timing_path == "auto":
        timing_path = (os.path.join(os.path.dirname(args.log) or ".",
                                    "udp_yolo_timing.csv") if args.log else "")
    timing_fh = None
    timing_lock = threading.Lock()
    if timing_path:
        os.makedirs(os.path.dirname(timing_path) or ".", exist_ok=True)
        timing_fh = open(timing_path, "a", buffering=1)
        if timing_fh.tell() == 0:
            timing_fh.write(
                "t_done_ns,t_first_ns,t_enq_ns,t_reply_start_ns,"
                "image_id,src_ip,src_port,backend,status,n_dets,bytes_img,"
                "reassembly_ms,queue_wait_ms,decode_ms,infer_ms,annotate_ms,"
                "offload_wall_ms,offload_net_ms,bytes_up,bytes_down,reply_ms,service_ms\n")
        print("timing csv -> {}".format(timing_path), flush=True)

    def timing_row(image_id, addr, backend, status, n_dets, nbytes, t):
        # Absolute ns anchors (t_first/t_enq/t_reply_start) ride along so
        # postprocessing can join with the SENDER's t_send_ns/t_reply_ns on the
        # same host clock (rfsim) and split out the UL / DL RAN-transit legs
        # per image — the wire format carries nothing.
        if timing_fh is None:
            return
        with timing_lock:
            timing_fh.write(
                "{},{},{},{},{},{},{},{},{},{},{},{:.2f},{:.2f},{:.2f},{:.2f},{:.2f},"
                "{:.2f},{:.2f},{},{},{:.2f},{:.2f}\n".format(
                    time.time_ns(), t.get("t_first_ns", 0), t.get("t_enq_ns", 0),
                    t.get("t_reply_start_ns", 0),
                    image_id, addr[0], addr[1], backend, status,
                    n_dets, nbytes,
                    t.get("reassembly", 0.0), t.get("queue_wait", 0.0),
                    t.get("decode", 0.0), t.get("infer", 0.0),
                    t.get("annotate", 0.0), t.get("offload_wall", 0.0),
                    t.get("offload_net", 0.0), t.get("bytes_up", 0),
                    t.get("bytes_down", 0), t.get("reply", 0.0),
                    t.get("service", 0.0)))

    # ---- GPU workers: drain the queues at the GPU's own pace -----------------
    def worker(wid):
        # Remote backend: one persistent connection per worker thread.
        rm = RemoteInfer(remote_addr[0], remote_addr[1],
                         timeout_s=args.remote_timeout) if remote_addr else None
        while True:
            image_id, blob, addr, n_total, t_first, t_enq = infer_q.get()
            t_deq = time.time()
            t = {"reassembly": (t_enq - t_first) * 1e3,
                 "queue_wait": (t_deq - t_enq) * 1e3,
                 "t_first_ns": int(t_first * 1e9),
                 "t_enq_ns": int(t_enq * 1e9)}
            status, n_dets, inf_ms = 1, 0, 0.0
            boxes = []
            annotated = b""
            train = None                       # CL slice: training report from the HCC labeller, if any

            if args.transfer_only:
                # Generic blob/message transfer: skip decode+inference entirely (no GPU).
                # Reassembly was accounted upstream; a completed blob simply = delivered.
                bump("gpu_inferred_images", ip=addr[0])
                tr = time.time()
                t["t_reply_start_ns"] = int(tr * 1e9)
                if args.reply_mode == "annotated":
                    # echo the received blob back on the DL -> per-slice downlink load
                    send_reply(image_id, addr, 2, n_total, 0, 0.0, [], blob)
                t["reply"] = (time.time() - tr) * 1e3
                t["service"] = (time.time() - t_deq) * 1e3
                timing_row(image_id, addr, "transfer", 2, 0, len(blob), t)
                if log_fh:
                    log_fh.write("{},{},{},{},{},{:.1f},{},{}\n".format(
                        time.time_ns(), image_id, n_total, n_total, 2, 0.0,
                        addr[0], addr[1]))
                continue

            if rm is not None:
                # ---- remote (HCC) backend: move the JPEG there, detections back
                try:
                    meta, annotated, wall_ms, b_up, b_down = rm.call(
                        blob, args.reply_mode == "annotated", args.reply_quality)
                    t["offload_wall"] = wall_ms
                    t["offload_net"] = max(0.0, wall_ms - float(meta.get("total_ms", 0.0)))
                    t["bytes_up"], t["bytes_down"] = b_up, b_down
                    t["decode"] = float(meta.get("decode_ms", 0.0))    # remote clock,
                    t["infer"] = float(meta.get("infer_ms", 0.0))      # durations only
                    t["annotate"] = float(meta.get("annotate_ms", 0.0))
                    inf_ms = t["infer"]
                    if meta.get("ok"):
                        status = 2
                        n_dets = int(meta.get("n_dets", 0))
                        boxes = meta.get("boxes", [])
                        train = meta.get("train")
                        bump("gpu_inferred_images", ip=addr[0])
                    else:
                        status = 1
                        bump("decode_failures", ip=addr[0])
                except (ConnectionError, OSError) as e:
                    status = 1
                    annotated = b""
                    bump("remote_failures", ip=addr[0])
                    print("  image {} remote inference failed: {}".format(
                        image_id, e), flush=True)
            else:
                # ---- local backend: this host's GPU
                try:
                    img = Image.open(io.BytesIO(blob)).convert("RGB")
                    ti = time.time()
                    t["decode"] = (ti - t_deq) * 1e3
                    results = model(img, verbose=False)
                    ta = time.time()
                    inf_ms = t["infer"] = (ta - ti) * 1e3
                    r = results[0]
                    if r.boxes is not None:
                        n_dets = int(len(r.boxes))
                        for b in r.boxes:
                            cls = int(b.cls[0])
                            boxes.append({"cls": cls, "name": names_map.get(cls, str(cls)),
                                          "conf": round(float(b.conf[0]), 3),
                                          "xyxy": [round(float(v), 1) for v in b.xyxy[0]]})
                    if args.reply_mode == "annotated":
                        arr = r.plot()                 # BGR HxWx3 numpy with boxes drawn
                        bo = io.BytesIO()
                        Image.fromarray(arr[:, :, ::-1]).save(bo, format="JPEG",
                                                              quality=args.reply_quality)
                        annotated = bo.getvalue()
                        t["annotate"] = (time.time() - ta) * 1e3
                    status = 2
                    bump("gpu_inferred_images", ip=addr[0])
                except Exception as e:
                    status = 1
                    bump("decode_failures", ip=addr[0])
                    print("  image {} decode/infer failed: {}".format(image_id, e),
                          flush=True)

            tr = time.time()
            t["t_reply_start_ns"] = int(tr * 1e9)
            send_reply(image_id, addr, status, n_total, n_dets, inf_ms, boxes, annotated, train)
            t["reply"] = (time.time() - tr) * 1e3
            t["service"] = (time.time() - t_deq) * 1e3
            infer_q.note_service(t["service"])          # feeds the admission EMA
            timing_row(image_id, addr, "remote" if rm is not None else "local",
                       status, n_dets, len(blob), t)
            if log_fh:
                log_fh.write("{},{},{},{},{},{:.1f},{},{}\n".format(
                    time.time_ns(), image_id, n_total, n_total, status, inf_ms,
                    addr[0], addr[1]))

    for w in range(max(1, args.workers)):
        threading.Thread(target=worker, args=(w,), daemon=True).start()

    # ---- reaper: time out partial images; purge the late-duplicate absorber --
    def reaper():
        while True:
            time.sleep(2.0)
            now = time.time()
            stale = []
            with mlock:
                for key, st in list(images.items()):
                    if now - st["t0"] > IMAGE_TIMEOUT_S:
                        stale.append((key, st))
                        del images[key]
                        done[key] = now
                        S["images_timeout"] += 1
                        ps(key[0])["images_timeout"] += 1
                for key, t in list(done.items()):
                    if now - t > DONE_TTL_S:
                        del done[key]
            for key, st in stale:
                iid = key[2]
                if args.reply_mode == "summary":   # annotated/none: no per-failure summary datagram
                    try:
                        sock.sendto(RESP.pack(iid, 0, len(st["chunks"]), st["total"], 0, 0.0),
                                    st["addr"])
                    except OSError:
                        pass
                if log_fh:
                    log_fh.write("{},{},{},{},0,0.0,{},{}\n".format(
                        time.time_ns(), iid, len(st["chunks"]), st["total"],
                        st["addr"][0], st["addr"][1]))

    threading.Thread(target=reaper, daemon=True).start()

    # ---- run summary --------------------------------------------------------
    def finalize_run(reason):
        """Close the current measurement window and emit its SUMMARY JSON."""
        with mlock:
            if not run["active"]:
                return
            c = {k: S[k] - run["snap"][k] for k in COUNTER_KEYS}
            dur = max(run["t_last"] - run["t0"], 1e-9)
            inflight = len(images)
            kdelta = (kd["cum"] - run["kd0"]) if kdrop_source else None
            psnap = run.get("ps_snap") or {}
            ps_delta = {}
            for ip_, cur_ in PS.items():
                base = psnap.get(ip_, {k: 0 for k in COUNTER_KEYS})
                dta = {k: cur_[k] - base[k] for k in COUNTER_KEYS}
                if dta["datagrams_received"] > 0:
                    ps_delta[ip_] = dta
            inflight_ps = {}
            for key_ in images:
                inflight_ps[key_[0]] = inflight_ps.get(key_[0], 0) + 1
            run["active"] = False
            run["snap"] = None
            run["ps_snap"] = None
        m = compute_metrics(c, dur, inflight, kdelta, kdrop_source)
        m["per_source"] = {ip_: compute_metrics(d_, dur, inflight_ps.get(ip_, 0), None, None)
                           for ip_, d_ in ps_delta.items()}
        m["gpu"]["service_ema_ms"] = round(infer_q.ema_ms, 2)   # admission calibration
        m["gpu"]["queue_budget_ms"] = infer_q.budget_ms
        m["kind"] = "udp_yolo_run_summary"
        m["reason"] = reason
        m["t_end"] = datetime.now().isoformat(timespec="seconds")
        print_run_summary(m, infer_q.qsize(), args.queue_max)
        line = "SUMMARY " + json.dumps(m, sort_keys=True)
        print(line, flush=True)
        if log_fh:
            log_fh.write("# " + line + "\n")

    # ---- live stats: [network] / [application] / [gpu] -----------------------
    def stats():
        prev = None
        t_prev = time.time()
        while True:
            time.sleep(args.stats_every)
            now = time.time()
            if not rxq_ovfl and kdrop_source:
                d = read_proc_udp_drops(args.port)
                if d is not None:
                    with mlock:
                        kd["cum"] = d
            with mlock:
                cur = dict(S)
                inflight = len(images)
                active = run["active"]
                snap = dict(run["snap"]) if run["snap"] else None
                t0, t_last, kd0 = run["t0"], run["t_last"], run["kd0"]
                kcum = kd["cum"]
            if active and (now - t_last) > args.summary_idle:
                finalize_run("idle")
                prev, t_prev = cur, now
                continue
            if prev is None:
                prev = cur
            if active or infer_q.qsize() > 0:
                dt = max(now - t_prev, 1e-9)
                d_pay = (cur["bytes_received"] - prev["bytes_received"]) * 8 / dt / 1e6
                d_dg = cur["datagrams_received"] - prev["datagrams_received"]
                d_wire = ((cur["raw_bytes_received"] - prev["raw_bytes_received"])
                          + UDP_IP_OVERHEAD * d_dg) * 8 / dt / 1e6
                d_inf = ((cur["gpu_inferred_images"] - prev["gpu_inferred_images"])
                         + (cur["decode_failures"] - prev["decode_failures"])) / dt
                c = ({k: cur[k] - snap[k] for k in COUNTER_KEYS} if snap else cur)
                dur = (now - t0) if active else (now - t_server_start)
                m = compute_metrics(c, dur, inflight,
                                    (kcum - kd0) if kdrop_source else None, kdrop_source)
                n, a = m["network"], m["application"]
                print("  [network]     payload {:7.2f} Mbps | wire {:7.2f} Mbps | "
                      "chunk_delivery {} (loss {}) | dup {} malformed {} | kdrops {}".format(
                          d_pay, d_wire, fmt_pct(n["chunk_delivery_ratio"]),
                          "{:.2f}%".format(n["chunk_loss_pct"]) if n["chunk_loss_pct"] is not None else "n/a",
                          n["duplicate_chunks"], n["malformed_chunks"],
                          n["kernel_udp_drops"] if kdrop_source else "n/a"), flush=True)
                print("  [application] completed {}/{} seen (inflight {}) | "
                      "frame_delivery {} | {:5.1f} fps | predicted {} vs observed {}".format(
                          a["images_completed"], a["images_seen"], inflight,
                          fmt_pct(a["frame_delivery_ratio"]), a["completed_fps"],
                          fmt_pct(a["predicted_frame_ratio"]),
                          fmt_pct(a["observed_frame_ratio"])), flush=True)
                print("  [gpu]         queue {:4d} (cap {}/src) | dropped_q {} | decode_fail {} | "
                      "infer {:5.1f}/s (tot {}) | svc_ema {:.1f}ms work {:.0f}/{:.0f}ms".format(
                          infer_q.qsize(), args.queue_max,
                          c["queue_dropped_images"], c["decode_failures"],
                          d_inf, cur["gpu_inferred_images"],
                          infer_q.ema_ms, infer_q.work_ms(), infer_q.budget_ms), flush=True)
            prev, t_prev = cur, now

    threading.Thread(target=stats, daemon=True).start()

    def on_sigterm(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, on_sigterm)

    # ---- receive loop: account + reassemble + enqueue ONLY. Never blocks on GPU.
    try:
        while True:
            try:
                data, ancdata, _flags, addr = sock.recvmsg(2048, anc_space)
            except OSError:
                continue
            now = time.time()

            kdrops = None
            for lvl, typ, cdata in ancdata:
                if lvl == socket.SOL_SOCKET and typ == SO_RXQ_OVFL and len(cdata) >= 4:
                    kdrops = struct.unpack("=I", cdata[:4])[0]

            valid = len(data) >= REQ_HDR.size
            if valid:
                image_id, chunk_idx, total_chunks, plen = REQ_HDR.unpack(data[:REQ_HDR.size])
                payload = data[REQ_HDR.size:REQ_HDR.size + plen]
                valid = (total_chunks > 0 and chunk_idx < total_chunks
                         and len(payload) == plen)

            blob = None
            with mlock:
                if kdrops is not None:
                    kd["cum"] = kdrops
                if not run["active"]:
                    run["active"] = True
                    run["t0"] = now
                    run["snap"] = dict(S)
                    run["ps_snap"] = {ip_: dict(v) for ip_, v in PS.items()}
                    run["kd0"] = kd["cum"]
                    print("[run] first datagram from {}:{} — measurement window open".format(
                        addr[0], addr[1]), flush=True)
                run["t_last"] = now
                P = ps(addr[0])
                S["datagrams_received"] += 1
                P["datagrams_received"] += 1
                S["raw_bytes_received"] += len(data)
                P["raw_bytes_received"] += len(data)
                if not valid:
                    S["malformed_chunks"] += 1
                    P["malformed_chunks"] += 1
                else:
                    key = (addr[0], addr[1], image_id)
                    if key in done:
                        # straggler for an already completed/timed-out image
                        S["duplicate_chunks"] += 1
                        P["duplicate_chunks"] += 1
                    else:
                        st = images.get(key)
                        if st is None:
                            st = {"chunks": {}, "total": total_chunks,
                                  "addr": addr, "t0": now}
                            images[key] = st
                            S["images_seen"] += 1
                            P["images_seen"] += 1
                            S["chunks_expected"] += total_chunks
                            P["chunks_expected"] += total_chunks
                        if st["total"] != total_chunks:
                            S["malformed_chunks"] += 1
                            P["malformed_chunks"] += 1
                        elif chunk_idx in st["chunks"]:
                            S["duplicate_chunks"] += 1
                            P["duplicate_chunks"] += 1
                        else:
                            st["chunks"][chunk_idx] = payload
                            S["chunks_received_unique"] += 1
                            P["chunks_received_unique"] += 1
                            S["bytes_received"] += len(payload)
                            P["bytes_received"] += len(payload)
                            if len(st["chunks"]) == st["total"]:
                                del images[key]
                                done[key] = now
                                S["images_completed"] += 1
                                P["images_completed"] += 1
                                blob = True   # join outside the lock
                if blob:
                    complete_st = st

            if blob is None:
                continue
            blob = b"".join(complete_st["chunks"][i] for i in range(complete_st["total"]))

            # Hand off to the GPU workers. NEVER block the socket: if the GPU is
            # behind, THIS SOURCE's queue fills and we drop (and count) instead
            # of throttling the UE — a [gpu] drop, not network loss. Other
            # sources' queues are untouched (per-slice isolation).
            try:
                infer_q.put_nowait(addr[0], (image_id, blob, addr, complete_st["total"],
                                             complete_st["t0"], now))
            except queue.Full:
                bump("queue_dropped_images", ip=addr[0])
                if args.reply_mode == "summary":   # annotated/none: no queue-drop summary datagram
                    try:
                        sock.sendto(RESP.pack(image_id, 3, complete_st["total"],
                                              complete_st["total"], 0, 0.0), addr)
                    except OSError:
                        pass
    except KeyboardInterrupt:
        pass

    finalize_run("shutdown")
    with mlock:
        c = dict(S)
        inflight = len(images)
        kcum = kd["cum"]
    m = compute_metrics(c, time.time() - t_server_start, inflight,
                        kcum if kdrop_source else None, kdrop_source)
    m["kind"] = "udp_yolo_lifetime_totals"
    print("LIFETIME " + json.dumps(m, sort_keys=True), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
