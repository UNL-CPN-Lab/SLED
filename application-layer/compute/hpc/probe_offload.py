"""probe_offload.py — one-image health check / latency probe for the offload path.

Sends N JPEGs through the tunnel to hcc_infer_server.py and prints per-stage
timing (remote decode/infer vs network overhead). Exit 0 only if every request
round-trips ok. Used by tunnel_up.sh; also handy standalone:

  python3 probe_offload.py --host 127.0.0.1 --port 9300 -n 5
  python3 probe_offload.py --image path/to/frame.jpg -n 20   # realistic size
"""
import argparse
import io
import json
import socket
import struct
import sys
import time

REQ = struct.Struct(">IBBI")


def recv_exact(s, n):
    buf = b""
    while len(buf) < n:
        c = s.recv(n - len(buf))
        if not c:
            raise ConnectionError("closed")
        buf += c
    return buf


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=9300)
    ap.add_argument("--image", default="", help="JPEG to send (default: tiny generated)")
    ap.add_argument("-n", type=int, default=3, help="requests to send")
    ap.add_argument("--annotated", action="store_true", help="request annotated JPEG back")
    args = ap.parse_args()

    if args.image:
        blob = open(args.image, "rb").read()
    else:
        try:
            from PIL import Image
            bo = io.BytesIO()
            Image.new("RGB", (64, 64), (0, 128, 0)).save(bo, format="JPEG")
            blob = bo.getvalue()
        except ImportError:
            # minimal valid JPEG (1x1) if PIL is absent
            blob = bytes.fromhex(
                "ffd8ffe000104a46494600010100000100010000ffdb004300ffffffffffffff"
                "ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"
                "ffffffffffffffffffffffffffffffc00011080001000103012200021101031101"
                "ffc4001f0000010501010101010100000000000000000102030405060708090a0b"
                "ffda000c03010002110311003f00f9fd9fffd9")

    s = socket.create_connection((args.host, args.port), timeout=5)
    s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    s.settimeout(15)
    ok = True
    for i in range(1, args.n + 1):
        t0 = time.time()
        s.sendall(REQ.pack(i, 1 if args.annotated else 0, 80, len(blob)) + blob)
        rid, jlen = struct.unpack(">II", recv_exact(s, 8))
        meta = json.loads(recv_exact(s, jlen).decode())
        (alen,) = struct.unpack(">I", recv_exact(s, 4))
        if alen:
            recv_exact(s, alen)
        wall = (time.time() - t0) * 1e3
        net = wall - meta.get("total_ms", 0)
        print("probe {}: wall={:.1f}ms net={:.1f}ms remote(decode={} infer={} total={}) "
              "dets={} dev={} host={}".format(
                  i, wall, net, meta.get("decode_ms"), meta.get("infer_ms"),
                  meta.get("total_ms"), meta.get("n_dets"),
                  meta.get("device"), meta.get("host")))
        ok = ok and bool(meta.get("ok")) and rid == i
    s.close()
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
