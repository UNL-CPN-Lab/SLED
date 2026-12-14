# Code written by Anthropic Claude, direction by Avhi Biswas (2026).
"""apps/video_analytics/client.py — the camera workload on the UE (SD1).

    list the images in IMAGE_POOL
          ↓
    for DURATION_S: cut each JPEG into chunks, send them out of CAMERA_TUNNEL
          ↓          (a small pause between chunks = CAMERA_PACE_US)
    a second thread collects what the server sends back (annotated images)
          ↓
    hand the results to common/experiment_log.py, which writes rm_cam1.csv
    (one row per image), rm_cam1_rtt.csv, rm_cam1.json and prints SUMMARY

Takes no arguments: everything comes from config.py.

WHERE THIS RUNS. On the UE host, on the cores in GENERATOR_CORES, never on the
radio's cores. It pins itself; there is no taskset in the shell script.

WHICH SLICE. The tunnel the socket is bound to (CAMERA_TUNNEL = oaitun_ue1)
decides the slice. All three clients send to the same address, CORE.

WHAT THE NUMBERS MEAN. This side only knows what it OFFERED: images and bytes
pushed out. What arrived, and what could be rebuilt from it, is only known at
the server, the only place that sees the losses.

stdlib only, Python 3.7+: no venv on the UE.
"""
import glob
import json
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))   # app_layer/

import config                                  # noqa: E402
from common import experiment_log, metrics, protocol   # noqa: E402

REPLY_TIMEOUT_S = 5.0            # only used when CAMERA_WAIT_FOR_REPLIES
STATUS_NO_RESPONSE = -1          # per-image status codes in rm_cam1.csv, next to
STATUS_FIRE_AND_FORGET = -2      # the server's 0..3 from common/protocol.py


# ---------------------------------------------------------------- receiving
def new_run_log():
    """The notebook both threads write in during a run: the sender notes when
    each image went out, the receive thread notes what came back. Two threads,
    one dict, hence the lock."""
    return {"lock": threading.Lock(), "stop": False,
            "sent_at": {},                       # image_id -> monotonic ns when sent
            "replies": {},                       # image_id -> reply dict
            "rtt": [],                           # (image_id, rtt_ms, t_reply_ns)
            "dl_images": 0, "dl_bytes": 0,
            "train": None, "train_reports": 0, "train_saved_at": 0.0,   # CL slice
            "reassembly": protocol.new_reassembly()}


def note_reply(run_log, reply):
    """Called with the lock held. Files the reply and takes an RTT sample."""
    image_id = reply["image_id"]
    run_log["replies"][image_id] = reply
    start = run_log["sent_at"].get(image_id)
    if start is not None:
        now = time.time_ns()
        run_log["rtt"].append((image_id, (now - start) / 1e6, now))


TRAIN_REPORT_FILE = "latest_train_report.json"


def note_train_report(run_log, train):
    """Called with the lock held. CL slice: the training report from HCC that rides with each annotated image.
    Keeps the newest, and saves it next to the run's result files at most once a second."""
    run_log["train"] = train
    run_log["train_reports"] += 1
    now = time.time()
    if now - run_log["train_saved_at"] >= 1.0:
        run_log["train_saved_at"] = now
        path = experiment_log.path_for(TRAIN_REPORT_FILE)
        try:
            with open(path + ".tmp", "w") as fh:
                json.dump(train, fh, indent=1)
            os.replace(path + ".tmp", path)
        except OSError:
            pass


