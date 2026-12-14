# Code written by Anthropic Claude, direction by Avhi Biswas (2026).
"""apps/video_analytics/server.py — the camera server (:9100).

    receive_and_rebuild    read the port, count every datagram, rebuild the
                           images from their chunks, put each finished image
                           on the work queue. Never waits for the GPU.
    process_images         (worker thread) take an image off the queue, get
                           its detections from the backend, send the reply,
                           write one row per image
    housekeeping           (thread, once a second) give up on images whose
                           chunks stopped arriving; after a silence, close
                           the run and print its SUMMARY

Runs in the 5G core's network namespace, so the UE reaches it at the core's
own address. Takes no arguments: everything is in config.py (the
CAMERA_SERVER_* block, CAMERA_PORT and SERVER_REPLY_MODE).

WHY RAW UDP WITH NO RETRANSMISSION. Over TCP a congested slice only shows up
as extra latency, because the retransmits hide the loss. Over UDP a lost
datagram is lost: one missing chunk and the JPEG cannot be rebuilt. Contention
becomes visible application loss, which is what the slicing argument is about.

WHO SENT IT. The UPFs masquerade, so the source address of a datagram is its
slice: SD1 arrives as 10.55.0.11, SD8 as .12, SD3 as .13. Every counter is
kept in total and per source, and the SUMMARY reports both.
"""
import json
import os
import queue
import signal
import socket
import struct
import sys
import threading
import time
from datetime import datetime

# run as a plain file from anywhere: python3 apps/video_analytics/server.py
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))   # app_layer/

import config                                # noqa: E402
from common import metrics, protocol          # noqa: E402
from compute import backends                 # noqa: E402

RECEIVE_BUFFER = 16 << 20         # 16 MB, so the kernel never drops before the link does
REMOTE_TIMEOUT_S = 10.0           # for a tcp:// backend
SO_RXQ_OVFL = 40                  # socket(7): "report your drop count with each datagram"

# The two result files. postprocess_metrics.py reads the timing CSV; its 22
# columns and their order are fixed.
TIMING_COLUMNS = (
    "t_done_ns,t_first_ns,t_enq_ns,t_reply_start_ns,"
    "image_id,src_ip,src_port,backend,status,n_dets,bytes_img,"
    "reassembly_ms,queue_wait_ms,decode_ms,infer_ms,annotate_ms,"
    "offload_wall_ms,offload_net_ms,bytes_up,bytes_down,reply_ms,service_ms")
LOG_COLUMNS = ("t_done_ns,image_id,n_recv,n_total,status,inference_ms,"
               "src_ip,src_port")


# ---------------------------------------------------------------- shared state
def new_state():
    """Everything the threads share, in one dict, guarded by one lock."""
    return {
        "lock": threading.RLock(),
        "totals": metrics.new_counters(),          # every counter, whole life
        "per_source": {},                          # source ip -> its own counters
        "reassembly": protocol.new_reassembly(),   # images still being rebuilt
        "run": None,                               # the open measurement window
        "kernel_drops": 0,                         # datagrams the kernel threw away
        "kernel_drops_source": None,               # "SO_RXQ_OVFL" once enabled
        "service_ema_ms": 0.0,                     # running average time per image
        "started_at": time.time(),
    }


def count(state, key, n=1, source_ip=None):
    """Add n to one counter, in the totals and in that source's own counters."""
    with state["lock"]:
        metrics.bump(state["totals"], key, n)
        if source_ip is not None:
            if source_ip not in state["per_source"]:
                state["per_source"][source_ip] = metrics.new_counters()
            metrics.bump(state["per_source"][source_ip], key, n)


# ---------------------------------------------------------------- the run window
# A run opens at the first datagram and closes after CAMERA_SERVER_SUMMARY_IDLE_S
# of silence. Counters are snapshotted at the open so the run is a difference.
def open_run(state, now, addr):
    state["run"] = {
        "t0": now, "t_last": now,
        "totals_at_start": metrics.snapshot(state["totals"]),
        "per_source_at_start": dict(
            (ip, metrics.snapshot(c)) for ip, c in state["per_source"].items()),
        "kernel_drops_at_start": state["kernel_drops"],
    }
    print("[run] first datagram from {}:{} - measurement window open".format(
        addr[0], addr[1]), flush=True)


