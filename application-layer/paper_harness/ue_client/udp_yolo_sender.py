"""
UDP YOLO sender — runs ON THE UE machine (Python 3.6.9 compatible).

Chunks each JPEG into UDP datagrams and fires them with NO retransmission.
A single response datagram from the server tells us whether the image was
reassembled and decoded. If chunks were lost on the link, the image never
completes and that inference is simply gone — which is the whole point: it
turns link contention into measurable application data loss.

MEASUREMENT SPLIT (2026-07-16): this sender is the AUTHORITATIVE measurement
point for OFFERED LOAD only — images_sent, chunks_sent, payload/wire bytes,
offered Mbps, send_errors. Delivery, reconstruction (the p^N loss->frame
check) and GPU stats are measured authoritatively by the SERVER; anything
echoed back here via response datagrams is convenience, not ground truth.
Wire accounting: wire_bytes = datagram (14 B header + payload) + 28 B UDP/IP.

Wire format matches udp_yolo/server.py:
  request : >IIIH  image_id, chunk_idx, total_chunks, payload_len  + payload
  response: >IBIIIf image_id, status, n_recv, n_total, n_dets, inf_ms
            status 2 = complete+decoded, 1 = complete+decode_fail,
                   0 = incomplete/timed out (from server reaper),
                  -1 = no response at all (sender side, server never replied)

Usage (inside the UE container):
  python3 /udp_yolo_sender.py /tmp/coco_imgs --all-tests --limit 64 \\
      --phases 1_baseline,2_4K_upscale --json-out /tmp/udp_yolo_<tag>.json \\
      --csv /tmp/udp_yolo_<tag>.csv --tag <tag>
"""

import argparse
import io
import json
import os
import signal
import socket
import struct
import sys
import threading
import time
from pathlib import Path

# Graceful stop: harness kills long-running fire-and-forget senders with
# SIGTERM at window end. Finish the current image, then fall through to the
# normal end-of-run path so SUMMARY/csv/json/_rtt.csv are still written.
_STOP = threading.Event()

try:
    from PIL import Image
except ImportError:
    Image = None

REQ_HDR = struct.Struct(">IIIH")
RESP = struct.Struct(">IBIIIf")

UDP_IP_OVERHEAD = 28   # 8 B UDP + 20 B IPv4 per datagram (matches server accounting)

UPSCALE_PRESETS = {
    "1080p": (1920, 1080),
    "1440p": (2560, 1440),
    "4k":    (3840, 2160),
    "8k":    (7680, 4320),
}

DEFAULT_SERVER = (os.environ.get("CORE_PUBLIC_IP", "127.0.0.1"), 9100)   # site.env CORE_PUBLIC_IP


def _parse_chunk(data):
    """Validate a datagram as a DL chunk (same >IIIH framing as the uplink).
    Returns (iid, idx, total, payload) or None. The exact-length check
    (len == header + plen) is what disambiguates chunks from the 21-byte
    summary response — a response never parses as a self-consistent chunk."""
    if len(data) < REQ_HDR.size:
        return None
    iid, idx, total, plen = REQ_HDR.unpack(data[:REQ_HDR.size])
    if total == 0 or idx >= total or len(data) != REQ_HDR.size + plen:
        return None
    return iid, idx, total, data[REQ_HDR.size:]


def now_ns():
    return int(time.time() * 1e9)


def percentile(sorted_vals, p):
    if not sorted_vals:
        return 0.0
    k = (len(sorted_vals) - 1) * p
    f = int(k)
    c = min(f + 1, len(sorted_vals) - 1)
    if f == c:
        return float(sorted_vals[f])
    return float(sorted_vals[f] + (sorted_vals[c] - sorted_vals[f]) * (k - f))


def encode_image(path, upscale, resize=None):
    target = UPSCALE_PRESETS[upscale] if upscale else resize
    if target:
        if Image is None:
            raise RuntimeError("Pillow required for --upscale/--resize")
        img = Image.open(path).convert("RGB").resize(target, Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=90)
        return buf.getvalue()
    with open(path, "rb") as f:
        return f.read()


