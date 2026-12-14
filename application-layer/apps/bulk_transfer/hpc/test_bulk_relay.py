# Code written by Anthropic Claude, direction by Avhi Biswas (2026).
"""test_bulk_relay.py — the Bulk Transfer relay on loopback, with no HPC site and no radio.

1. Bytes: a plain TCP sink stands in for the HPC node. 64 MiB go through bulk_relay.py one way and 8 MiB come back;
   both must arrive whole, and the relay's log must name the connection and its byte counts.
2. iperf3 (only if an image with iperf3 and python3 is named in BULK_TEST_IMAGE, for example the open5gs core image):
   ../server.py with BULK_SERVER_TIER "hcc" runs against a stand-in core container, as on the rig: it copies the
   relay into the container and starts it on IPERF_PORT. iperf3 -s in a second container stands in for the node.
   An iperf3 client then runs uplink and downlink (-R) through the relay and must report bytes and no error.

    python3 apps/bulk_transfer/hpc/test_bulk_relay.py
    BULK_TEST_IMAGE=<image with iperf3 + python3> python3 apps/bulk_transfer/hpc/test_bulk_relay.py
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))        # app_layer/
RELAY = os.path.join(HERE, "bulk_relay.py")
UP, DOWN = 64 << 20, 8 << 20


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def check(ok, what, failures):
    print("  {}  {}".format("ok  " if ok else "FAIL", what))
    if not ok:
        failures.append(what)


def wait_port(port, seconds=10):
    end = time.time() + seconds
    while time.time() < end:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
            return True
        except OSError:
            time.sleep(0.2)
    return False


def byte_test(tmp, failures):
    print("bytes through the relay")
    node_port, relay_port = free_port(), free_port()
    got = {}
    listener = socket.socket()
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", node_port))
    listener.listen(1)

    def node():
        conn, _ = listener.accept()
        total = 0
        while True:
            data = conn.recv(1 << 20)
            if not data:
                break
            total += len(data)
        got["up"] = total
        conn.sendall(b"\x5a" * DOWN)
        conn.close()
    threading.Thread(target=node, daemon=True).start()
    log = os.path.join(tmp, "relay.log")
    relay = subprocess.Popen([sys.executable, RELAY, "--listen-port", str(relay_port),
                              "--to", "127.0.0.1:{}".format(node_port), "--log", log])
    try:
        # wait for the relay's own log line: a test connection would itself be relayed and use up the node's accept
        end = time.time() + 10
        while time.time() < end and not (os.path.exists(log) and "relay listening" in open(log).read()):
            time.sleep(0.1)
        check("relay listening" in open(log).read(), "relay listens on {}".format(relay_port), failures)
        sock = socket.create_connection(("127.0.0.1", relay_port))
        block = b"\xa5" * (1 << 20)
        for _ in range(UP >> 20):
            sock.sendall(block)
        sock.shutdown(socket.SHUT_WR)
        back = 0
        while True:
            data = sock.recv(1 << 20)
            if not data:
                break
            back += len(data)
        sock.close()
        time.sleep(0.5)
        check(got.get("up") == UP, "the node received {} of {} B".format(got.get("up"), UP), failures)
        check(back == DOWN, "{} of {} B came back".format(back, DOWN), failures)
        text = open(log).read()
        check("{} B to the node".format(UP) in text and "{} B back".format(DOWN) in text,
              "relay log has the connection and its byte counts", failures)
    finally:
        relay.kill()
        listener.close()


def iperf_test(tmp, image, failures):
    print("iperf3 through ../server.py and the relay (image {})".format(image))
    node_port, iperf_port = free_port(), free_port()
    core, node = "bulk-relay-selftest-core", "bulk-relay-selftest-node"
    tree = os.path.join(tmp, "app_layer")
    shutil.copytree(ROOT, tree, ignore=shutil.ignore_patterns("__pycache__", "data", "data_640", "results", "runs"))
    with open(os.path.join(tree, "config.py"), "a") as handle:
        handle.write("\n# --- selftest overrides ---\nCORE_CONTAINER = {!r}\nIPERF_PORT = {}\nIPERF_SERVER_PORTS = [{}]\n"
                     "BULK_SERVER_TIER = 'hcc'\nHPC_SINKS = {{'bulk_transfer': {{'hcc': 'tcp://127.0.0.1:{}'}}}}\n"
                     .format(core, iperf_port, iperf_port, node_port))
    docker = ["docker", "run", "-d", "--rm", "--network", "host", "--entrypoint", "sh"]
    try:
        subprocess.run(docker + ["--name", node, image, "-c", "iperf3 -s -p {}".format(node_port)],
                       check=True, capture_output=True)
        subprocess.run(docker + ["--name", core, image, "-c", "sleep 600"], check=True, capture_output=True)
        check(wait_port(node_port), "stand-in node: iperf3 -s on {}".format(node_port), failures)
        start = subprocess.run([sys.executable, "apps/bulk_transfer/server.py"], cwd=tree, capture_output=True,
                               text=True, timeout=60)
        check(start.returncode == 0 and "relay listening" in start.stdout,
              "server.py started the relay in the core container: " + (start.stdout + start.stderr).strip()
              .splitlines()[-1], failures)
        for reverse in (False, True):
            cmd = ["docker", "exec", core, "iperf3", "-c", "127.0.0.1", "-p", str(iperf_port), "-t", "3", "-J"]
            report = json.loads(subprocess.run(cmd + (["-R"] if reverse else []), capture_output=True, text=True,
                                               timeout=60).stdout or "{}")
            received = ((report.get("end") or {}).get("sum_received") or {})
            check(not report.get("error") and received.get("bytes", 0) > 0,
                  "iperf3 {} through the relay: {:.0f} Mbit/s, error {}".format(
                      "downlink (-R)" if reverse else "uplink", received.get("bits_per_second", 0) / 1e6,
                      report.get("error")), failures)
        log = subprocess.run(["docker", "exec", core, "cat", "/tmp/relay{}.log".format(iperf_port)],
                             capture_output=True, text=True).stdout
        check(log.count("closed after") >= 4, "relay log in the core container lists the iperf3 connections",
              failures)
    finally:
        subprocess.run(["docker", "rm", "-f", core, node], capture_output=True)


def main():
    failures = []
    tmp = tempfile.mkdtemp(prefix="bulk_relay_selftest_")
    try:
        byte_test(tmp, failures)
        image = os.environ.get("BULK_TEST_IMAGE")
        if image:
            iperf_test(tmp, image, failures)
        else:
            print("iperf3 part skipped: set BULK_TEST_IMAGE to an image with iperf3 and python3 (the core image)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("\n{} - {}".format("PASS" if not failures else "FAIL",
                             "Bulk Transfer relay on loopback" if not failures else "; ".join(failures)))
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