def close_run(state, reason):
    """Close the window and turn it into the SUMMARY tree; None if no run."""
    with state["lock"]:
        run = state["run"]
        if run is None:
            return None
        state["run"] = None
        duration = max(run["t_last"] - run["t0"], 1e-9)
        pending = state["reassembly"]["pending"]
        inflight = {}                              # unfinished images, per source
        for key in pending:
            inflight[key[0]] = inflight.get(key[0], 0) + 1
        drops = None
        if state["kernel_drops_source"]:
            drops = state["kernel_drops"] - run["kernel_drops_at_start"]

        window = metrics.counters_since(state["totals"], run["totals_at_start"])
        tree = metrics.compute_metrics(window, duration, len(pending), drops,
                                       state["kernel_drops_source"])
        per_source = {}
        for ip, counters in state["per_source"].items():
            start = run["per_source_at_start"].get(ip, metrics.new_counters())
            delta = metrics.counters_since(counters, start)
            if delta["datagrams_received"] > 0:
                per_source[ip] = metrics.compute_metrics(
                    delta, duration, inflight.get(ip, 0), None, None)
        return metrics.finish_run_metrics(
            tree, per_source, reason, state["service_ema_ms"], 0.0,
            datetime.now().isoformat(timespec="seconds"))


def print_run_summary(state, reason, work_queue, log_handle):
    tree = close_run(state, reason)
    if tree is None:
        return
    for line in metrics.render_run_summary(tree, work_queue.qsize(),
                                           config.CAMERA_SERVER_QUEUE_MAX):
        print(line, flush=True)
    line = metrics.summary_line(tree)              # the line the run scripts read
    print(line, flush=True)
    log_handle.write("# " + line + "\n")


# ---------------------------------------------------------------- result files
def open_appending(path, header):
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    handle = open(path, "a", buffering=1)
    if handle.tell() == 0:
        handle.write(header + "\n")
    return handle


def write_timing_row(files, image_id, addr, backend_name, status, n_dets,
                     image_bytes, stage):
    """One row per image, 22 columns. The nanosecond anchors let the
    postprocessing join this against the client's own timestamps and split
    the round trip into uplink, server, downlink."""
    with files["lock"]:
        files["timing"].write(
            "{},{},{},{},{},{},{},{},{},{},{},{:.2f},{:.2f},{:.2f},{:.2f},"
            "{:.2f},{:.2f},{:.2f},{},{},{:.2f},{:.2f}\n".format(
                time.time_ns(), stage["t_first_ns"], stage["t_enq_ns"],
                stage["t_reply_start_ns"], image_id, addr[0], addr[1],
                backend_name, status, n_dets, image_bytes,
                stage["reassembly"], stage["queue_wait"], stage["decode"],
                stage["infer"], stage["annotate"], stage["offload_wall"],
                stage["offload_net"], stage["bytes_up"], stage["bytes_down"],
                stage["reply"], stage["service"]))


def write_log_row(files, image_id, n_received, n_total, status, inference_ms, addr):
    with files["lock"]:
        files["log"].write("{},{},{},{},{},{:.1f},{},{}\n".format(
            time.time_ns(), image_id, n_received, n_total, status,
            inference_ms, addr[0], addr[1]))


# ---------------------------------------------------------------- replies
def send_summary_reply(sock, image_id, addr, status, n_received, n_total,
                       n_dets=0, inference_ms=0.0):
    """21 bytes back to the client. Also used for images that never completed
    or were dropped from the queue, so the client learns what happened."""
    try:
        sock.sendto(protocol.pack_summary_reply(
            image_id, status, n_received, n_total, n_dets, inference_ms), addr)
    except OSError:
        pass


TRAIN_REPORT_FILE = "latest_train_report.json"   # CL slice: next to the camera server's log


