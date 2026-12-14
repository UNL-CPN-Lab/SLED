"""
Video-stream sender — runs ON THE UE (Python 3.6.9 compatible).

Streams frames over raw UDP (no retransmit) to the video_stream BS server,
with an explicit bounded send queue so queueing delay under link contention
is a measured quantity, not a hidden one.

Threads:
  producer    -- pulls frames from the FrameSource at the target fps, stamps
                 t_capture, enqueues into a bounded drop-oldest send queue
  transmitter -- dequeues (records send-queue wait), chunks the JPEG, fires
                 all chunks over UDP
  receiver    -- reads BS result datagrams, computes single-clock
                 glass-to-glass latency and stores the BS-reported stage times

Delay decomposition per frame (no cross-machine clock sync needed):
  rtt = now_UE - t_capture_UE            (one UE clock, exact)
  send_queue     = t_dequeue_UE - t_enqueue_UE      (one UE clock, exact)
  bs_queue       = reported by the BS in the reply   (one BS clock, exact)
  infer          = reported by the BS in the reply   (one BS clock, exact)
  network(+ret)  = rtt - send_queue - bs_queue - infer  (remainder)

FrameSource is pluggable:
  --source realsense   Intel RealSense color stream via pyrealsense2
  --source images:/tmp/coco_imgs   cycle JPEGs in a dir, resized to --resolution
  --source synthetic   generated frames (frame no. + timestamp + blocks)

Usage (inside the UE container):
  python3 /video_stream_sender.py --source images:/tmp/coco_imgs \\
      --resolution 1080p --fps 60 --duration 60 \\
      --csv /tmp/vs_<tag>.csv --json-out /tmp/vs_<tag>.json --tag <tag>
"""

import argparse
import collections
import io
import json
import os
import socket
import struct
import sys
import threading
import time

try:
    from PIL import Image, ImageDraw
except ImportError:
    Image = None
    ImageDraw = None

REQ = struct.Struct(">IIIHQQ")        # 30 bytes (matches video_stream/server.py)
RESP = struct.Struct(">IBIIIfffQ")    # 37 bytes — added chunk_spread_ms (server single-clock)

RESOLUTIONS = {
    "480p":  (640, 480),
    "720p":  (1280, 720),
    "1080p": (1920, 1080),
    "1440p": (2560, 1440),
    "4k":    (3840, 2160),
}

DEFAULT_SERVER = (os.environ.get("CORE_PUBLIC_IP", "127.0.0.1"), 9200)   # site.env CORE_PUBLIC_IP


def now_ns():
    return int(time.time() * 1e9)   # 3.6-safe (no time.time_ns)


def percentile(sorted_vals, p):
    if not sorted_vals:
        return 0.0
    k = (len(sorted_vals) - 1) * p
    f = int(k)
    c = min(f + 1, len(sorted_vals) - 1)
    if f == c:
        return float(sorted_vals[f])
    return float(sorted_vals[f] + (sorted_vals[c] - sorted_vals[f]) * (k - f))


# ---------- Frame sources ----------

class ImageDirSource:
    """Cycle JPEGs in a directory, resized to the target resolution."""
    def __init__(self, path, wh, quality=85):
        import glob
        self.files = sorted(glob.glob(os.path.join(path, "*.jpg")))
        if not self.files:
            raise RuntimeError("no *.jpg in {}".format(path))
        self.wh = wh
        self.quality = quality
        self.i = 0
        # Pre-encode once per unique file to keep per-frame cost low/realistic.
        self._cache = {}

    def read(self):
        f = self.files[self.i % len(self.files)]
        self.i += 1
        blob = self._cache.get(f)
        if blob is None:
            img = Image.open(f).convert("RGB").resize(self.wh, Image.BILINEAR)
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=self.quality)
            blob = buf.getvalue()
            self._cache[f] = blob
        return blob

    def close(self):
        pass


class SyntheticSource:
    """Generated frames: frame number + timestamp + colored blocks so the
    JPEG size is realistic for the target resolution."""
    def __init__(self, wh, quality=85):
        self.wh = wh
        self.quality = quality
        self.n = 0

    def read(self):
        import random
        w, h = self.wh
        img = Image.new("RGB", (w, h))
        d = ImageDraw.Draw(img)
        # Random blocks -> non-trivial JPEG entropy (realistic size).
        step = max(w // 24, 16)
        for x in range(0, w, step):
            for y in range(0, h, step):
                d.rectangle([x, y, x + step, y + step],
                            fill=(random.randint(0, 255),
                                  random.randint(0, 255),
                                  random.randint(0, 255)))
        d.text((20, 20), "frame {}  {}".format(self.n, now_ns()))
        self.n += 1
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=self.quality)
        return buf.getvalue()

    def close(self):
        pass