class UdpYoloClient:
    def __init__(self, host, port, chunk_payload, sndbuf, bind_dev=None):
        self.addr = (host, port)
        self.chunk_payload = chunk_payload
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
        try:  # big RCVBUF for the annotated-image downlink
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8 * 1024 * 1024)
        except OSError:
            pass
        self.sock.settimeout(0.2)
        # downlink (annotated-image) reassembly state, filled by recv_loop()
        self.dl = {"images": 0, "chunks": 0, "bytes": 0, "dets": 0}
        self._dl_partial = {}
        self._dl_stop = False
        # Single-reader dispatch: when recv_loop() runs (--recv-dl), it is the
        # ONLY thread reading the socket. It routes 21-byte summary responses
        # into _resp for send_image() waiters. Two threads racing recvfrom on
        # one socket would randomly steal each other's datagrams (and the old
        # 64-byte waiter buffer silently truncated 1414-byte DL chunks).
        self.recv_dl_active = False
        self._resp = {}                       # image_id -> response tuple
        self._resp_cv = threading.Condition()
        # App-level RTT (works in fire-and-forget too): send_image stamps each
        # image's send-start; recv_loop matches the FIRST returning reply
        # (summary response or completed annotated blob) -> rtt sample. This is
        # the full UL + server queue/infer + DL application round trip.
        self._sent_t = {}                     # image_id -> t_send_start (ns)
        self.rtt = []                         # (image_id, rtt_ms) samples

    def send_image(self, image_id, body, resp_timeout, pace_every, pace_us, no_wait=False):
        n_chunks = (len(body) + self.chunk_payload - 1) // self.chunk_payload
        t0 = now_ns()
        if self.recv_dl_active:
            # stamp for app-RTT matching in recv_loop (works in fire-and-forget too)
            with self._resp_cv:
                self._sent_t[image_id] = t0
                if len(self._sent_t) > 8192:           # bound under DL loss
                    for k in list(self._sent_t)[:4096]:
                        self._sent_t.pop(k, None)
        sent = 0
        send_errors = 0
        payload_bytes = 0
        wire_bytes = 0
        for idx in range(n_chunks):
            seg = body[idx * self.chunk_payload:(idx + 1) * self.chunk_payload]
            pkt = REQ_HDR.pack(image_id, idx, n_chunks, len(seg)) + seg
            try:
                self.sock.sendto(pkt, self.addr)
                sent += 1
                payload_bytes += len(seg)
                wire_bytes += len(pkt) + UDP_IP_OVERHEAD
            except OSError:
                send_errors += 1
            if pace_every and pace_us and (idx + 1) % pace_every == 0:
                time.sleep(pace_us / 1e6)

        r = {
            "image_id": image_id,
            "bytes": len(body),
            "chunks_sent": sent,
            "chunks_total": n_chunks,
            "send_errors": send_errors,
            "payload_bytes_sent": payload_bytes,
            "wire_bytes_sent": wire_bytes,
            "t_send_ns": t0,            # absolute send-start — the path-timing anchor
            "t_send_end_ns": now_ns(),  # last chunk handed to the kernel (push window)
        }

        # Fire-and-forget: do NOT wait for the detection. This keeps the UE's send
        # rate a property of the NETWORK (the slice), not of the backend GPU — the
        # server's inference queue absorbs the mismatch and reports the GPU side
        # (infer img/s, queue depth, drops) separately.
        if no_wait:
            r.update({
                "status": -2,            # fire-and-forget: no response expected
                "server_n_recv": 0,
                "n_dets": 0,
                "inf_ms": 0.0,
                "wall_ms": round((now_ns() - t0) / 1e6, 1),
            })
            return r

        # Wait for exactly one response for this image_id
        deadline = time.time() + resp_timeout
        status, n_recv, n_total, n_dets, inf_ms = -1, 0, n_chunks, 0, 0.0
        if self.recv_dl_active:
            # recv_loop() is the sole socket reader; wait for it to dispatch
            # this image's response into _resp (no second recvfrom racer).
            with self._resp_cv:
                while image_id not in self._resp and time.time() < deadline:
                    self._resp_cv.wait(0.2)
                tup = self._resp.pop(image_id, None)
            if tup is not None:
                status, n_recv, n_total, n_dets, inf_ms = tup
        else:
            while time.time() < deadline:
                try:
                    data, _ = self.sock.recvfrom(2048)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if _parse_chunk(data) is not None:
                    continue          # stray DL chunk (annotated server, no --recv-dl)
                if len(data) != RESP.size:
                    continue
                r_iid, r_status, r_recv, r_total, r_dets, r_inf = RESP.unpack(data)
                if r_iid != image_id:
                    continue
                status, n_recv, n_total, n_dets, inf_ms = r_status, r_recv, r_total, r_dets, r_inf
                break
        wall_ms = (now_ns() - t0) / 1e6
        r.update({
            "status": status,
            "server_n_recv": n_recv,
            "n_dets": n_dets,
            "inf_ms": round(inf_ms, 1),
            "wall_ms": round(wall_ms, 1),
        })
        return r

    def _rtt_sample(self, image_id):
        """Called under _resp_cv on the FIRST reply for an image: app-level RTT
        = send-start -> reply arrival (UL + server queue/infer + DL)."""
        t0 = self._sent_t.pop(image_id, None)
        if t0 is not None:
            tn = now_ns()
            self.rtt.append((image_id, (tn - t0) / 1e6, tn))   # keep the absolute
            # reply-arrival anchor too -> offline DL-leg derivation

    def recv_loop(self, save_dir=None, save_limit=0):
        """SOLE socket reader while active (--recv-dl). Reassembles the server's
        chunked annotated/echo downlink AND dispatches 21-byte summary responses
        to send_image() waiters via _resp — the two datagram kinds are told apart
        by _parse_chunk()'s exact-length validation, never by a racing recvfrom.
        Reassembled blob = [u32 meta_len][meta json][annotated jpeg]."""
        if save_dir:
            os.makedirs(save_dir, exist_ok=True)
        while not self._dl_stop:
            try:
                data, _ = self.sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                break
            ch = _parse_chunk(data)
            if ch is None:
                if len(data) == RESP.size:      # summary response -> waiter
                    r = RESP.unpack(data)
                    with self._resp_cv:
                        self._resp[r[0]] = r[1:]
                        if len(self._resp) > 1000:   # bound if no one is waiting
                            for k in list(self._resp)[:500]:
                                self._resp.pop(k, None)
                        self._rtt_sample(r[0])
                        self._resp_cv.notify_all()
                continue
            iid, idx, total, payload = ch
            self.dl["chunks"] += 1
            self.dl["bytes"] += len(data)
            st = self._dl_partial.get(iid)
            if st is None:
                st = {}
                self._dl_partial[iid] = st
            st[idx] = payload
            if len(st) >= total:
                blob = b"".join(st.get(i, b"") for i in range(total))
                self._dl_partial.pop(iid, None)
                try:
                    mlen = struct.unpack(">I", blob[:4])[0]
                    meta = json.loads(blob[4:4 + mlen].decode())
                    annotated = blob[4 + mlen:]
                    self.dl["images"] += 1
                    self.dl["dets"] += int(meta.get("n_dets", 0))
                    if save_dir and self.dl["images"] <= save_limit and annotated:
                        with open(os.path.join(save_dir, "annotated_%d.jpg" % iid), "wb") as f:
                            f.write(annotated)
                    # Annotated mode has no 21-byte summary datagram — the blob IS
                    # the reply. Complete any send_image() waiter from its meta so
                    # waiting mode works (wall_ms = full UL+queue+infer+DL trip).
                    with self._resp_cv:
                        self._resp[iid] = (int(meta.get("status", 2)), total, total,
                                           int(meta.get("n_dets", 0)),
                                           float(meta.get("inf_ms", 0.0)))
                        self._rtt_sample(iid)
                        self._resp_cv.notify_all()
                except Exception:
                    pass
            if len(self._dl_partial) > 4000:            # bound the buffer under DL loss
                for k in list(self._dl_partial.keys())[:2000]:
                    self._dl_partial.pop(k, None)

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


