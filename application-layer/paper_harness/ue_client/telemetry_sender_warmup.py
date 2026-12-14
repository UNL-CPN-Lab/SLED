"""
UDP telemetry sender — runs ON THE UE machine (Python 3.6.9 compatible).

Sends fixed-size UDP packets at a steady interval to the telemetry echo server
at CORE_PUBLIC_IP:9000 (site.env; exported by the harness), measures per-packet RTT, and writes a per-packet CSV
plus a summary line. Packets that don't come back within the recv timeout are
counted as lost.

Wire format matches telemetry/server.py:
    bytes [0:8]   = sequence (big-endian uint64)
    bytes [8:16]  = t_send wallclock ns (big-endian uint64)
    bytes [16:24] = on response: server t_recv ns
    bytes [16:N] / [24:N] = padding to reach --size

Usage (inside the UE container):
    python3 /telemetry_sender.py --duration 30 --interval-ms 20 --size 200 \\
        --csv /tmp/telemetry_<tag>.csv

The sender uses a background recv thread so send cadence isn't perturbed by
RTT — important when the link is queueing under load.
"""

import argparse
import os
import socket
import struct
import sys
import threading
import time
from collections import deque


DEFAULT_SERVER = (os.environ.get("CORE_PUBLIC_IP", "127.0.0.1"), 9000)   # site.env CORE_PUBLIC_IP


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


class Sender:
    def __init__(self, host, port, size, recv_timeout):
        self.host = host
        self.port = port
        self.size = max(size, 24)
        self.padding = b"\x00" * (self.size - 24)
        self.recv_timeout = recv_timeout

        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.settimeout(0.05)
        self.sock.connect((host, port))

        self.send_times = {}  # seq -> t_send_ns
        self.results = {}     # seq -> (t_send_ns, t_recv_ns, t_server_ns, size_back)
        self.lock = threading.Lock()
        self.stop_evt = threading.Event()
        self.rx_thread = threading.Thread(target=self._rx_loop, daemon=True)
        self.rx_thread.start()

    def _rx_loop(self):
        while not self.stop_evt.is_set():
            try:
                data, _ = self.sock.recvfrom(8192)
            except socket.timeout:
                continue
            except OSError:
                return
            t_local_recv = now_ns()
            if len(data) < 16:
                continue
            if len(data) >= 24:
                seq, t_send_ns, t_server_ns = struct.unpack(">QQQ", data[:24])
            else:
                seq, t_send_ns = struct.unpack(">QQ", data[:16])
                t_server_ns = 0
            with self.lock:
                self.results[seq] = (t_send_ns, t_local_recv, t_server_ns, len(data))

    def send(self, seq):
        t_send_ns = now_ns()
        pkt = struct.pack(">QQ", seq, t_send_ns) + (b"\x00" * 8) + self.padding
        with self.lock:
            self.send_times[seq] = t_send_ns
        try:
            self.sock.send(pkt)
        except OSError as e:
            return None, e
        return t_send_ns, None

    def close(self):
        self.stop_evt.set()
        try:
            self.sock.close()
        except OSError:
            pass
        self.rx_thread.join(timeout=1.0)