class RealSenseSource:
    """Intel RealSense color stream via pyrealsense2 (lazy import)."""
    def __init__(self, wh, fps, quality=85):
        import pyrealsense2 as rs  # noqa: lazy; only needed for this source
        import numpy as np
        self._rs = rs
        self._np = np
        self.wh = wh
        self.quality = quality
        self.pipeline = rs.pipeline()
        cfg = rs.config()
        cfg.enable_stream(rs.stream.color, wh[0], wh[1], rs.format.bgr8, fps)
        self.pipeline.start(cfg)

    def read(self):
        frames = self.pipeline.wait_for_frames()
        c = frames.get_color_frame()
        arr = self._np.asanyarray(c.get_data())  # BGR
        img = Image.fromarray(arr[:, :, ::-1])    # -> RGB
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=self.quality)
        return buf.getvalue()

    def close(self):
        try:
            self.pipeline.stop()
        except Exception:
            pass


class WebcamSource:
    """V4L2 / UVC webcam via OpenCV (cv2). Supports separate capture and
    target sizes so you can grab at the cam's native max mode (e.g. 1440p)
    and emit at a larger size (e.g. 4K) for bandwidth-stress testing.
    A background thread captures at the cam's hardware FPS and caches the
    latest JPEG; read() returns the cache. When the producer ticks faster
    than the cam (e.g. 60 fps producer vs 30 fps cam) the same frame is
    emitted multiple times — frame-doubling, on purpose."""
    def __init__(self, device, capture_wh, target_wh, capture_fps, quality=85):
        import cv2
        import threading as _th
        self._cv2 = cv2
        self.target_wh = target_wh
        self.quality = quality
        d = device
        if isinstance(device, str) and device.lstrip("/").isdigit():
            d = int(device)
        self.cap = cv2.VideoCapture(d, cv2.CAP_V4L2)
        if not self.cap.isOpened():
            raise RuntimeError("could not open webcam {!r}".format(device))
        # MJPG fourcc + native capture size; minimal kernel buffer so we get
        # the freshest frame, not a stale one.
        self.cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
        self.cap.set(cv2.CAP_PROP_FRAME_WIDTH,  capture_wh[0])
        self.cap.set(cv2.CAP_PROP_FRAME_HEIGHT, capture_wh[1])
        self.cap.set(cv2.CAP_PROP_FPS, capture_fps)
        try:
            self.cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        except Exception:
            pass
        self._latest = b""
        self._lock = _th.Lock()
        self._stop = _th.Event()
        self._cap_thread = _th.Thread(target=self._capture_loop, daemon=True)
        self._cap_thread.start()
        # Wait briefly for the first frame to land before we start emitting.
        for _ in range(40):
            with self._lock:
                if self._latest:
                    break
            time.sleep(0.05)
        if not self._latest:
            raise RuntimeError("no frame from webcam {!r} in 2s".format(device))

    def _capture_loop(self):
        while not self._stop.is_set():
            ok, frame = self.cap.read()
            if not ok:
                time.sleep(0.05)
                continue
            if (frame.shape[1], frame.shape[0]) != self.target_wh:
                frame = self._cv2.resize(frame, self.target_wh,
                                         interpolation=self._cv2.INTER_LINEAR)
            ok, buf = self._cv2.imencode(".jpg", frame,
                                          [self._cv2.IMWRITE_JPEG_QUALITY,
                                           self.quality])
            if ok:
                jpg = buf.tobytes()
                with self._lock:
                    self._latest = jpg

    def read(self):
        with self._lock:
            return self._latest

    def close(self):
        self._stop.set()
        try:
            self._cap_thread.join(timeout=1.0)
        except Exception:
            pass
        try:
            self.cap.release()
        except Exception:
            pass