def receive_loop(sock, run_log):
    """Two reply shapes arrive on the same socket: a 21-byte summary, or the
    chunks of an annotated image that have to be reassembled first."""
    while not run_log["stop"]:
        try:
            data, addr = sock.recvfrom(65535)
        except OSError:
            return

        summary = protocol.parse_summary_reply(data)
        if summary is not None:
            with run_log["lock"]:
                note_reply(run_log, summary)
            continue

        parsed = protocol.parse_chunk(data)
        if not parsed["ok"]:
            continue
        key = protocol.image_key(addr[0], addr[1], parsed["image_id"])
        with run_log["lock"]:
            event = protocol.accept_chunk(run_log["reassembly"], key, addr,
                                          parsed, time.time())
            if event["kind"] != "completed":
                # Under downlink loss half-built replies pile up. They are lost
                # replies; cap the table instead of growing forever.
                protocol.forget_oldest(run_log["reassembly"], 4000)
                continue

            meta_bytes, jpeg = protocol.parse_annotated_blob(event["blob"])
            run_log["dl_images"] += 1
            run_log["dl_bytes"] += len(event["blob"])
            if meta_bytes is None:
                continue
            try:
                meta = json.loads(meta_bytes.decode())
                if meta.get("train"):
                    note_train_report(run_log, meta["train"])
                note_reply(run_log, {
                    "image_id": meta["image_id"],
                    "status": meta.get("status", protocol.STATUS_DECODED),
                    "n_detections": meta.get("n_dets", 0),
                    "inference_ms": meta.get("inf_ms", 0.0),
                    "annotated_bytes": len(jpeg)})
            except (ValueError, KeyError):
                pass


# ---------------------------------------------------------------- sending
def send_image(sock, dest, image_id, blob, run_log):
    """Chunk one image and send it. Returns the row for rm_cam1.csv."""
    datagrams = protocol.build_datagrams(image_id, blob)
    with run_log["lock"]:
        run_log["sent_at"][image_id] = time.time_ns()

    row = {"image_id": image_id, "chunks_sent": 0, "send_errors": 0,
           "payload_bytes_sent": 0, "wire_bytes_sent": 0,
           "status": STATUS_FIRE_AND_FORGET, "wall_ms": 0.0, "inf_ms": 0.0,
           "n_dets": 0}
    for datagram in datagrams:
        try:
            sock.sendto(datagram, dest)
            row["chunks_sent"] += 1
            row["payload_bytes_sent"] += len(datagram) - protocol.CHUNK_HEADER.size
            row["wire_bytes_sent"] += len(datagram) + protocol.UDP_IP_OVERHEAD
        except OSError:
            row["send_errors"] += 1
        # The pause between chunks IS the offered rate. Without it a whole
        # image bursts out at once and overruns buffers before the radio is
        # even involved -- which looks like link loss and is not.
        if config.CAMERA_PACE_US:
            time.sleep(config.CAMERA_PACE_US / 1e6)
    return row


def wait_for_reply(run_log, row, started):
    """Only when CAMERA_WAIT_FOR_REPLIES: block until this image's reply is
    back, or REPLY_TIMEOUT_S passes."""
    deadline = started + REPLY_TIMEOUT_S
    while time.time() < deadline:
        with run_log["lock"]:
            reply = run_log["replies"].pop(row["image_id"], None)
        if reply is not None:
            row["status"] = reply["status"]
            row["wall_ms"] = (time.time() - started) * 1e3
            row["inf_ms"] = reply.get("inference_ms", 0.0)
            row["n_dets"] = reply.get("n_detections", 0)
            return
        time.sleep(0.001)
    row["status"] = STATUS_NO_RESPONSE
    row["wall_ms"] = (time.time() - started) * 1e3


# ---------------------------------------------------------------- results
def build_summary(phase, run_log, elapsed):
    """The SUMMARY dict, in the original shape. `phases` is a list of one because the original
    could run several sending phases and the postprocessing reads the list."""
    phase_totals = metrics.phase_summary(phase)
    out = {"tag": TAG,
           "server": "{}:{}".format(config.CORE, config.CAMERA_PORT),
           "offered_totals": metrics.combine_phases(
               [phase_totals], max(phase["t1"] - phase["t0"], 1e-6)),
           "phases": [phase_totals]}
    if config.CAMERA_RECEIVE_DOWNLINK:
        out["downlink"] = {
            "annotated_images_recv": run_log["dl_images"],
            "annotated_bytes_recv": run_log["dl_bytes"],
            "dl_mbps": round(run_log["dl_bytes"] * 8 / max(elapsed, 1e-6) / 1e6, 3)}
    if run_log["train"]:                         # CL slice: the newest training report from HCC
        out["train_reports"] = run_log["train_reports"]
        out["train_report"] = run_log["train"]
    if run_log["rtt"]:
        values = sorted(sample[1] for sample in run_log["rtt"])
        block = metrics.percentile_block(values, decimals=2)
        block["n"] = len(values)
        block["mean"] = round(sum(values) / len(values), 2)
        out["app_rtt_ms"] = block
    return out


