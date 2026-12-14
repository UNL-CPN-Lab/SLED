#!/usr/bin/env python3
# Code written by Anthropic Claude, direction by Avhi Biswas (2026).
"""lidar_sink.py: the LiDAR Transfer app's datacenter end on an HPC node (HCC or NERSC). One file, two roles.

    UE --UDP scans (SD4)--> core: ../server.py rebuilds each scan, logs it, echoes it to the UE (unchanged)
                               |  hands each rebuilt scan to the Forwarder (this file), which never blocks the radio side
                               v
        docker host 0.0.0.0:<tunnel port> --ssh -L--> HPC node :<node port>   (this file, serve, in lidar_sink_job.slurm)
                               |  the node stores the scan and acknowledges it with its own timings
                               v
        Forwarder: one CSV line per acknowledged scan (LIDAR_SINK_LOG) and a "sink" block in the server's SUMMARY

  * Node:   python3 lidar_sink.py serve --port 9325 --store <dir|none>
  * Core:   imported by ../server.py when LIDAR_SERVER_TIER is "hcc" or "nersc" (config.py)
  * Check:  python3 lidar_sink.py ping --host 127.0.0.1 --port 9322     (through the tunnel, from the docker host)

Wire format (big-endian, one request and one reply per scan, on one persistent TCP connection):
    request : [u32 payload_id][u32 length][scan bytes]
    reply   : [u32 payload_id][u32 json_length][json]
              json = {"ok", "bytes", "store_ms", "total_ms", "host"}; total_ms runs from "request fully received" to
              "reply handed to the kernel", on the node's clock, so network time = the Forwarder's wall time - total_ms
              (no clock sync needed). payload_id 0xFFFFFFFF with length 0 is a ping and is not stored.

The echo to the UE does not wait for the node: the radio-side numbers stay the same as on the "edge" tier, and the
datacenter leg is measured on its own. If the node cannot be reached, scans are counted as failed, loudly, and the
Forwarder tries again every RETRY_S seconds; nothing is ever stored in its place.

Standard library only. The node side also runs on Python 3.6 (the system python3 of some HPC login images).
"""
import argparse
import json
import os
import queue
import socket
import struct
import sys
import threading
import time

REQUEST = struct.Struct(">II")       # payload_id, length
REPLY = struct.Struct(">II")         # payload_id, json_length
PING_ID = 0xFFFFFFFF
MAX_SCAN = 64 << 20                  # refuse anything larger: a corrupt length must not allocate gigabytes
RETRY_S = 5.0                        # after a failed connection, count scans as failed this long before retrying
TIMEOUT_S = 10.0


def recv_exact(sock, n):
    chunks, got = [], 0
    while got < n:
        chunk = sock.recv(min(n - got, 1 << 20))
        if not chunk:
            raise ConnectionError("peer closed the connection")
        chunks.append(chunk)
        got += len(chunk)
    return b"".join(chunks)


def connect(host, port, timeout=TIMEOUT_S):
    sock = socket.create_connection((host, port), timeout=timeout)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    return sock


def exchange(sock, payload_id, blob):
    """Send one scan, wait for its reply. Returns the reply's json as a dict."""
    sock.sendall(REQUEST.pack(payload_id, len(blob)) + blob)
    rid, length = REPLY.unpack(recv_exact(sock, REPLY.size))
    reply = json.loads(recv_exact(sock, length).decode())
    if rid != payload_id:
        raise ConnectionError("reply for payload {} while waiting for {}".format(rid, payload_id))
    return reply