def make_source(spec, target_wh, target_fps,
                capture_wh=None, capture_fps=None):
    if spec == "synthetic":
        return SyntheticSource(target_wh)
    if spec == "realsense":
        return RealSenseSource(target_wh, int(target_fps))
    if spec.startswith("images:"):
        return ImageDirSource(spec.split(":", 1)[1], target_wh)
    # Webcam: either --source webcam (uses /dev/video0) or --source v4l2:/dev/videoN
    if spec == "webcam" or spec.startswith("v4l2:"):
        dev = "/dev/video0" if spec == "webcam" else spec.split(":", 1)[1]
        cwh = capture_wh or target_wh
        cfps = int(capture_fps) if capture_fps else int(target_fps)
        return WebcamSource(dev, cwh, target_wh, cfps)
    raise ValueError("unknown --source {!r}".format(spec))


# ---------- Bounded drop-oldest queue ----------

class DropOldestQueue:
    def __init__(self, maxlen):
        self.dq = collections.deque()
        self.maxlen = maxlen
        self.cv = threading.Condition()
        self.dropped = 0
        self.closed = False

    def put(self, item):
        with self.cv:
            if len(self.dq) >= self.maxlen:
                self.dq.popleft()
                self.dropped += 1
            self.dq.append(item)
            self.cv.notify()

    def get(self, timeout=0.5):
        with self.cv:
            if not self.dq:
                self.cv.wait(timeout)
            if self.dq:
                return self.dq.popleft()
            return None

    def close(self):
        with self.cv:
            self.closed = True
            self.cv.notify_all()


# ---------- Streamer ----------

class Streamer:
    def __init__(self, host, port, chunk_payload, sndbuf, qlen, bind_dev=None,
                 pace_us=0.0):
        self.addr = (host, port)
        self.chunk_payload = chunk_payload
        # inter-chunk pacing (s): spreads a frame's chunk burst so a small/UL-
        # limited cell (e.g. OAI TDD) doesn't drop the whole frame at once.
        self.pace_s = pace_us / 1e6
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        # SO_BINDTODEVICE: pin to the oaitun PDU-session iface when the UE runs
        # network_mode:host (X300 setup). Needs root.
        if bind_dev:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE,
                                 bind_dev.encode())
        try:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, sndbuf)
        except OSError:
            pass
        self.sock.settimeout(0.3)
        self.q = DropOldestQueue(qlen)
        self.lock = threading.Lock()
        self.frames = {}        # frame_id -> per-frame record
        self.stop_evt = threading.Event()

    # producer
    def produce(self, source, fps, duration):
        period = 1.0 / fps if fps > 0 else 0.0
        t_start = time.time()
        fid = 0
        next_t = t_start
        while time.time() - t_start < duration and not self.stop_evt.is_set():
            try:
                blob = source.read()
            except Exception as e:
                print("source.read failed: {}".format(e), flush=True)
                break
            t_cap = now_ns()
            rec = {"frame_id": fid, "bytes": len(blob),
                   "t_capture": t_cap, "t_enqueue": t_cap,
                   "t_dequeue": 0, "status": -1, "n_recv": 0, "n_total": 0,
                   "bs_queue_ms": 0.0, "infer_ms": 0.0, "chunk_spread_ms": 0.0,
                   "rtt_ms": 0.0}
            with self.lock:
                self.frames[fid] = rec
            self.q.put((fid, blob, t_cap))
            fid += 1
            next_t += period
            sleep_for = next_t - time.time()
            if sleep_for > 0:
                time.sleep(sleep_for)
        self.stop_evt.set()
        return fid

    # transmitter
    def transmit(self):
        while not self.stop_evt.is_set() or len(self.q.dq) > 0:
            item = self.q.get(timeout=0.3)
            if item is None:
                if self.stop_evt.is_set():
                    break
                continue
            fid, blob, t_cap = item
            t_deq = now_ns()
            with self.lock:
                r = self.frames.get(fid)
                if r is not None:
                    r["t_dequeue"] = t_deq
            n_chunks = (len(blob) + self.chunk_payload - 1) // self.chunk_payload
            t_snd = now_ns()
            for idx in range(n_chunks):
                seg = blob[idx * self.chunk_payload:(idx + 1) * self.chunk_payload]
                pkt = REQ.pack(fid, idx, n_chunks, len(seg), t_cap, t_snd) + seg
                try:
                    self.sock.sendto(pkt, self.addr)
                except OSError:
                    pass
                if self.pace_s > 0:
                    time.sleep(self.pace_s)

    # result receiver
    def receive(self):
        while not self.stop_evt.is_set() or self._pending():
            try:
                data, _ = self.sock.recvfrom(64)
            except socket.timeout:
                continue
            except OSError:
                break
            if len(data) < RESP.size:
                continue
            (fid, status, n_recv, n_total, n_dets,
             bs_q_ms, inf_ms, chunk_spread_ms,
             t_cap_echo) = RESP.unpack(data[:RESP.size])
            rtt = (now_ns() - t_cap_echo) / 1e6
            with self.lock:
                r = self.frames.get(fid)
                if r is not None:
                    r["status"] = status
                    r["n_recv"] = n_recv
                    r["n_total"] = n_total
                    r["bs_queue_ms"] = round(bs_q_ms, 2)
                    r["infer_ms"] = round(inf_ms, 2)
                    r["chunk_spread_ms"] = round(chunk_spread_ms, 2)
                    r["rtt_ms"] = round(rtt, 2)
                    r["n_dets"] = int(n_dets)

    def _pending(self):
        # keep receiving briefly after stop to catch in-flight replies
        return time.time() < self._drain_until if hasattr(self, "_drain_until") else False

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


