# Code written by Anthropic Claude, direction by Avhi Biswas (2026).
"""payload_stream.py — a paced stream of fixed-size payloads over UDP, and the server that receives it.

The LiDAR and Message Log apps are the same kind of traffic: a sensor produces payloads of a fixed size (a LiDAR
scan, a batch of messages the robot has gathered) and the slice must carry them at a steady rate. Only the size,
the rate and the slice differ, so both apps call this file with their own settings from config.py.

    client (UE)                                        server (core)
    payload files from the app's data/ folder          rebuild each payload from its chunks
      -> 1,400 B chunks, the same 14 B header            -> one CSV line per payload
         Video Analytics uses (common/protocol.py)       -> echo it back down the same slice (if enabled)
      -> paced to RATE_MBPS on the app's tunnel        SUMMARY when the stream goes quiet, or on docker stop
    echoes rebuilt the same way -> round-trip time

A payload is delivered only if every one of its chunks arrives (raw UDP, no retransmission), exactly as for a
camera frame, so loss shows up as missing payloads rather than being hidden by a transport.

Standard library only, Python 3.7+: the client runs on the UE with a stock python3.
"""
import json
import os
import signal
import socket
import sys
import threading
import time
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))   # app_layer/
import config                                      # noqa: E402
from common import experiment_log, metrics, protocol   # noqa: E402

ID_MASK = 0xFFFFFFFF
PROBE_ID = 0xFFFFFF                                # common/probe.py sends this id; it is echoed but not counted


# ---------------------------------------------------------------- client
def load_pool(folder):
    """Every file in the app's data folder, in name order. Empty -> the caller says how to make it."""
    if not os.path.isdir(folder):
        return []
    names = sorted(n for n in os.listdir(folder) if not n.startswith(".") and n != "README.md")
    blobs = []
    for name in names:
        path = os.path.join(folder, name)
        if os.path.isfile(path):
            with open(path, "rb") as handle:
                blobs.append(handle.read())
    return blobs


