#!/usr/bin/env python3
# Code written by Anthropic Claude (Claude Code), direction by Avhi Biswas (2026).
"""iq_nersc.py: the IQ slice's extended-compute tier on NERSC Perlmutter. One file, two roles.

    UE --SigMF (SD5)--> edge iq_server --ack--> UE                       (stored at the edge; ack at once)
                           |  forward the pair (this file, Forwarder)
                           v
        workstation 0.0.0.0:9530 --ssh -L--> Perlmutter node :9531  (this file, Worker, in iq_nersc_job.slurm)
                           |  store the pair on $PSCRATCH, compute the signal report (signal_report.py)
                           v
        edge iq_server <--report-- ; edge saves it beside its copy and sends it down the slice (IQR1) to the UE

  * Worker (on NERSC):   python iq_nersc.py serve --port 9531 --root <NERSC_PROJECT_DIR>/iq_slice
  * Forwarder (at the edge, imported by server/iq_server.py): NERSC_CONNECTIONS connections, each one recording
    at a time, so reports come back in about one round trip (~60 ms) plus the upload of the pair.
  * If NERSC cannot be reached, or its queue is full, and REPORT_FALLBACK_EDGE is set, the edge computes the
    report itself. Every report says where it was computed ("computed_at": "nersc" or "edge", and "nersc_error").
  * Ping:                python iq_nersc.py ping --host 127.0.0.1 --port 9530

Protocol, one TCP connection, request then reply:
  request  IQN1 | meta_len u32 | data_len u64 | crc32(data) u32 | meta JSON | data
           meta = {"base": "iq_<inst>_<idx>", "day": "YYYYMMDD", "sigmf_meta": "<.sigmf-meta text>"}
  reply    IQM1 | len u32 | report JSON          (or {"error": "..."})
  ping     IQP1 | 0 u32       ->  IQP1 | len u32 | {"ok": true, "node", "job", "root", "stored"}

Standard library on the edge side; the worker also needs numpy (NERSC's python module has it).
"""
import argparse
import collections
import json
import os
import queue
import socket
import socketserver
import struct
import sys
import threading
import time
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
IQ = os.path.dirname(HERE)
for _d in (IQ, HERE, os.path.join(IQ, "tools")):
    if os.path.isdir(_d) and _d not in sys.path:
        sys.path.insert(0, _d)

import config_iq as C          # noqa: E402

MAX_META = 4 << 20
MAX_DATA = 64 << 20
REPORT_EXT = ".report.json"


def _recv_exact(sock, n):
    chunks = []
    while n:
        b = sock.recv(min(n, 1 << 20))
        if not b:
            raise ConnectionError("connection closed")
        chunks.append(b)
        n -= len(b)
    return b"".join(chunks)


def encode_request(base, day, sigmf_text, data):
    mj = json.dumps({"base": base, "day": day, "sigmf_meta": sigmf_text}, separators=(",", ":")).encode()
    return b"IQN1" + struct.pack("<IQI", len(mj), len(data), zlib.crc32(data) & 0xFFFFFFFF) + mj + data


def read_json_msg(sock, magic):
    m = _recv_exact(sock, 4)
    if m != magic:
        raise ValueError("expected %r, got %r" % (magic, m))
    (n,) = struct.unpack("<I", _recv_exact(sock, 4))
    if n > MAX_META:
        raise ValueError("reply too long")
    return json.loads(_recv_exact(sock, n).decode())


def parse_url(url):
    """tcp://HOST:PORT -> (host, port)."""
    hp = url.split("://", 1)[-1]
    host, port = hp.rsplit(":", 1)
    return host, int(port)