# ---------------------------------------------------------------- core side
class Forwarder:
    """Sends rebuilt scans to the node from its own thread. submit() never blocks: the UDP receive loop calls it."""

    def __init__(self, host, port, log_path, queue_max):
        self.host, self.port = host, port
        self.jobs = queue.Queue(maxsize=queue_max)
        self.lock = threading.Lock()
        self.stats = self._fresh()
        directory = os.path.dirname(log_path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        self.log = open(log_path, "a", buffering=1)
        self.log.write("# lidar sink tcp://{}:{} start ts={}\n".format(host, port, time.strftime("%Y-%m-%dT%H:%M:%S")))
        self.log.write("t_ack_ns,payload_id,bytes,queue_ms,wall_ms,node_total_ms,net_ms\n")
        self.sock, self.down_until = None, 0.0
        try:                                             # say at start whether the node answers, not at the first scan
            self.sock = connect(host, port, timeout=3.0)
            exchange(self.sock, PING_ID, b"")
            print("lidar sink: tcp://{}:{} answers".format(host, port), flush=True)
        except (OSError, ValueError) as error:
            self._close()
            print("lidar sink: tcp://{}:{} does NOT answer ({}); scans will be counted as sink failures until it "
                  "does. Bring it up with apps/lidar/hpc/lidar_hpc_up.sh".format(host, port, error), flush=True)
        threading.Thread(target=self._run, name="lidar-sink", daemon=True).start()

    @staticmethod
    def _fresh():
        return {"submitted": 0, "acknowledged": 0, "failed": 0, "dropped": 0, "bytes_acknowledged": 0,
                "wall_ms": [], "net_ms": []}

    def submit(self, payload_id, blob):
        with self.lock:
            self.stats["submitted"] += 1
        try:
            self.jobs.put_nowait((payload_id, blob, time.time()))
        except queue.Full:
            with self.lock:
                self.stats["dropped"] += 1

    def summary(self):
        """The counters since the last call (one run), for the server's SUMMARY. Resets them."""
        with self.lock:
            stats, self.stats = self.stats, self._fresh()

        def pct(values, q):
            if not values:
                return None
            values = sorted(values)
            return round(values[min(len(values) - 1, int(q * len(values)))], 3)
        return {"url": "tcp://{}:{}".format(self.host, self.port), "submitted": stats["submitted"],
                "acknowledged": stats["acknowledged"], "failed": stats["failed"], "dropped": stats["dropped"],
                "waiting": self.jobs.qsize(), "bytes_acknowledged": stats["bytes_acknowledged"],
                "wall_ms_p50": pct(stats["wall_ms"], 0.50), "wall_ms_p95": pct(stats["wall_ms"], 0.95),
                "net_ms_p50": pct(stats["net_ms"], 0.50), "net_ms_p95": pct(stats["net_ms"], 0.95)}

    def _close(self):
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None

    def _fail(self, error):
        with self.lock:
            self.stats["failed"] += 1
        if self.sock is not None or self.down_until == 0.0:
            print("lidar sink: tcp://{}:{} failed ({}); retrying every {:.0f} s".format(
                self.host, self.port, error, RETRY_S), flush=True)
        self._close()
        self.down_until = time.time() + RETRY_S

    def _run(self):
        while True:
            payload_id, blob, t_queued = self.jobs.get()
            if self.sock is None:
                if time.time() < self.down_until:
                    with self.lock:
                        self.stats["failed"] += 1
                    continue
                try:
                    self.sock = connect(self.host, self.port)
                    print("lidar sink: tcp://{}:{} connected".format(self.host, self.port), flush=True)
                except OSError as error:
                    self._fail(error)
                    continue
            t_send = time.time()
            try:
                reply = exchange(self.sock, payload_id, blob)
            except (OSError, ValueError) as error:
                self._fail(error)
                continue
            t_ack = time.time()
            wall_ms = (t_ack - t_send) * 1e3
            node_ms = float(reply.get("total_ms") or 0.0)
            if not reply.get("ok"):
                self._fail("the node refused payload {}: {}".format(payload_id, reply.get("error")))
                continue
            with self.lock:
                self.stats["acknowledged"] += 1
                self.stats["bytes_acknowledged"] += len(blob)
                self.stats["wall_ms"].append(wall_ms)
                self.stats["net_ms"].append(wall_ms - node_ms)
            self.log.write("{},{},{},{:.3f},{:.3f},{:.3f},{:.3f}\n".format(
                int(t_ack * 1e9), payload_id, len(blob), (t_send - t_queued) * 1e3, wall_ms, node_ms,
                wall_ms - node_ms))


# ---------------------------------------------------------------- node side
def serve(port, store):
    host = socket.gethostname()
    if store != "none":
        os.makedirs(store, exist_ok=True)
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("0.0.0.0", port))
    listener.listen(8)
    print("lidar sink on {}:{}, storing in {}".format(host, port, store), flush=True)
    counter = [0]

    def handle(conn, peer, number):
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        data = index = None
        if store != "none":
            stem = os.path.join(store, "{}_{}_conn{}".format(os.environ.get("SLURM_JOB_ID", "nojob"),
                                                              time.strftime("%Y%m%d-%H%M%S"), number))
            data = open(stem + ".bin", "ab")
            index = open(stem + ".csv", "a", buffering=1)
            index.write("t_received,payload_id,bytes,offset\n")
        scans = 0
        print("connection {} from {}".format(number, peer), flush=True)
        try:
            while True:
                payload_id, length = REQUEST.unpack(recv_exact(conn, REQUEST.size))
                if length > MAX_SCAN:
                    raise ConnectionError("length {} is over the {} B limit".format(length, MAX_SCAN))
                blob = recv_exact(conn, length) if length else b""
                t0 = time.time()
                store_ms = 0.0
                if payload_id != PING_ID and data is not None:
                    offset = data.tell()
                    data.write(blob)
                    data.flush()
                    index.write("{:.6f},{},{},{}\n".format(t0, payload_id, length, offset))
                    store_ms = (time.time() - t0) * 1e3
                if payload_id != PING_ID:
                    scans += 1
                body = json.dumps({"ok": True, "bytes": length, "store_ms": round(store_ms, 3),
                                   "total_ms": round((time.time() - t0) * 1e3, 3), "host": host}).encode()
                conn.sendall(REPLY.pack(payload_id, len(body)) + body)
        except (OSError, ValueError) as error:
            print("connection {} closed after {} scans ({})".format(number, scans, error), flush=True)
        finally:
            for handle_ in (data, index):
                if handle_ is not None:
                    handle_.close()
            conn.close()

    while True:
        conn, peer = listener.accept()
        counter[0] += 1
        threading.Thread(target=handle, args=(conn, peer, counter[0]), daemon=True).start()


def ping(host, port):
    try:
        sock = connect(host, port, timeout=5.0)
        t0 = time.time()
        reply = exchange(sock, PING_ID, b"")
        sock.close()
    except (OSError, ValueError) as error:
        print("no answer from tcp://{}:{} ({})".format(host, port, error))
        return 1
    print("lidar sink on {} answers through tcp://{}:{} in {:.1f} ms".format(
        reply.get("host"), host, port, (time.time() - t0) * 1e3))
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="role")
    s = sub.add_parser("serve", help="run the sink on the HPC node")
    s.add_argument("--port", type=int, required=True)
    s.add_argument("--store", default="none", help="folder for the scans, or none to only acknowledge them")
    p = sub.add_parser("ping", help="check that a sink answers")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    if args.role == "serve":
        return serve(args.port, args.store)
    if args.role == "ping":
        return ping(args.host, args.port)
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