# ---------------------------------------------------------------- the run
TAG = "cam1"                     # the name in the SUMMARY and the result files


def run_camera():
    # the JPEGs in the pool, sorted so every run sends them in the same order
    paths = sorted(glob.glob(os.path.join(config.IMAGE_POOL, "*.jpg")))
    if not paths:
        print("no images in {}".format(config.IMAGE_POOL), file=sys.stderr)
        return 2

    sock = protocol.make_udp_socket(bind_device=config.CAMERA_TUNNEL,
                                    send_buffer=8 << 20)
    dest = (config.CORE, config.CAMERA_PORT)
    run_log = new_run_log()
    listening = config.CAMERA_RECEIVE_DOWNLINK or config.CAMERA_WAIT_FOR_REPLIES
    if listening:
        threading.Thread(target=receive_loop, daemon=True,
                         args=(sock, run_log)).start()

    started = time.time()
    stop_at = started + config.DURATION_S
    phase = metrics.new_phase("1_baseline", started)
    print("sending {} images to {}:{} via {} ({})".format(
        len(paths), config.CORE, config.CAMERA_PORT, config.CAMERA_TUNNEL,
        "waiting for replies" if config.CAMERA_WAIT_FOR_REPLIES else "no-wait"),
        flush=True)

    image_id = 0
    passes = 0
    while time.time() < stop_at:
        for path in paths:
            if time.time() >= stop_at:
                break
            with open(path, "rb") as handle:
                blob = handle.read()
            sent_at = time.time()
            row = send_image(sock, dest, image_id, blob, run_log)
            if config.CAMERA_WAIT_FOR_REPLIES:
                wait_for_reply(run_log, row, sent_at)
            metrics.record_image(phase, row, time.time())
            image_id += 1
        passes += 1

    if listening:
        time.sleep(2.0)          # let the last replies land
    run_log["stop"] = True
    elapsed = time.time() - started

    summary = build_summary(phase, run_log, elapsed)
    experiment_log.save_csv(
        "rm_cam1.csv",
        "image_id,status,chunks_sent,send_errors,payload_bytes_sent,wall_ms,inf_ms,n_dets",
        "{image_id},{status},{chunks_sent},{send_errors},{payload_bytes_sent},"
        "{wall_ms:.2f},{inf_ms:.2f},{n_dets}",
        phase["rows"])
    with run_log["lock"]:
        # Only if replies came back. postprocess_metrics.py finds this file
        # by its _rtt.csv suffix; with nothing to put in it there is no file.
        if run_log["rtt"]:
            path = experiment_log.save_csv(
                "rm_cam1_rtt.csv", "image_id,rtt_ms,t_reply_ns", "{},{:.3f},{}",
                run_log["rtt"])
            print("rtt csv -> {}".format(path))

    totals = summary["offered_totals"]
    print("images_sent={} passes={} elapsed={:.1f}s offered_payload={:.2f} Mbps "
          "send_errors={}".format(totals["images_sent"], passes, elapsed,
                                  totals["offered_payload_mbps"],
                                  totals["send_errors"]), flush=True)
    experiment_log.save_summary("rm_cam1.json", summary)
    sock.close()
    return 0


# ---------------------------------------------------------------- entry point
def main():
    # keep off the radio's cores (0-7) and run at lower priority than telemetry/iperf
    config.apply_cpu_settings(config.NICE_CAMERA)
    if len(sys.argv) > 1:
        sys.exit("client.py takes no arguments - edit config.py")
    return run_camera()


if __name__ == "__main__":
    sys.exit(main())
