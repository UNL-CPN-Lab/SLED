# Code written by Anthropic Claude, direction by Avhi Biswas (2026).
"""test_payload_stream.py — the LiDAR Transfer and Message Log apps end to end on loopback.

Copies the app layer into a temporary folder with a config.py edited for the test (loopback, no tunnels, free
ports, 4 s runs, small payload pools), starts both servers, runs the probe and both clients, stops the servers and
checks: every payload the client sent was rebuilt by the server and echoed back, the offered rate is within 10 % of
the target, every echo has a round-trip time, and common/postprocess_metrics.py reads all four SUMMARY lines.
Needs no radio, no GPU and no Docker.

    python3 common/selftest/test_payload_stream.py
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
ROOT = os.path.dirname(os.path.dirname(HERE))        # app_layer/
APPS = ("lidar", "message_log")
RATE = {"lidar": 8.0, "message_log": 5.0}


def free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def make_tree(tmp):
    tree = os.path.join(tmp, "app_layer")
    shutil.copytree(ROOT, tree, ignore=shutil.ignore_patterns(
        "__pycache__", "selftest", "docker", "data", "data_640", "results", "runs", "server_log*", "models",
        "paper_harness", "rig", "continual_learning", "iq_streaming", "digital_twin"))
    settings = {
        "APPS": list(APPS), "DURATION_S": 4, "CORE": "127.0.0.1", "LIDAR_TUNNEL": "", "MESSAGE_TUNNEL": "",
        "LIDAR_PORT": free_port(), "MESSAGE_PORT": free_port(),
        "LIDAR_RATE_MBPS": RATE["lidar"], "MESSAGE_RATE_MBPS": RATE["message_log"],
        "LIDAR_POOL_FILES": 20, "MESSAGE_POOL_FILES": 20,
        "LIDAR_SERVER_LOG": os.path.join(tmp, "server_log", "lidar_server.log"),
        "MESSAGE_SERVER_LOG": os.path.join(tmp, "server_log", "message_log_server.log"),
        "OUT_DIR": os.path.join(tmp, "results"), "PAYLOAD_DRAIN_S": 1.0, "PAYLOAD_SUMMARY_IDLE_S": 30,
        "GENERATOR_CORES": sorted(os.sched_getaffinity(0)),
    }
    with open(os.path.join(tree, "config.py"), "a") as handle:
        handle.write("\n# --- selftest overrides ---\n")
        for name, value in settings.items():
            handle.write("{} = {!r}\n".format(name, value))
    return tree


def run(tree, *args, timeout=60):
    return subprocess.run([sys.executable, "-u"] + list(args), cwd=tree, capture_output=True, text=True,
                          timeout=timeout)


def check(ok, what, failures):
    print("  {}  {}".format("ok  " if ok else "FAIL", what))
    if not ok:
        failures.append(what)


def main():
    failures = []
    tmp = tempfile.mkdtemp(prefix="payload_selftest_")
    servers = {}
    try:
        tree = make_tree(tmp)
        out = run(tree, "common/make_pools.py")
        check(out.returncode == 0, "make_pools.py wrote the pools", failures)
        for app in APPS:
            servers[app] = subprocess.Popen([sys.executable, "-u", "apps/{}/server.py".format(app)], cwd=tree,
                                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        time.sleep(1.0)
        probe = run(tree, "common/probe.py")
        check(probe.returncode == 0, "probe: both servers echo", failures)
        clients = {app: subprocess.Popen([sys.executable, "-u", "apps/{}/client.py".format(app)], cwd=tree,
                                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                   for app in APPS}
        client_out = {app: p.communicate(timeout=60)[0] for app, p in clients.items()}
        server_out = {}
        for app, p in servers.items():
            p.send_signal(signal.SIGTERM)
            server_out[app] = p.communicate(timeout=20)[0]
        os.makedirs(os.path.join(tmp, "results"), exist_ok=True)
        for app in APPS:
            with open(os.path.join(tmp, "results", "{}_server.txt".format(app)), "w") as handle:
                handle.write(server_out[app])

        for app in APPS:
            print(app)
            with open(os.path.join(tmp, "results", "rm_{}.json".format(app))) as handle:
                c = json.load(handle)
            srv = [json.loads(l[len("SUMMARY "):]) for l in server_out[app].splitlines() if l.startswith("SUMMARY {")]
            check(len(srv) == 1, "server printed one SUMMARY", failures)
            s = srv[0] if srv else {}
            sent = c["offered_totals"]["images_sent"]
            check(sent > 10, "client sent {} payloads".format(sent), failures)
            check(s.get("payloads_completed") == sent and s.get("payloads_incomplete") == 0,
                  "server rebuilt all of them ({} of {})".format(s.get("payloads_completed"), sent), failures)
            check(c["downlink"]["annotated_images_recv"] == sent,
                  "every payload echoed back ({} of {})".format(c["downlink"]["annotated_images_recv"], sent), failures)
            rate = c["offered_totals"]["offered_payload_mbps"]
            check(abs(rate - RATE[app]) <= 0.1 * RATE[app],
                  "offered {:.2f} Mbit/s against a target of {}".format(rate, RATE[app]), failures)
            check(c["app_rtt_ms"]["n"] == sent and c["app_rtt_ms"]["p95"] > 0, "a round-trip time for every echo",
                  failures)
            with open(os.path.join(tmp, "results", "rm_{}.csv".format(app))) as handle:
                rows = handle.read().strip().splitlines()
            check(len(rows) == sent + 1, "rm_{}.csv has one row per payload".format(app), failures)

        print("postprocess")
        pp = run(tree, "common/postprocess_metrics.py", os.path.join(tmp, "results"))
        table = os.path.join(tmp, "results", "metrics", "metrics_per_app.csv")
        text = open(table).read() if os.path.exists(table) else ""
        for app in APPS:
            check("sender,{}".format(app) in text and "{}_server".format(app) in text,
                  "metrics_per_app.csv has the {} client and server rows".format(app), failures)
        if pp.returncode != 0:
            failures.append("postprocess exit code")
    finally:
        for p in servers.values():
            if p.poll() is None:
                p.kill()
        shutil.rmtree(tmp, ignore_errors=True)
    print("\n{} - {}".format("PASS" if not failures else "FAIL",
                             "LiDAR and Message Log end to end on loopback" if not failures else "; ".join(failures)))
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