# ===================================================================================== edge side
class Forwarder(object):
    """Sends written recordings to the NERSC worker and hands each report to its callback.

    submit() never blocks the IQ path: a full queue, or no NERSC, means the fallback (an edge-computed report,
    if REPORT_FALLBACK_EDGE) or no report. Callbacks run in the forwarder's threads."""

    def __init__(self, url=C.NERSC_BACKEND, connections=C.NERSC_CONNECTIONS, timeout=C.NERSC_TIMEOUT_S,
                 queue_max=C.NERSC_QUEUE_MAX, fallback=None, log=print):
        self.host, self.port = parse_url(url)
        self.timeout = timeout
        self.fallback = fallback                       # fallback(item, reason) -> report dict or None
        self.log = log
        self.q = queue.Queue(maxsize=queue_max)
        self.c = collections.Counter()
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.down_until = 0.0                          # after a failed connect, go straight to the fallback a while
        self.threads = [threading.Thread(target=self._run, args=(k,), daemon=True) for k in range(connections)]
        for t in self.threads:
            t.start()

    def count(self, key, n=1):
        with self.lock:
            self.c[key] += n

    def submit(self, base, day, sigmf_text, data, done):
        """done(report_dict) is called once, with the NERSC report or the fallback's (or never, if neither)."""
        item = {"base": base, "day": day, "sigmf_meta": sigmf_text, "data": data, "done": done, "t0": time.monotonic()}
        try:
            self.q.put_nowait(item)
        except queue.Full:
            self.count("queue_full")
            self._fall_back(item, "NERSC queue full (%d)" % self.q.maxsize)

    def _fall_back(self, item, reason):
        self.count("fallback")
        rep = self.fallback(item, reason) if self.fallback else None
        if rep is not None:
            item["done"](rep)

    def _connect(self):
        s = socket.create_connection((self.host, self.port), timeout=self.timeout)
        s.settimeout(self.timeout)
        return s

    def _run(self, k):
        sock = None
        while not self.stop.is_set():
            try:
                item = self.q.get(timeout=0.5)
            except queue.Empty:
                continue
            if sock is None and time.monotonic() < self.down_until:
                self._fall_back(item, "NERSC unreachable (retry in %.0f s)" % (self.down_until - time.monotonic()))
                continue
            try:
                if sock is None:
                    sock = self._connect()
                    self.count("connects")
                    self.log("NERSC link %d connected to %s:%d" % (k, self.host, self.port))
                sock.sendall(encode_request(item["base"], item["day"], item["sigmf_meta"], item["data"]))
                rep = read_json_msg(sock, b"IQM1")
                if "error" in rep:
                    self.count("nersc_errors")
                    self._fall_back(item, "NERSC: %s" % rep["error"])
                    continue
                rep["computed_at"] = "nersc"
                rep["nersc_rtt_ms"] = round((time.monotonic() - item["t0"]) * 1e3, 1)
                self.count("reports")
                item["done"](rep)
            except (OSError, ValueError, ConnectionError) as e:
                self.count("link_errors")
                if sock is not None:
                    self.log("NERSC link %d lost: %s" % (k, e))
                    try:
                        sock.close()
                    except OSError:
                        pass
                sock = None
                self.down_until = time.monotonic() + C.NERSC_RETRY_S
                self._fall_back(item, "NERSC link: %s" % e)

    def close(self):
        self.stop.set()

    def summary(self):
        with self.lock:
            return dict(self.c)