def save_train_report(state, train):
    """Keep the newest CL training report on the workstation (written at most once a second)."""
    now = time.time()
    with state["lock"]:
        if now - state.get("train_saved_at", 0.0) < 1.0:
            return
        state["train_saved_at"] = now
    path = os.path.join(os.path.dirname(config.CAMERA_SERVER_LOG) or ".", TRAIN_REPORT_FILE)
    try:
        with open(path + ".tmp", "w") as fh:
            json.dump(train, fh, indent=1)
        os.replace(path + ".tmp", path)
    except OSError:
        pass


def send_reply(sock, state, image_id, addr, status, n_total, n_dets,
               inference_ms, boxes, annotated, train=None):
    """What goes back depends on SERVER_REPLY_MODE: nothing, a 21-byte
    summary, or the annotated JPEG in chunks — a real downlink load carried by
    the same slice."""
    mode = config.SERVER_REPLY_MODE
    if mode == "none":
        return
    if mode == "summary":
        send_summary_reply(sock, image_id, addr, status, n_total, n_total,
                           n_dets, inference_ms)
        return

    reply = {"image_id": image_id, "status": status,
             "n_dets": n_dets, "inf_ms": round(inference_ms, 1), "boxes": boxes}
    if train:                                  # CL slice: the latest training report rides with every image
        reply["train"] = train
    meta = json.dumps(reply, separators=(",", ":")).encode()
    blob = protocol.pack_annotated_blob(meta, annotated)
    datagrams = protocol.build_datagrams(image_id, blob)
    for index, datagram in enumerate(datagrams):
        try:
            sock.sendto(datagram, addr)
            count(state, "reply_chunks_sent", 1, addr[0])
            count(state, "reply_bytes_sent",
                  len(datagram) - protocol.CHUNK_HEADER.size, addr[0])
        except OSError:
            pass
        # A burst of reply chunks overruns the downlink the same way an
        # unpaced camera overruns the uplink.
        if config.CAMERA_SERVER_REPLY_PACE_US and (index + 1) < len(datagrams):
            time.sleep(config.CAMERA_SERVER_REPLY_PACE_US / 1e6)
    count(state, "reply_images_sent", 1, addr[0])


# ---------------------------------------------------------------- the three loops
def receive_and_rebuild(sock, state, work_queue):
    """Read the port forever. Every datagram is counted, every chunk goes into
    the reassembly table, every image that becomes complete goes on the work
    queue. Nothing here waits for the GPU, so what we measure as delivered is
    a property of the slice, not of how fast inference happens to be."""
    ancillary_space = socket.CMSG_SPACE(4)
    while True:
        try:
            data, ancillary, _flags, addr = sock.recvmsg(2048, ancillary_space)
        except OSError:
            continue
        now = time.time()
        source_ip = addr[0]
        parsed = protocol.parse_chunk(data)

        with state["lock"]:
            # the kernel's own drop count rides along with each datagram
            for level, kind, value in ancillary:
                if level == socket.SOL_SOCKET and kind == SO_RXQ_OVFL and len(value) >= 4:
                    state["kernel_drops"] = struct.unpack("=I", value[:4])[0]

            if state["run"] is None:
                open_run(state, now, addr)
            state["run"]["t_last"] = now

            count(state, "datagrams_received", 1, source_ip)
            count(state, "raw_bytes_received", len(data), source_ip)

            key = protocol.image_key(source_ip, addr[1], parsed.get("image_id", 0))
            event = protocol.accept_chunk(state["reassembly"], key, addr, parsed, now)
            if event["first_sight"]:
                count(state, "images_seen", 1, source_ip)
                count(state, "chunks_expected", event["total_chunks"], source_ip)
            if event["kind"] == "malformed":
                count(state, "malformed_chunks", 1, source_ip)
                continue
            if event["kind"] == "duplicate":
                count(state, "duplicate_chunks", 1, source_ip)
                continue
            count(state, "chunks_received_unique", 1, source_ip)
            count(state, "bytes_received", event["payload_len"], source_ip)
            if event["kind"] != "completed":
                continue
            count(state, "images_completed", 1, source_ip)

        # a whole image: hand it to the workers
        job = {"image_id": key[2], "blob": event["blob"], "addr": addr,
               "n_total": event["total_chunks"],
               "first_chunk_at": event["entry"]["t0"], "enqueued_at": now}
        try:
            work_queue.put_nowait(job)
        except queue.Full:
            # The GPU is behind. Drop the image and count it as a gpu metric,
            # never as network loss, and never slow the socket down.
            count(state, "queue_dropped_images", 1, source_ip)
            if config.SERVER_REPLY_MODE == "summary":
                send_summary_reply(sock, job["image_id"], addr,
                                   protocol.STATUS_QUEUE_DROPPED,
                                   job["n_total"], job["n_total"])