class PhaseStats:
    def __init__(self, name):
        self.name = name
        self.rows = []
        self.t0 = time.time()
        self.t1 = self.t0
        # OFFERED LOAD counters — the sender's authoritative metrics
        self.images_sent = 0
        self.chunks_sent = 0
        self.send_errors = 0
        self.payload_bytes_sent = 0
        self.wire_bytes_sent = 0

    def record(self, r):
        self.t1 = time.time()
        self.rows.append(r)
        self.images_sent += 1
        self.chunks_sent += r["chunks_sent"]
        self.send_errors += r["send_errors"]
        self.payload_bytes_sent += r["payload_bytes_sent"]
        self.wire_bytes_sent += r["wire_bytes_sent"]

    @property
    def elapsed(self):
        return max(self.t1 - self.t0, 1e-6)

    def summary(self):
        n = len(self.rows)
        decoded = [r for r in self.rows if r["status"] == 2]
        decode_fail = [r for r in self.rows if r["status"] == 1]
        incomplete = [r for r in self.rows if r["status"] == 0]
        no_resp = [r for r in self.rows if r["status"] == -1]
        fire_forget = [r for r in self.rows if r["status"] == -2]
        walls = sorted(r["wall_ms"] for r in decoded) if decoded else []
        infs = sorted(r["inf_ms"] for r in decoded) if decoded else []
        offered_payload_mbps = round(self.payload_bytes_sent * 8 / self.elapsed / 1e6, 3)
        offered_wire_mbps = round(self.wire_bytes_sent * 8 / self.elapsed / 1e6, 3)
        return {
            "name": self.name,
            "n_images": n,
            "n_decoded": len(decoded),
            "n_decode_fail": len(decode_fail),
            "n_incomplete": len(incomplete),
            "n_no_response": len(no_resp),
            "n_fire_and_forget": len(fire_forget),
            "completion_rate_pct": round(len(decoded) / n * 100, 2) if n else 0,
            "loss_failures": len(incomplete) + len(no_resp),
            "elapsed_s": round(self.elapsed, 2),
            # offered load (authoritative on the sender side)
            "images_sent": self.images_sent,
            "chunks_sent": self.chunks_sent,
            "send_errors": self.send_errors,
            "payload_bytes_sent": self.payload_bytes_sent,
            "wire_bytes_sent": self.wire_bytes_sent,
            "offered_payload_mbps": offered_payload_mbps,
            "offered_wire_mbps": offered_wire_mbps,
            "up_mbps": offered_payload_mbps,   # kept for older tooling
            "wall_ms": {
                "p50": round(percentile(walls, 0.5), 1),
                "p95": round(percentile(walls, 0.95), 1),
                "p99": round(percentile(walls, 0.99), 1),
                "max": round(walls[-1], 1) if walls else 0,
            },
            "inf_ms": {
                "p50": round(percentile(infs, 0.5), 1),
                "p95": round(percentile(infs, 0.95), 1),
            },
        }


