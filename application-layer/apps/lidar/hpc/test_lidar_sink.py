# Code written by Anthropic Claude, direction by Avhi Biswas (2026).
"""test_lidar_sink.py — LiDAR Transfer with the HPC sink, end to end on loopback (no HPC site, radio or Docker).

Starts lidar_sink.py serve on a free local port in place of the HPC node, points the "hcc" tier at it, and runs the
LiDAR server and client for 4 s. Checks: every scan is rebuilt and echoed exactly as on the "edge" tier; the sink
acknowledged every scan, stored every byte, and the server's log and SUMMARY say so; postprocess_metrics.py still
reads the SUMMARY lines. Then the same with nothing listening on the sink port: the radio side must be unchanged and
every scan counted as a sink failure, loudly. Last, the ping subcommand against a live and a dead port.

    python3 apps/lidar/hpc/test_lidar_sink.py
"""
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))        # app_layer/
SINK = os.path.join(HERE, "lidar_sink.py")
RATE = 8.0
SCAN = 65000


def free_port(kind=socket.SOCK_DGRAM):
    s = socket.socket(socket.AF_INET, kind)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def make_tree(tmp, sink_port):
    tree = os.path.join(tmp, "app_layer")
    shutil.copytree(ROOT, tree, ignore=shutil.ignore_patterns(
        "__pycache__", "selftest", "docker", "data", "data_640", "results", "runs", "server_log*", "models",
        "paper_harness", "rig", "continual_learning", "iq_streaming", "digital_twin"))
    settings = {
        "APPS": ["lidar"], "DURATION_S": 4, "CORE": "127.0.0.1", "LIDAR_TUNNEL": "", "LIDAR_PORT": free_port(),
        "LIDAR_RATE_MBPS": RATE, "LIDAR_POOL_FILES": 20, "LIDAR_PAYLOAD_BYTES": SCAN,
        "LIDAR_SERVER_LOG": os.path.join(tmp, "server_log", "lidar_server.log"),
        "LIDAR_SINK_LOG": os.path.join(tmp, "server_log", "lidar_sink.log"),
        "LIDAR_SERVER_TIER": "hcc", "HPC_SINKS": {"lidar": {"hcc": "tcp://127.0.0.1:{}".format(sink_port)}},
        "OUT_DIR": os.path.join(tmp, "results"), "PAYLOAD_DRAIN_S": 1.0, "PAYLOAD_SUMMARY_IDLE_S": 30,
        "GENERATOR_CORES": sorted(os.sched_getaffinity(0)),
    }
    with open(os.path.join(tree, "config.py"), "a") as handle:
        handle.write("\n# --- selftest overrides ---\n")
        for name, value in settings.items():
            handle.write("{} = {!r}\n".format(name, value))
    return tree


def check(ok, what, failures):
    print("  {}  {}".format("ok  " if ok else "FAIL", what))
    if not ok:
        failures.append(what)