def process_images(work_queue, state, sock, infer, backend_name, files):
    """Take the next rebuilt image, get its detections from the backend, send
    the reply, write one row. One of these per worker thread."""
    while True:
        job = work_queue.get()
        dequeued_at = time.time()
        addr = job["addr"]
        stage = {                                  # the timing-CSV columns
            "t_first_ns": int(job["first_chunk_at"] * 1e9),
            "t_enq_ns": int(job["enqueued_at"] * 1e9),
            "reassembly": (job["enqueued_at"] - job["first_chunk_at"]) * 1e3,
            "queue_wait": (dequeued_at - job["enqueued_at"]) * 1e3,
            "decode": 0.0, "infer": 0.0, "annotate": 0.0,
            "offload_wall": 0.0, "offload_net": 0.0, "bytes_up": 0, "bytes_down": 0,
        }
        status = protocol.STATUS_DECODE_FAILED
        n_dets, inference_ms, boxes, annotated = 0, 0.0, [], b""
        train = None

        try:
            result = infer(job["blob"], config.SERVER_REPLY_MODE == "annotated",
                           config.CAMERA_SERVER_REPLY_QUALITY)
            stage["decode"] = result["decode_ms"]
            stage["infer"] = result["infer_ms"]
            stage["annotate"] = result["annotate_ms"]
            stage["offload_wall"] = result["offload_wall_ms"]
            stage["offload_net"] = result["offload_net_ms"]
            stage["bytes_up"] = result["bytes_up"]
            stage["bytes_down"] = result["bytes_down"]
            inference_ms = result["infer_ms"]
            train = result.get("train")
            if result["ok"]:
                status = protocol.STATUS_DECODED
                n_dets, boxes, annotated = result["n_dets"], result["boxes"], result["annotated"]
                count(state, "gpu_inferred_images", 1, addr[0])
            else:
                count(state, "decode_failures", 1, addr[0])
        except ConnectionError as error:
            # The remote backend is gone. Count it and say so: a run that
            # quietly fell back to local inference would look like a
            # successful remote run.
            count(state, "remote_failures", 1, addr[0])
            print("  image {} remote inference failed: {}".format(job["image_id"], error), flush=True)
        except Exception as error:
            count(state, "decode_failures", 1, addr[0])
            print("  image {} decode/infer failed: {}".format(job["image_id"], error), flush=True)

        reply_started = time.time()
        stage["t_reply_start_ns"] = int(reply_started * 1e9)
        send_reply(sock, state, job["image_id"], addr, status, job["n_total"],
                   n_dets, inference_ms, boxes, annotated, train)
        if train:
            save_train_report(state, train)
        stage["reply"] = (time.time() - reply_started) * 1e3
        stage["service"] = (time.time() - dequeued_at) * 1e3

        with state["lock"]:                        # running average, for the SUMMARY
            ema = state["service_ema_ms"]
            state["service_ema_ms"] = stage["service"] if ema == 0.0 else 0.8 * ema + 0.2 * stage["service"]

        write_timing_row(files, job["image_id"], addr, backend_name, status,
                         n_dets, len(job["blob"]), stage)
        write_log_row(files, job["image_id"], job["n_total"], job["n_total"],
                      status, inference_ms, addr)