def summarize(frames, elapsed_s):
    rows = list(frames.values())
    n = len(rows)
    decoded = [r for r in rows if r["status"] == 2]
    decode_fail = [r for r in rows if r["status"] == 1]
    incomplete = [r for r in rows if r["status"] == 0]
    bs_dropped = [r for r in rows if r["status"] == 3]
    no_reply = [r for r in rows if r["status"] == -1]

    rtt = sorted(r["rtt_ms"] for r in decoded) if decoded else []
    sendq = sorted(((r["t_dequeue"] - r["t_enqueue"]) / 1e6)
                   for r in decoded if r["t_dequeue"]) if decoded else []
    bsq = sorted(r["bs_queue_ms"] for r in decoded) if decoded else []
    inf = sorted(r["infer_ms"] for r in decoded) if decoded else []
    cspread = sorted(r["chunk_spread_ms"] for r in decoded) if decoded else []
    bytes_sent = sum(r["bytes"] for r in rows)

    def band(s):
        return {"p50": round(percentile(s, 0.5), 1),
                "p95": round(percentile(s, 0.95), 1),
                "p99": round(percentile(s, 0.99), 1),
                "max": round(s[-1], 1) if s else 0}

    return {
        "frames_produced": n,
        "decoded": len(decoded),
        "decode_fail": len(decode_fail),
        "incomplete_lost": len(incomplete),
        "bs_dropped_qfull": len(bs_dropped),
        "no_reply": len(no_reply),
        "completion_pct": round(len(decoded) / n * 100, 2) if n else 0,
        "effective_fps": round(len(decoded) / elapsed_s, 2) if elapsed_s else 0,
        "up_mbps": round(bytes_sent * 8 / elapsed_s / 1e6, 3) if elapsed_s else 0,
        "rtt_ms": band(rtt),
        "send_queue_ms": band(sendq),
        "bs_queue_ms": band(bsq),
        "infer_ms": band(inf),
        "chunk_spread_ms": band(cspread),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default=DEFAULT_SERVER[0])
    ap.add_argument("--port", type=int, default=DEFAULT_SERVER[1])
    ap.add_argument("--source", default="images:/tmp/coco_imgs",
                    help="realsense | synthetic | images:/path")
    ap.add_argument("--resolution", choices=list(RESOLUTIONS.keys()),
                    default="1080p",
                    help="target output resolution (frames upscaled to this)")
    ap.add_argument("--fps", type=float, default=60.0,
                    help="target output frame rate (frame-doubles if > capture-fps)")
    ap.add_argument("--capture-resolution", choices=list(RESOLUTIONS.keys()),
                    default="",
                    help="webcam-only: native capture mode (default = --resolution)")
    ap.add_argument("--capture-fps", type=float, default=0.0,
                    help="webcam-only: native capture fps (default = --fps)")
    ap.add_argument("--duration", type=float, default=60.0)
    ap.add_argument("--chunk-payload", type=int, default=1380)
    ap.add_argument("--send-queue", type=int, default=120,
                    help="bounded send queue depth; full => drop oldest frame")
    ap.add_argument("--sndbuf", type=int, default=16 * 1024 * 1024)
    ap.add_argument("--drain-s", type=float, default=3.0,
                    help="keep receiving replies this long after the stream ends")
    ap.add_argument("--csv", default="")
    ap.add_argument("--json-out", default="")
    ap.add_argument("--tag", default="vs")
    ap.add_argument("--bind-dev", default="",
                    help="SO_BINDTODEVICE iface (e.g. oaitun_ue1) — for UE "
                         "network_mode:host (X300 setup)")
    ap.add_argument("--pace-us", type=float, default=0.0,
                    help="sleep this many us between chunks; spreads the per-"
                         "frame burst for UL-limited cells (OAI TDD)")
    args = ap.parse_args()

    if Image is None:
        print("Pillow required", file=sys.stderr)
        return 1
    wh = RESOLUTIONS[args.resolution]
    cap_wh = RESOLUTIONS[args.capture_resolution] if args.capture_resolution else None
    cap_fps = args.capture_fps if args.capture_fps > 0 else None
    try:
        source = make_source(args.source, wh, args.fps,
                              capture_wh=cap_wh, capture_fps=cap_fps)
    except Exception as e:
        print("failed to open source {!r}: {}".format(args.source, e),
              file=sys.stderr)
        return 1

    s = Streamer(args.host, args.port, args.chunk_payload, args.sndbuf,
                 args.send_queue, bind_dev=(args.bind_dev or None),
                 pace_us=args.pace_us)
    print("[{}] source={} {} @ {}fps -> {}:{}  dur={}s".format(
        args.tag, args.source, args.resolution, args.fps,
        args.host, args.port, args.duration), flush=True)

    rx = threading.Thread(target=s.receive, daemon=True)
    tx = threading.Thread(target=s.transmit, daemon=True)
    rx.start()
    tx.start()

    t0 = time.time()
    n_produced = s.produce(source, args.fps, args.duration)
    elapsed = time.time() - t0
    source.close()

    # Allow late replies to land before we summarize.
    s._drain_until = time.time() + args.drain_s
    time.sleep(args.drain_s)
    s.stop_evt.set()
    s.q.close()
    tx.join(timeout=2.0)
    rx.join(timeout=2.0)
    s.close()

    summ = summarize(s.frames, elapsed)
    summ["tag"] = args.tag
    summ["source"] = args.source
    summ["resolution"] = args.resolution
    summ["target_fps"] = args.fps
    summ["send_queue_dropped"] = s.q.dropped

    print("\n[{}] produced={} decoded={} ({}%) lost={} bsdrop={} noreply={} "
          "eff_fps={} up={}Mbps".format(
              args.tag, summ["frames_produced"], summ["decoded"],
              summ["completion_pct"], summ["incomplete_lost"],
              summ["bs_dropped_qfull"], summ["no_reply"],
              summ["effective_fps"], summ["up_mbps"]), flush=True)
    print("[{}] rtt ms p50/p95/p99/max = {}/{}/{}/{}".format(
        args.tag, summ["rtt_ms"]["p50"],
        summ["rtt_ms"]["p95"], summ["rtt_ms"]["p99"],
        summ["rtt_ms"]["max"]), flush=True)
    print("[{}] delay split p50  send_q={}  bs_q={}  infer={}  chunk_spread={}".format(
        args.tag, summ["send_queue_ms"]["p50"], summ["bs_queue_ms"]["p50"],
        summ["infer_ms"]["p50"], summ["chunk_spread_ms"]["p50"]), flush=True)

    if args.csv:
        os.makedirs(os.path.dirname(args.csv) or ".", exist_ok=True)
        with open(args.csv, "w") as f:
            f.write("frame_id,bytes,t_capture_ns,t_enqueue_ns,t_dequeue_ns,"
                    "status,n_recv,n_total,n_dets,send_queue_ms,bs_queue_ms,"
                    "infer_ms,chunk_spread_ms,rtt_ms\n")
            for fid in sorted(s.frames):
                r = s.frames[fid]
                sq = (r["t_dequeue"] - r["t_enqueue"]) / 1e6 if r["t_dequeue"] else 0
                f.write("{},{},{},{},{},{},{},{},{},{},{},{},{},{}\n".format(
                    r["frame_id"], r["bytes"], r["t_capture"], r["t_enqueue"],
                    r["t_dequeue"], r["status"], r["n_recv"], r["n_total"],
                    r.get("n_dets", 0), round(sq, 2), r["bs_queue_ms"],
                    r["infer_ms"], r.get("chunk_spread_ms", 0.0),
                    r["rtt_ms"]))
        print("csv -> {}".format(args.csv), flush=True)

    if args.json_out:
        os.makedirs(os.path.dirname(args.json_out) or ".", exist_ok=True)
        with open(args.json_out, "w") as f:
            json.dump(summ, f, indent=2)
        print("json -> {}".format(args.json_out), flush=True)
    print("SUMMARY " + json.dumps(summ), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