# ===================================================================================== NERSC side
class Worker(object):
    """Stores each pair under <root>/sigmf/YYYYMMDD/ and returns its signal report. Oldest files go first above
    max_bytes. Runs on a Perlmutter node inside iq_nersc_job.slurm."""

    def __init__(self, root, max_bytes=C.NERSC_MAX_BYTES):
        import signal_report                       # numpy: only the worker needs it
        self.SR = signal_report
        self.root = os.path.join(os.path.expandvars(root), "sigmf")
        self.max_bytes = max_bytes
        self.lock = threading.Lock()
        self.files = collections.deque()           # (path, size), oldest first
        self.total = 0
        self.stored = 0
        os.makedirs(self.root, exist_ok=True)
        found = []
        for day in sorted(os.listdir(self.root)):
            d = os.path.join(self.root, day)
            for name in os.listdir(d) if os.path.isdir(d) else []:
                p = os.path.join(d, name)
                if name.endswith(".tmp"):
                    os.remove(p)
                    continue
                found.append((os.path.getmtime(p), p, os.path.getsize(p)))
        for _mt, p, sz in sorted(found):
            self.files.append((p, sz))
            self.total += sz

    def _write(self, path, data):
        tmp = path + ".tmp"
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
        self.files.append((path, len(data)))
        self.total += len(data)

    def handle(self, meta, data):
        t0 = time.monotonic()
        base, day, text = str(meta["base"]), str(meta["day"]), meta["sigmf_meta"]
        if not base.startswith("iq_") or "/" in base or not day.isdigit():
            raise ValueError("bad name %r/%r" % (day, base))
        sig = json.loads(text)
        rep = self.SR.report(sig, data)
        rep["nersc_node"] = socket.gethostname()
        rep["nersc_job"] = os.environ.get("SLURM_JOB_ID")
        rep["nersc_compute_ms"] = round((time.monotonic() - t0) * 1e3, 2)
        with self.lock:
            d = os.path.join(self.root, day)
            os.makedirs(d, exist_ok=True)
            p = os.path.join(d, base)
            self._write(p + ".sigmf-data", data)                  # data, then meta: a meta means the pair is complete
            self._write(p + ".sigmf-meta", text.encode())
            self._write(p + REPORT_EXT, json.dumps(rep, indent=1, allow_nan=False).encode())
            self.stored += 1
            while self.total > self.max_bytes and self.files:
                old, sz = self.files.popleft()
                try:
                    os.remove(old)
                except OSError:
                    pass
                self.total -= sz
        return rep

    def serve(self, port):
        worker = self

        class H(socketserver.BaseRequestHandler):
            def handle(self):
                s = self.request
                s.settimeout(600)
                try:
                    while True:
                        magic = _recv_exact(s, 4)
                        if magic == b"IQP1":
                            _recv_exact(s, 4)
                            j = json.dumps({"ok": True, "node": socket.gethostname(),
                                            "job": os.environ.get("SLURM_JOB_ID"), "root": worker.root,
                                            "stored": worker.stored}).encode()
                            s.sendall(b"IQP1" + struct.pack("<I", len(j)) + j)
                            continue
                        if magic != b"IQN1":
                            return
                        ml, dl, crc = struct.unpack("<IQI", _recv_exact(s, 16))
                        if ml > MAX_META or dl > MAX_DATA:
                            return
                        meta = json.loads(_recv_exact(s, ml).decode())
                        data = _recv_exact(s, dl)
                        try:
                            if zlib.crc32(data) & 0xFFFFFFFF != crc:
                                raise ValueError("CRC error")
                            rep = worker.handle(meta, data)
                        except Exception as e:                        # a bad recording never kills the worker
                            rep = {"error": repr(e)}
                        j = json.dumps(rep, separators=(",", ":"), allow_nan=False).encode()
                        s.sendall(b"IQM1" + struct.pack("<I", len(j)) + j)
                except (OSError, ConnectionError, ValueError):
                    return

        class S(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        srv = S(("0.0.0.0", port), H)
        print("IQ NERSC worker LISTENING on %s:%d root=%s (%d files, %.1f GB)"
              % (socket.gethostname(), srv.server_address[1], self.root, len(self.files), self.total / 1e9), flush=True)
        return srv


def ping(host, port, timeout=5.0):
    s = socket.create_connection((host, port), timeout=timeout)
    try:
        s.sendall(b"IQP1" + struct.pack("<I", 0))
        return read_json_msg(s, b"IQP1")
    finally:
        s.close()


def main(argv=None):
    ap = argparse.ArgumentParser(description="IQ slice NERSC tier: worker (serve) or link check (ping)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("serve")
    a.add_argument("--port", type=int, default=C.NERSC_REMOTE_PORT)
    a.add_argument("--root", default=C.NERSC_ROOT)
    b = sub.add_parser("ping")
    b.add_argument("--host", default="127.0.0.1")
    b.add_argument("--port", type=int, default=parse_url(C.NERSC_BACKEND)[1])
    args = ap.parse_args(argv)
    if args.cmd == "ping":
        print(json.dumps(ping(args.host, args.port)))
        return 0
    srv = Worker(args.root).serve(args.port)
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
