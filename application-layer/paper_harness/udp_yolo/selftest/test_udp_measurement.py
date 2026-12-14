"""Selftest for the udp_yolo measurement path (loopback, no GPU, no RAN).

Validates that the server's chunk-level accounting is exact and that the p^N
loss->frame prediction is computed correctly, using stub ultralytics/PIL
modules (see ./stub) so it runs anywhere in seconds.

Phase A — crafted datagrams with a KNOWN loss/dup/malformed pattern; assert
every counter in the server's idle-triggered SUMMARY JSON, including the
composite (src_ip, src_port, image_id) image identity.
Phase B — run the real sender on fake jpgs; assert the run summary shows
perfect delivery and the sender reports correct offered-load totals.

Run:  python3 app_layer/udp_yolo/selftest/test_udp_measurement.py
"""
import json
import os
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.dirname(os.path.dirname(HERE))          # .../app_layer
PORT = int(os.environ.get("UDP_YOLO_SELFTEST_PORT", "9199"))
REQ = struct.Struct(">IIIH")

server_lines = []


def reader(proc):
    for line in proc.stdout:
        server_lines.append(line.rstrip("\n"))


def wait_for(pattern, timeout, start=0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        for i in range(start, len(server_lines)):
            if pattern in server_lines[i]:
                return i
        time.sleep(0.2)
    return -1


def chunk_pkt(iid, idx, total, payload):
    return REQ.pack(iid, idx, total, len(payload)) + payload


def main():
    work = tempfile.mkdtemp(prefix="udp_yolo_selftest_")
    env = dict(os.environ)
    env["PYTHONPATH"] = os.path.join(HERE, "stub")
    env["UDP_IMAGE_TIMEOUT"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    proc = subprocess.Popen(
        [sys.executable, os.path.join(APP, "udp_yolo", "server.py"),
         "--port", str(PORT), "--log", os.path.join(work, "server_test.log"),
         "--stats-every", "1", "--summary-idle", "4"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        universal_newlines=True, env=env, bufsize=1)
    threading.Thread(target=reader, args=(proc,), daemon=True).start()

    try:
        assert wait_for("UDP YOLO listening", 15) >= 0, "server never came up"

        # ---------------- Phase A: crafted pattern ----------------
        s1 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s2 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)  # second src port
        dst = ("127.0.0.1", PORT)
        PAY = b"x" * 100
        TOTAL = 10

        # 10 complete images (iid 1..10)
        for iid in range(1, 11):
            for idx in range(TOTAL):
                s1.sendto(chunk_pkt(iid, idx, TOTAL, PAY), dst)
        # 5 images each missing chunk 9 (iid 11..15) -> will time out
        for iid in range(11, 16):
            for idx in range(TOTAL - 1):
                s1.sendto(chunk_pkt(iid, idx, TOTAL, PAY), dst)
        # 3 late duplicates for already-completed images 1..3
        for iid in (1, 2, 3):
            s1.sendto(chunk_pkt(iid, 0, TOTAL, PAY), dst)
        # 2 duplicates within still-inflight image 11
        s1.sendto(chunk_pkt(11, 0, TOTAL, PAY), dst)
        s1.sendto(chunk_pkt(11, 0, TOTAL, PAY), dst)
        # 3 malformed: short datagram; plen lies; chunk_idx >= total
        s1.sendto(b"short", dst)
        s1.sendto(REQ.pack(99, 0, 10, 500) + b"only20bytes_of_data_", dst)
        s1.sendto(chunk_pkt(98, 10, 10, PAY), dst)
        # same image_id=1 from a DIFFERENT source port -> distinct image
        for idx in range(TOTAL):
            s2.sendto(chunk_pkt(1, idx, TOTAL, PAY), dst)

        i = wait_for("SUMMARY {", 30)
        assert i >= 0, "no run summary emitted"
        m = json.loads(server_lines[i][len("SUMMARY "):])
        n, a, g = m["network"], m["application"], m["gpu"]

        exp = {
            "images_seen": 16, "images_completed": 11, "images_timeout": 5,
            "chunks_expected": 160, "chunks_received_unique": 155,
            "duplicate_chunks": 5, "malformed_chunks": 3,
        }
        got = {
            "images_seen": a["images_seen"], "images_completed": a["images_completed"],
            "images_timeout": a["images_timeout"],
            "chunks_expected": n["chunks_expected"],
            "chunks_received_unique": n["chunks_received_unique"],
            "duplicate_chunks": n["duplicate_chunks"],
            "malformed_chunks": n["malformed_chunks"],
        }
        assert got == exp, "counter mismatch:\n exp {}\n got {}".format(exp, got)
        assert a["images_inflight"] == 0
        assert abs(n["chunk_delivery_ratio"] - 155.0 / 160.0) < 1e-6
        assert abs(n["chunk_loss_pct"] - 100 * (1 - 155.0 / 160.0)) < 1e-3
        assert a["mean_chunks_per_image"] == 10.0
        assert abs(a["predicted_frame_ratio"] - (155.0 / 160.0) ** 10) < 1e-4
        assert abs(a["observed_frame_ratio"] - 11.0 / 16.0) < 1e-6
        assert n["bytes_received"] == 155 * 100
        # datagrams: 100 + 45 + 3 dup-late + 2 dup-inflight + 3 malformed + 10 = 163
        assert n["datagrams_received"] == 163, n["datagrams_received"]
        assert n["kernel_udp_drops"] == 0
        assert n["kernel_udp_drops_source"] in ("SO_RXQ_OVFL", "/proc/net/udp")
        assert g["gpu_inferred_images"] == 11
        assert g["queue_dropped_images"] == 0
        assert g["decode_failures"] == 0
        print("PHASE A OK — crafted-loss counters all correct")

        # ---------------- Phase B: real sender ----------------
        imgs = os.path.join(work, "imgs")
        os.makedirs(imgs, exist_ok=True)
        for k in range(3):
            with open(os.path.join(imgs, "img{}.jpg".format(k)), "wb") as f:
                f.write(os.urandom(20000))
        mark = len(server_lines)
        r = subprocess.run(
            [sys.executable, os.path.join(APP, "ue_client", "udp_yolo_sender.py"),
             imgs, "--host", "127.0.0.1", "--port", str(PORT), "--limit", "3",
             "--resp-timeout", "5", "--tag", "selftest",
             "--json-out", os.path.join(work, "sender.json")],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            universal_newlines=True, timeout=120)
        assert r.returncode == 0, "sender exit {}:\n{}".format(r.returncode, r.stdout[-1500:])
        with open(os.path.join(work, "sender.json")) as f:
            sj = json.load(f)
        tot = sj["offered_totals"]
        assert tot["images_sent"] == 3  # default = single native phase
        i2 = wait_for("SUMMARY {", 30, start=mark)
        assert i2 >= 0, "no second run summary"
        m2 = json.loads(server_lines[i2][len("SUMMARY "):])
        a2, n2 = m2["application"], m2["network"]
        assert a2["images_seen"] == 3 and a2["images_completed"] == 3
        assert n2["chunk_delivery_ratio"] == 1.0
        assert a2["predicted_frame_ratio"] == 1.0 == a2["observed_frame_ratio"]
        # cross-check sender offered vs server received (loopback: lossless)
        assert tot["chunks_sent"] == n2["chunks_received_unique"]
        assert tot["payload_bytes_sent"] == n2["bytes_received"]
        assert tot["send_errors"] == 0
        print("PHASE B OK — sender offered totals + perfect-delivery run agree")

        # ---------------- shutdown summary ----------------
        proc.send_signal(signal.SIGINT)
        proc.wait(timeout=15)
        assert wait_for("LIFETIME {", 5) >= 0, "no lifetime totals on shutdown"
        print("SHUTDOWN OK — lifetime totals emitted")
        print("ALL TESTS PASSED  (workdir: {})".format(work))
    except AssertionError:
        print("---- server tail ----\n" + "\n".join(server_lines[-40:]))
        raise
    finally:
        if proc.poll() is None:
            proc.kill()


if __name__ == "__main__":
    main()