def housekeeping(state, sock, work_queue, files):
    """Once a second: give up on images whose chunks stopped arriving, and
    close the run after CAMERA_SERVER_SUMMARY_IDLE_S of silence."""
    timeout = config.CAMERA_SERVER_IMAGE_TIMEOUT_S
    while True:
        time.sleep(1.0)
        now = time.time()
        with state["lock"]:
            stale = protocol.expire_pending(state["reassembly"], now, timeout)
            protocol.expire_finished(state["reassembly"], now, 2 * timeout)
            for key, _entry in stale:
                count(state, "images_timeout", 1, key[0])
            run = state["run"]
            idle = run is not None and now - run["t_last"] > config.CAMERA_SERVER_SUMMARY_IDLE_S

        for key, entry in stale:
            received = len(entry["chunks"])
            if config.SERVER_REPLY_MODE == "summary":
                send_summary_reply(sock, key[2], entry["addr"],
                                   protocol.STATUS_INCOMPLETE, received, entry["total"])
            write_log_row(files, key[2], received, entry["total"],
                          protocol.STATUS_INCOMPLETE, 0.0, entry["addr"])
        if idle:
            print_run_summary(state, "idle", work_queue, files["log"])


# ---------------------------------------------------------------- entry point
def main():
    if len(sys.argv) > 1:
        sys.exit("server.py takes no arguments - edit config.py")

    # which GPU does the work: edge / hcc / nersc / none, from config.py
    tier = config.CAMERA_SERVER_TIER
    if tier not in config.COMPUTE_TIERS:
        sys.exit("CAMERA_SERVER_TIER must be one of: " + ", ".join(config.COMPUTE_TIERS))
    spec = config.COMPUTE_TIERS[tier]["backend"]
    workers = config.COMPUTE_TIERS[tier]["workers"]

    state = new_state()
    sock = protocol.make_udp_socket(recv_buffer=RECEIVE_BUFFER)
    sock.bind(("0.0.0.0", config.CAMERA_PORT))
    try:
        sock.setsockopt(socket.SOL_SOCKET, SO_RXQ_OVFL, 1)
        state["kernel_drops_source"] = "SO_RXQ_OVFL"
    except OSError:
        pass                                       # then kernel drops are reported as unknown

    log_path = config.CAMERA_SERVER_LOG
    timing_path = os.path.join(os.path.dirname(log_path) or ".", "udp_yolo_timing.csv")
    files = {"lock": threading.Lock(),             # several threads write rows
             "log": open_appending(log_path, LOG_COLUMNS),
             "timing": open_appending(timing_path, TIMING_COLUMNS)}

    # Bounded: when the GPU falls behind, images are dropped here and counted,
    # instead of piling up and aging.
    work_queue = queue.Queue(maxsize=config.CAMERA_SERVER_QUEUE_MAX)

    infer, backend_name = backends.make_backend(
        spec, config.CAMERA_SERVER_MODEL, spec == "transfer-only", REMOTE_TIMEOUT_S)
    for _ in range(max(1, workers)):
        worker_infer = infer
        if spec.startswith("tcp://"):             # one connection per worker
            worker_infer, _ = backends.make_backend(
                spec, config.CAMERA_SERVER_MODEL, False, REMOTE_TIMEOUT_S)
        threading.Thread(target=process_images, daemon=True,
                         args=(work_queue, state, sock, worker_infer,
                               backend_name, files)).start()
    threading.Thread(target=housekeeping, daemon=True,
                     args=(state, sock, work_queue, files)).start()

    def on_sigterm(_signum, _frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, on_sigterm)

    # server.sh waits for this line before it reports the server up.
    print("UDP YOLO listening on 0.0.0.0:{} tier={} backend={} workers={} queue={}".format(
        config.CAMERA_PORT, tier, backend_name, workers,
        config.CAMERA_SERVER_QUEUE_MAX), flush=True)
    print("timing csv -> {}".format(timing_path), flush=True)

    try:
        receive_and_rebuild(sock, state, work_queue)
    except KeyboardInterrupt:
        pass

    print_run_summary(state, "shutdown", work_queue, files["log"])
    with state["lock"]:
        lifetime = metrics.compute_metrics(
            dict(state["totals"]), time.time() - state["started_at"],
            len(state["reassembly"]["pending"]),
            state["kernel_drops"] if state["kernel_drops_source"] else None,
            state["kernel_drops_source"])
    print(metrics.lifetime_line(lifetime), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