def run_client(tag, pool_dir, host, port, device, rate_mbps, duration_s, echo, drain_s):
    """Send payloads from pool_dir to host:port at rate_mbps for duration_s; collect echoes if echo is on.
    Writes rm_<tag>.json (+ SUMMARY line) and rm_<tag>.csv (one row per payload). Returns 0, or 1 if nothing
    could be sent."""
    pool = load_pool(pool_dir)
    if not pool:
        print("{}: no payloads in {} - run: python3 common/make_pools.py".format(tag, pool_dir), flush=True)
        return 1
    sock = protocol.make_udp_socket(bind_device=device or None, send_buffer=8 << 20, recv_buffer=8 << 20)
    sock.settimeout(0.2)

    sent_at = {}                 # payload id -> (t_send_ns, bytes, chunks)
    echoed = {}                  # payload id -> t_echo_complete_ns
    state = {"dl_bytes": 0, "dl_chunks": 0, "stop": False}
    reassembly = protocol.new_reassembly()

    def receive():
        while not state["stop"]:
            try:
                data, addr = sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                return
            parsed = protocol.parse_chunk(data)
            if not parsed["ok"]:
                continue
            state["dl_chunks"] += 1
            state["dl_bytes"] += len(parsed["payload"])
            pid = parsed["image_id"]
            event = protocol.accept_chunk(reassembly, protocol.image_key(addr[0], addr[1], pid), addr, parsed,
                                          time.time())
            if event["kind"] == "completed" and pid in sent_at:
                echoed[pid] = time.time_ns()
            protocol.forget_oldest(reassembly, 4096)

    receiver = None
    if echo:
        receiver = threading.Thread(target=receive, daemon=True)
        receiver.start()

    print("{}: {} payloads of {} B from {}, to {}:{} via {} at {} Mbit/s for {}s, echo {}".format(
        tag, len(pool), len(pool[0]), pool_dir, host, port, device or "default route", rate_mbps, duration_s,
        "on" if echo else "off"), flush=True)
    bytes_sent = wire_sent = chunks_sent = send_errors = 0
    pid = 0
    start = time.time()
    deadline = start + duration_s
    while time.time() < deadline:
        blob = pool[pid % len(pool)]
        datagrams = protocol.build_datagrams(pid, blob)
        sent_at[pid] = (time.time_ns(), len(blob), len(datagrams))
        for datagram in datagrams:
            # pace on payload bytes: the next chunk leaves when the stream is back on schedule
            due = start + (bytes_sent * 8) / (rate_mbps * 1e6)
            pause = due - time.time()
            if pause > 0:
                time.sleep(pause)
            try:
                sock.sendto(datagram, (host, port))
                chunks_sent += 1
                wire_sent += len(datagram)
                bytes_sent += len(datagram) - protocol.CHUNK_HEADER.size
            except OSError:
                send_errors += 1
        pid = (pid + 1) & ID_MASK
        if pid == PROBE_ID:
            pid += 1
    elapsed = time.time() - start
    if echo:
        time.sleep(drain_s)                      # let the last echoes come home
    state["stop"] = True
    if receiver is not None:
        receiver.join(timeout=1.0)
    sock.close()

    rtts = sorted((echoed[i] - sent_at[i][0]) / 1e6 for i in echoed if i in sent_at)
    rows = [(i, t, b, c, "{:.3f}".format((echoed[i] - t) / 1e6) if i in echoed else "")
            for i, (t, b, c) in sorted(sent_at.items())]
    experiment_log.save_csv("rm_{}.csv".format(tag), "payload_id,t_send_ns,bytes,chunks,rtt_ms", "{},{},{},{},{}", rows)
    n_sent = len(sent_at)
    summary = {
        "tag": tag,
        "kind": "payload_stream_client",
        "server": "{}:{}".format(host, port),
        "payload_bytes": len(pool[0]),
        "target_mbps": rate_mbps,
        # same key names as the Video Analytics sender, so common/postprocess_metrics.py reads both alike;
        # here an "image" is one payload
        "offered_totals": {"images_sent": n_sent, "chunks_sent": chunks_sent, "send_errors": send_errors,
                           "payload_bytes_sent": bytes_sent, "wire_bytes_sent": wire_sent,
                           "elapsed_s": round(elapsed, 2),
                           "offered_payload_mbps": round(bytes_sent * 8 / elapsed / 1e6, 3) if elapsed else 0,
                           "offered_wire_mbps": round(wire_sent * 8 / elapsed / 1e6, 3) if elapsed else 0},
    }
    if echo:
        summary["downlink"] = {"annotated_images_recv": len(echoed), "annotated_bytes_recv": state["dl_bytes"],
                               "dl_mbps": round(state["dl_bytes"] * 8 / (elapsed + drain_s) / 1e6, 3)}
        summary["echoed_pct"] = round(100.0 * len(echoed) / n_sent, 2) if n_sent else 0.0
        block = metrics.percentile_block(rtts, 2) if rtts else {"p50": 0.0, "p95": 0.0, "p99": 0.0, "max": 0.0}
        summary["app_rtt_ms"] = dict(block, n=len(rtts), mean=round(sum(rtts) / len(rtts), 2) if rtts else 0.0)
    print("{}: sent {} payloads ({:.2f} Mbit/s){}".format(
        tag, n_sent, summary["offered_totals"]["offered_payload_mbps"],
        ", {} echoed ({}%)".format(len(echoed), summary["echoed_pct"]) if echo else ""), flush=True)
    experiment_log.save_summary("rm_{}.json".format(tag), summary)
    return 0 if n_sent else 1