def one_run(tmp, sink_port):
    """Server + client for 4 s. Returns (client SUMMARY, server SUMMARY, server output, results folder)."""
    tree = make_tree(tmp, sink_port)
    subprocess.run([sys.executable, "common/make_pools.py"], cwd=tree, check=True, capture_output=True)
    server = subprocess.Popen([sys.executable, "-u", "apps/lidar/server.py"], cwd=tree,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        time.sleep(1.0)
        subprocess.run([sys.executable, "-u", "apps/lidar/client.py"], cwd=tree, capture_output=True, text=True,
                       timeout=60)
        time.sleep(1.0)                                  # let the forwarder finish the last scans
        server.send_signal(signal.SIGTERM)
        out = server.communicate(timeout=20)[0]
    finally:
        if server.poll() is None:
            server.kill()
    results = os.path.join(tmp, "results")
    with open(os.path.join(results, "rm_lidar.json")) as handle:
        client = json.load(handle)
    srv = [json.loads(l[len("SUMMARY "):]) for l in out.splitlines() if l.startswith("SUMMARY {")]
    with open(os.path.join(results, "lidar_server.txt"), "w") as handle:
        handle.write(out)
    return client, (srv[0] if len(srv) == 1 else {}), out, results, tree


def main():
    failures = []
    tmp = tempfile.mkdtemp(prefix="lidar_sink_selftest_")
    sink = None
    try:
        print("live sink")
        sink_port = free_port(socket.SOCK_STREAM)
        store = os.path.join(tmp, "store")
        sink = subprocess.Popen([sys.executable, "-u", SINK, "serve", "--port", str(sink_port), "--store", store],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        time.sleep(0.5)
        live = os.path.join(tmp, "live")
        client, s, out, results, tree = one_run(live, sink_port)
        sent = client["offered_totals"]["images_sent"]
        k = s.get("sink", {})
        check(sent > 10, "client sent {} scans".format(sent), failures)
        check(s.get("payloads_completed") == sent, "server rebuilt all of them ({} of {})".format(
            s.get("payloads_completed"), sent), failures)
        check(client["downlink"]["annotated_images_recv"] == sent, "every scan echoed back ({} of {})".format(
            client["downlink"]["annotated_images_recv"], sent), failures)
        check(k.get("acknowledged") == sent and k.get("failed") == 0 and k.get("dropped") == 0,
              "the sink acknowledged every scan ({} of {}, failed {}, dropped {})".format(
                  k.get("acknowledged"), sent, k.get("failed"), k.get("dropped")), failures)
        check(k.get("wall_ms_p50") is not None and k.get("net_ms_p50") is not None,
              "SUMMARY has the sink timings (wall p50 {} ms, net p50 {} ms)".format(
                  k.get("wall_ms_p50"), k.get("net_ms_p50")), failures)
        stored = sum(os.path.getsize(os.path.join(store, f)) for f in os.listdir(store) if f.endswith(".bin"))
        check(stored == sent * SCAN, "the node stored every byte ({} B, {} expected)".format(stored, sent * SCAN),
              failures)
        with open(os.path.join(live, "server_log", "lidar_sink.log")) as handle:
            rows = [l for l in handle if l[:1].isdigit()]
        check(len(rows) == sent, "lidar_sink.log has one row per scan ({} of {})".format(len(rows), sent), failures)
        pp = subprocess.run([sys.executable, "common/postprocess_metrics.py", results], cwd=tree,
                            capture_output=True, text=True)
        table = os.path.join(results, "metrics", "metrics_per_app.csv")
        text = open(table).read() if os.path.exists(table) else ""
        check(pp.returncode == 0 and "sender,lidar" in text and "lidar_server" in text,
              "postprocess_metrics.py still reads the client and server SUMMARY", failures)
        ping = subprocess.run([sys.executable, SINK, "ping", "--port", str(sink_port)], capture_output=True, text=True)
        check(ping.returncode == 0, "ping answers: " + ping.stdout.strip(), failures)

        print("dead sink (nothing listens)")
        dead_port = free_port(socket.SOCK_STREAM)
        client, s, out, results, tree = one_run(os.path.join(tmp, "dead"), dead_port)
        sent = client["offered_totals"]["images_sent"]
        k = s.get("sink", {})
        check(s.get("payloads_completed") == sent and client["downlink"]["annotated_images_recv"] == sent,
              "the radio side is unchanged: {} sent, {} rebuilt, {} echoed".format(
                  sent, s.get("payloads_completed"), client["downlink"]["annotated_images_recv"]), failures)
        check(k.get("acknowledged") == 0 and k.get("failed") == sent,
              "every scan counted as a sink failure ({} of {})".format(k.get("failed"), sent), failures)
        check("does NOT answer" in out, "the server says the sink does not answer", failures)
        ping = subprocess.run([sys.executable, SINK, "ping", "--port", str(dead_port)], capture_output=True, text=True)
        check(ping.returncode == 1, "ping fails on a dead port", failures)
    finally:
        if sink is not None:
            sink.kill()
        shutil.rmtree(tmp, ignore_errors=True)
    print("\n{} - {}".format("PASS" if not failures else "FAIL",
                             "LiDAR with the HPC sink on loopback" if not failures else "; ".join(failures)))
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