def run_phase(name, client, images, upscale, resp_timeout, pace_every, pace_us,
              image_id_start, no_wait=False, resize=None):
    st = PhaseStats(name)
    iid = image_id_start
    print("\n[{}] N={} upscale={} resize={}".format(
        name, len(images), upscale or "native", "x".join(map(str, resize)) if resize else "none"),
        flush=True)
    next_report = time.time() + 3.0
    for p in images:
        if _STOP.is_set():
            print("  [stop] signal received — closing out {} after {} images".format(
                name, st.images_sent), flush=True)
            break
        try:
            body = encode_image(p, upscale, resize)
        except Exception as e:
            print("  encode failed {}: {}".format(p.name, e), flush=True)
            continue
        r = client.send_image(iid, body, resp_timeout, pace_every, pace_us, no_wait)
        st.record(r)
        iid += 1
        if time.time() >= next_report:
            s = st.summary()
            print("  ... {}/{} decoded  fails={}  offered={:.2f}Mbps  errs={}".format(
                s["n_decoded"], s["n_images"], s["loss_failures"],
                s["offered_payload_mbps"], s["send_errors"]),
                flush=True)
            next_report = time.time() + 3.0
    s = st.summary()
    print("  done: {} images, {} chunks, {} decoded ({:.1f}%), {} lost-failures, "
          "{} send-errors, {:.1f}s, offered={:.2f}Mbps (wire {:.2f}Mbps)".format(
              s["n_images"], s["chunks_sent"], s["n_decoded"],
              s["completion_rate_pct"], s["loss_failures"], s["send_errors"],
              s["elapsed_s"], s["offered_payload_mbps"],
              s["offered_wire_mbps"]), flush=True)
    return st, iid


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("images_dir")
    ap.add_argument("--host", default=DEFAULT_SERVER[0])
    ap.add_argument("--port", type=int, default=DEFAULT_SERVER[1])
    ap.add_argument("--limit", type=int, default=64)
    ap.add_argument("--chunk-payload", type=int, default=1400)
    ap.add_argument("--resp-timeout", type=float, default=14.0,
                    help="seconds to wait for the server's per-image response")
    ap.add_argument("--no-wait", action="store_true",
                    help="fire-and-forget: push images without waiting for the detection. "
                         "Makes the send rate a property of the NETWORK (the slice) instead "
                         "of the backend GPU; the server's queue absorbs the mismatch and "
                         "reports infer img/s + queue depth + drops separately. "
                         "up_mbps is then the UL throughput; decode stats come from the server.")
    # NOTE: defaults raised from (64, 300) -> (3, 5000). The BS-side UDP server
    # requests a 16MB SO_RCVBUF, but the base-station kernel clamps it to
    # net.core.rmem_max (~208KB on this host, not tunable from here without
    # touching the shared EPC netns). That fixed buffer holds ~256 datagrams,
    # so weaker pacing makes *every* multi-hundred-chunk 4K image drop at the
    # BS socket before the LTE link is even the bottleneck (measured: hard
    # 256/734 ceiling -> 0% completion on a quiet link). The server's blocking
    # YOLO inference (~80ms) between images also stalls its recv loop, so the
    # next image's burst must not overrun the small buffer during that stall.
    # At (3, 5000) the buffer drains between bursts and 4K completes 100% with
    # no contention (verified 8/8), so any contention-induced loss is now
    # attributable to the LTE link, not a local buffer artifact. Protocol
    # unchanged; only this pacing default changed.
    ap.add_argument("--pace-every", type=int, default=3,
                    help="sleep every N chunks to avoid BS-side socket-buffer drop")
    ap.add_argument("--pace-us", type=float, default=5000.0,
                    help="sleep duration in microseconds at each pace point")
    ap.add_argument("--upscale", choices=list(UPSCALE_PRESETS.keys()), default="")
    ap.add_argument("--resize", default="",
                    help="resize each image to WxH before sending, e.g. 640x480 "
                         "(ignored when --upscale is set)")
    ap.add_argument("--all-tests", action="store_true")
    ap.add_argument("--phases", default="",
                    help="subset of 1_baseline,2_4K_upscale")
    ap.add_argument("--sndbuf", type=int, default=16 * 1024 * 1024)
    ap.add_argument("--csv", default="")
    ap.add_argument("--json-out", default="")
    ap.add_argument("--tag", default="udp_yolo")
    ap.add_argument("--bind-dev", default="",
                    help="SO_BINDTODEVICE iface (e.g. oaitun_ue1) — for UE "
                         "network_mode:host (X300 setup)")
    ap.add_argument("--recv-dl", action="store_true",
                    help="start a downlink receive thread that reassembles the server's "
                         "annotated-image replies (pair with server --reply-mode annotated)")
    ap.add_argument("--save-annotated", default="",
                    help="dir to save the first --save-limit reassembled annotated images")
    ap.add_argument("--save-limit", type=int, default=0, help="max annotated images to save")
    args = ap.parse_args()

    images_dir = Path(args.images_dir)
    if not images_dir.exists():
        print("{} does not exist".format(images_dir), file=sys.stderr)
        return 1
    all_images = sorted(images_dir.glob("*.jpg"))
    if not all_images:
        print("no jpgs in {}".format(images_dir), file=sys.stderr)
        return 1
    if args.limit <= len(all_images):
        images = all_images[:args.limit]
    else:                                  # cycle the pool to reach --limit so a fast-pace
        reps = -(-args.limit // len(all_images))   # push can stream the full duration without
        images = (all_images * reps)[:args.limit]  # running out (server keys by id, dups are fine)

    for _sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(_sig, lambda s, f: _STOP.set())

    client = UdpYoloClient(args.host, args.port, args.chunk_payload, args.sndbuf,
                           bind_dev=(args.bind_dev or None))
    dl_thread = None
    if args.recv_dl:
        client.recv_dl_active = True      # recv_loop becomes the sole socket reader
        dl_thread = threading.Thread(target=client.recv_loop,
                                     args=(args.save_annotated or None, args.save_limit),
                                     daemon=True)
        dl_thread.start()

    phases = [("1_baseline", ""), ("2_4K_upscale", "4k")]
    if not args.all_tests:
        phases = [("single_" + (args.upscale or "native"), args.upscale)]
    if args.phases:
        wanted = set(x.strip() for x in args.phases.split(",") if x.strip())
        phases = [p for p in phases if p[0] in wanted]

    resize = None
    if args.resize:
        w, h = args.resize.lower().split("x")
        resize = (int(w), int(h))

    all_stats = []
    iid = 1
    for pname, ups in phases:
        st, iid = run_phase(pname, client, images, ups, args.resp_timeout,
                            args.pace_every, args.pace_us, iid, args.no_wait, resize)
        all_stats.append(st)

    if dl_thread:
        time.sleep(2.0)                 # let the last in-flight annotated images arrive
        client._dl_stop = True
        dl_thread.join(timeout=3.0)
    client.close()

    total_elapsed = sum(st.elapsed for st in all_stats)
    totals = {
        "images_sent": sum(st.images_sent for st in all_stats),
        "chunks_sent": sum(st.chunks_sent for st in all_stats),
        "send_errors": sum(st.send_errors for st in all_stats),
        "payload_bytes_sent": sum(st.payload_bytes_sent for st in all_stats),
        "wire_bytes_sent": sum(st.wire_bytes_sent for st in all_stats),
        "elapsed_s": round(total_elapsed, 2),
        "offered_payload_mbps": round(
            sum(st.payload_bytes_sent for st in all_stats) * 8
            / max(total_elapsed, 1e-6) / 1e6, 3),
        "offered_wire_mbps": round(
            sum(st.wire_bytes_sent for st in all_stats) * 8
            / max(total_elapsed, 1e-6) / 1e6, 3),
    }

    print("\n" + "=" * 98)
    print("UDP-YOLO SUMMARY (sender = OFFERED LOAD; delivery/reconstruction truth is on the server)")
    print("=" * 98)
    hdr = ("{:<20} {:>6} {:>7} {:>8} {:>8} {:>6} {:>7} {:>5} {:>9} {:>8}"
           .format("phase", "imgs", "chunks", "decoded", "decode%", "lost",
                   "noResp", "errs", "off_Mbps", "wall_p50"))
    print(hdr)
    print("-" * 98)
    for st in all_stats:
        s = st.summary()
        print("{:<20} {:>6} {:>7} {:>8} {:>7.1f}% {:>6} {:>7} {:>5} {:>9.2f} {:>8.0f}"
              .format(s["name"], s["n_images"], s["chunks_sent"], s["n_decoded"],
                      s["completion_rate_pct"], s["n_incomplete"],
                      s["n_no_response"], s["send_errors"],
                      s["offered_payload_mbps"], s["wall_ms"]["p50"]))
    print("-" * 98)
    print("OFFERED TOTALS: images={} chunks={} errors={} payload={:.2f}MB wire={:.2f}MB "
          "offered_payload={:.2f}Mbps offered_wire={:.2f}Mbps".format(
              totals["images_sent"], totals["chunks_sent"], totals["send_errors"],
              totals["payload_bytes_sent"] / 1e6, totals["wire_bytes_sent"] / 1e6,
              totals["offered_payload_mbps"], totals["offered_wire_mbps"]))
    print("=" * 98)

    if args.csv:
        os.makedirs(os.path.dirname(args.csv) or ".", exist_ok=True)
        with open(args.csv, "w") as f:
            f.write("phase,image_id,bytes,chunks_sent,chunks_total,send_errors,"
                    "status,server_n_recv,n_dets,inf_ms,wall_ms,t_send_ns,t_send_end_ns\n")
            for st in all_stats:
                for r in st.rows:
                    f.write("{},{},{},{},{},{},{},{},{},{},{},{},{}\n".format(
                        st.name, r["image_id"], r["bytes"], r["chunks_sent"],
                        r["chunks_total"], r["send_errors"], r["status"],
                        r["server_n_recv"], r["n_dets"], r["inf_ms"], r["wall_ms"],
                        r.get("t_send_ns", 0), r.get("t_send_end_ns", 0)))
        print("csv -> {}".format(args.csv))

    out = {"tag": args.tag, "server": "{}:{}".format(args.host, args.port),
           "chunk_payload": args.chunk_payload,
           "offered_totals": totals,
           "phases": [st.summary() for st in all_stats]}
    if args.recv_dl:
        dl_mbps = round(client.dl["bytes"] * 8 / max(total_elapsed, 1e-6) / 1e6, 3)
        out["downlink"] = {"annotated_images_recv": client.dl["images"],
                           "dl_chunks_recv": client.dl["chunks"], "dl_bytes_recv": client.dl["bytes"],
                           "dl_mbps": dl_mbps, "detections_total": client.dl["dets"]}
        print("DOWNLINK annotated: images_recv=%d  dl=%.2f Mbps  chunks=%d  detections=%d" % (
            client.dl["images"], dl_mbps, client.dl["chunks"], client.dl["dets"]), flush=True)
        if client.rtt:
            vals = sorted(r[1] for r in client.rtt)
            out["app_rtt_ms"] = {"n": len(vals),
                                 "p50": round(percentile(vals, 0.5), 2),
                                 "p95": round(percentile(vals, 0.95), 2),
                                 "p99": round(percentile(vals, 0.99), 2),
                                 "mean": round(sum(vals) / len(vals), 2),
                                 "max": round(vals[-1], 2)}
            a = out["app_rtt_ms"]
            print("APP RTT (UL+server+DL): n=%d p50=%.1f p95=%.1f p99=%.1f mean=%.1f max=%.1f ms" % (
                a["n"], a["p50"], a["p95"], a["p99"], a["mean"], a["max"]), flush=True)
            if args.csv:
                rtt_path = args.csv.rsplit(".", 1)[0] + "_rtt.csv"
                with open(rtt_path, "w") as f:
                    f.write("image_id,rtt_ms,t_reply_ns\n")
                    for iid_, ms_, tn_ in client.rtt:
                        f.write("%d,%.3f,%d\n" % (iid_, ms_, tn_))
                print("rtt csv -> {}".format(rtt_path))
    if args.json_out:
        os.makedirs(os.path.dirname(args.json_out) or ".", exist_ok=True)
        with open(args.json_out, "w") as f:
            json.dump(out, f, indent=2)
        print("json -> {}".format(args.json_out))
    print("SUMMARY " + json.dumps(out), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