# ---------------------------------------------------------------- server
def run_server(tag, port, log_path, echo, reply_pace_us, payload_timeout_s, summary_idle_s, sink=None):
    """Receive payloads on port, log each completed one, echo it back if echo is on. Prints a SUMMARY after
    summary_idle_s of silence following traffic, and on SIGTERM (docker stop).

    sink: None (every paper run), or an object that carries each completed payload on to an HPC node
    (apps/lidar/hpc/lidar_sink.py Forwarder): sink.submit(payload_id, blob) must not block, and sink.summary()
    returns the dict added to the SUMMARY as "sink". The echo never waits for the sink."""
    sock = protocol.make_udp_socket(recv_buffer=16 << 20, send_buffer=8 << 20)
    sock.bind(("0.0.0.0", port))
    sock.settimeout(1.0)
    directory = os.path.dirname(log_path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    log = open(log_path, "a", buffering=1)
    log.write("# {} payload server start ts={}\n".format(tag, datetime.now().isoformat(timespec="microseconds")))
    log.write("t_done_ns,payload_id,src_ip,src_port,bytes,chunks,assembly_ms\n")

    def on_sigterm(_signum, _frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, on_sigterm)
    print("{} payload server listening on 0.0.0.0:{} (echo {})".format(tag, port, "on" if echo else "off"),
          flush=True)

    def fresh():
        return {"t0": None, "t_last": None, "seen": 0, "completed": 0, "incomplete": 0, "chunks": 0,
                "duplicates": 0, "malformed": 0, "bytes": 0, "echo_payloads": 0, "echo_bytes": 0, "per_source": {}}
    run = fresh()
    reassembly = protocol.new_reassembly()

    def summarize(reason):
        if run["t0"] is None:
            return
        duration = max(1e-9, run["t_last"] - run["t0"])
        summary = {"kind": "payload_stream_server", "tag": tag, "reason": reason, "duration_s": round(duration, 3),
                   "payloads_seen": run["seen"], "payloads_completed": run["completed"],
                   "payloads_incomplete": run["incomplete"],
                   "delivery_ratio": round(run["completed"] / run["seen"], 4) if run["seen"] else None,
                   "chunks_received": run["chunks"], "duplicate_chunks": run["duplicates"],
                   "malformed_chunks": run["malformed"],
                   "received_payload_mbps": round(run["bytes"] * 8 / duration / 1e6, 3),
                   "echo": {"payloads_sent": run["echo_payloads"], "bytes_sent": run["echo_bytes"],
                            "dl_mbps": round(run["echo_bytes"] * 8 / duration / 1e6, 3)},
                   "per_source": run["per_source"], "t_end": datetime.now().isoformat(timespec="seconds")}
        if sink is not None:
            summary["sink"] = sink.summary()
        line = "SUMMARY " + json.dumps(summary)
        print(line, flush=True)
        log.write("# " + line + "\n")

    try:
        while True:
            try:
                data, addr = sock.recvfrom(65535)
            except socket.timeout:
                now = time.time()
                for _key, _entry in protocol.expire_pending(reassembly, now, payload_timeout_s):
                    run["incomplete"] += 1
                protocol.expire_finished(reassembly, now, 4 * payload_timeout_s)
                if run["t_last"] is not None and now - run["t_last"] > summary_idle_s:
                    summarize("idle")
                    run = fresh()
                continue
            now = time.time()
            parsed = protocol.parse_chunk(data)
            pid = parsed.get("image_id")
            probe = parsed["ok"] and pid == PROBE_ID
            if not probe:
                if run["t0"] is None:
                    run["t0"] = now
                run["t_last"] = now
            event = protocol.accept_chunk(reassembly, protocol.image_key(addr[0], addr[1], pid), addr, parsed, now)
            kind = event["kind"]
            if probe:
                if kind == "completed":
                    for datagram in protocol.build_datagrams(pid, event["blob"]):
                        sock.sendto(datagram, addr)
                continue
            if kind == "malformed":
                run["malformed"] += 1
                continue
            if kind == "duplicate":
                run["duplicates"] += 1
                continue
            run["chunks"] += 1
            run["bytes"] += len(parsed["payload"])
            if event["first_sight"]:
                run["seen"] += 1
            if kind != "completed":
                continue
            blob = event["blob"]
            run["completed"] += 1
            src = run["per_source"].setdefault(addr[0], {"payloads_completed": 0, "bytes": 0})
            src["payloads_completed"] += 1
            src["bytes"] += len(blob)
            log.write("{},{},{},{},{},{},{:.3f}\n".format(time.time_ns(), pid, addr[0], addr[1], len(blob),
                                                         event["total_chunks"], (now - event["entry"]["t0"]) * 1e3))
            if sink is not None:
                sink.submit(pid, blob)
            if echo:
                datagrams = protocol.build_datagrams(pid, blob)
                for index, datagram in enumerate(datagrams):
                    try:
                        sock.sendto(datagram, addr)
                        run["echo_bytes"] += len(datagram) - protocol.CHUNK_HEADER.size
                    except OSError:
                        pass
                    if reply_pace_us and index + 1 < len(datagrams):
                        time.sleep(reply_pace_us / 1e6)
                run["echo_payloads"] += 1
    except KeyboardInterrupt:
        summarize("stopped")
        print("shutdown", flush=True)
    return 0