def run(host, port, duration, interval_ms, size, recv_timeout, csv_path, tag,
        warmup=0):
    s = Sender(host, port, size, recv_timeout)
    interval_s = interval_ms / 1000.0
    print("[{}] -> {}:{}  size={}B interval={}ms duration={}s warmup={}".format(
        tag, host, port, s.size, interval_ms, duration, warmup), flush=True)

    # Warmup: send throwaway packets to wake the bearer out of idle and let the
    # link stabilize BEFORE the measured run, so the cold-start transient
    # (RACH + Service Request + first UL grants) is excluded from the metrics.
    # Warmup uses a high seq range so any late warmup echoes never collide with
    # the measured packets (0..n_sent). Results are reset after warmup.
    if warmup > 0:
        wbase = 1_000_000
        wnext = time.time()
        for i in range(warmup):
            sleep_for = wnext - time.time()
            if sleep_for > 0:
                time.sleep(sleep_for)
            s.send(wbase + i)
            wnext += interval_s
        time.sleep(0.2)  # brief settle
        with s.lock:
            s.send_times.clear()
            s.results.clear()
        print("[{}] warmup done ({} pkts), starting measured run".format(
            tag, warmup), flush=True)

    t_run_start = time.time()
    next_send = t_run_start
    seq = 0
    n_send_err = 0
    while time.time() - t_run_start < duration:
        sleep_for = next_send - time.time()
        if sleep_for > 0:
            time.sleep(sleep_for)
        _, err = s.send(seq)
        if err is not None:
            n_send_err += 1
        seq += 1
        next_send += interval_s

    n_sent = seq
    # Drain late arrivals
    drain_deadline = time.time() + recv_timeout
    while time.time() < drain_deadline:
        with s.lock:
            done = len(s.results) >= n_sent
        if done:
            break
        time.sleep(0.02)

    rtts_ns = []
    rows = []
    with s.lock:
        for i in range(n_sent):
            t_send_ns = s.send_times.get(i, 0)
            entry = s.results.get(i)
            if entry is None:
                rows.append((i, t_send_ns, 0, 0, 0, 1))
            else:
                _, t_local_recv, t_server_ns, size_back = entry
                rtt = t_local_recv - t_send_ns
                rtts_ns.append(rtt)
                rows.append((i, t_send_ns, t_local_recv, t_server_ns, size_back, 0))
    s.close()

    n_recv = len(rtts_ns)
    n_lost = n_sent - n_recv
    loss_pct = n_lost / n_sent * 100 if n_sent else 0
    rtts_ms = sorted(r / 1e6 for r in rtts_ns)

    summary = {
        "tag": tag,
        "host": host, "port": port,
        "duration_s": round(time.time() - t_run_start, 3),
        "interval_ms": interval_ms,
        "size_B": s.size,
        "sent": n_sent,
        "recv": n_recv,
        "lost": n_lost,
        "send_err": n_send_err,
        "loss_pct": round(loss_pct, 3),
        "rtt_ms": {
            "min": round(rtts_ms[0], 3) if rtts_ms else 0,
            "p50": round(percentile(rtts_ms, 0.5), 3),
            "p95": round(percentile(rtts_ms, 0.95), 3),
            "p99": round(percentile(rtts_ms, 0.99), 3),
            "max": round(rtts_ms[-1], 3) if rtts_ms else 0,
            "mean": round(sum(rtts_ms) / len(rtts_ms), 3) if rtts_ms else 0,
        },
    }

    print("[{}] sent={} recv={} lost={} ({:.2f}%) rtt_ms p50={} p95={} p99={} max={}".format(
        tag, n_sent, n_recv, n_lost, loss_pct,
        summary["rtt_ms"]["p50"], summary["rtt_ms"]["p95"],
        summary["rtt_ms"]["p99"], summary["rtt_ms"]["max"]), flush=True)

    if csv_path:
        os.makedirs(os.path.dirname(csv_path) or ".", exist_ok=True)
        with open(csv_path, "w") as f:
            f.write("seq,t_send_ns,t_local_recv_ns,t_server_recv_ns,size_back,lost\n")
            for row in rows:
                f.write(",".join(str(x) for x in row) + "\n")
        print("[{}] csv -> {}".format(tag, csv_path), flush=True)

    return summary


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default=DEFAULT_SERVER[0])
    ap.add_argument("--port", type=int, default=DEFAULT_SERVER[1])
    ap.add_argument("--duration", type=float, default=30.0, help="seconds")
    ap.add_argument("--interval-ms", type=float, default=20.0)
    ap.add_argument("--size", type=int, default=200)
    ap.add_argument("--recv-timeout", type=float, default=2.0,
                    help="how long to drain late arrivals after send ends (s)")
    ap.add_argument("--warmup", type=int, default=0,
                    help="throwaway packets sent first to wake/stabilize the "
                         "bearer before the measured run (excludes cold-start)")
    ap.add_argument("--csv", default="",
                    help="per-packet csv output; empty = no csv")
    ap.add_argument("--tag", default="telemetry")
    args = ap.parse_args()

    summary = run(args.host, args.port, args.duration, args.interval_ms,
                  args.size, args.recv_timeout, args.csv, args.tag,
                  warmup=args.warmup)
    # Final line as JSON for orchestrator parsing
    import json
    print("SUMMARY " + json.dumps(summary), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
