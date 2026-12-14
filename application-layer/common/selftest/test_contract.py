# Code written by Anthropic Claude, direction by Avhi Biswas (2026).
"""test_contract.py — proof that v2 emits what the original emitted.

The whole v2 rewrite rests on one promise: the numbers coming out are the same,
so every harness script, postprocess_metrics.py, and every result already in
finalpaper/ stays valid. This test is that promise, checked.

It drives the gateway with a CRAFTED datagram pattern whose every count is
known in advance -- so many good chunks, so many dropped, so many duplicated,
so many malformed -- and asserts the SUMMARY JSON reports exactly that,
including the p**N arithmetic. The expected values are the same ones the original's
selftest asserts (app_layer/udp_yolo/selftest/test_udp_measurement.py).

No GPU and no radio: it runs the server with tier "none", which skips decode and
inference entirely, so the measurement path is exercised on its own.

    python3 selftest/test_contract.py
"""
import json
import os
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))   # app_layer/
sys.path.insert(0, ROOT)

from common import protocol            # noqa: E402

PORT = int(os.environ.get("V2_SELFTEST_PORT", "9198"))

# The crafted pattern.
N_IMAGES = 16
CHUNKS_PER_IMAGE = 10
PAYLOAD_LEN = 100
N_INCOMPLETE = 5        # one chunk withheld from each of these
N_DUPLICATE = 5
N_MALFORMED = 3

# One extra image whose chunks are all DIFFERENT sizes (100,110,...,190). With
# uniform payloads a per-image byte error and a per-chunk one look identical,
# so this is the image that tells them apart. It still has 10 chunks, which
# keeps mean_chunks_per_image at exactly 10.0 and the p**N check clean.
VARIED_IMAGE_ID = 100
VARIED_LENGTHS = [100 + 10 * i for i in range(CHUNKS_PER_IMAGE)]
VARIED_BYTES = sum(VARIED_LENGTHS)                                # 1450

TOTAL_IMAGES = N_IMAGES + 1                                       # 17
EXPECTED_EXPECTED = TOTAL_IMAGES * CHUNKS_PER_IMAGE               # 170
EXPECTED_UNIQUE = EXPECTED_EXPECTED - N_INCOMPLETE                # 165
EXPECTED_COMPLETE = TOTAL_IMAGES - N_INCOMPLETE                   # 12
EXPECTED_BYTES = (N_IMAGES * CHUNKS_PER_IMAGE - N_INCOMPLETE) * PAYLOAD_LEN \
                 + VARIED_BYTES                                   # 16950
EXPECTED_DATAGRAMS = EXPECTED_UNIQUE + N_DUPLICATE + N_MALFORMED  # 173

IMAGE_TIMEOUT = 2.0
SUMMARY_IDLE = 4.0


def start_gateway(log_dir):
    """Run the real camera server as a subprocess. It takes no arguments, so
    the test makes a copy of the tree with a config.py edited for the test:
    a free port, no GPU (transfer-only), no replies, short timeouts."""
    import shutil
    tree = os.path.join(log_dir, "v2")
    shutil.copytree(ROOT, tree, ignore=shutil.ignore_patterns("selftest", "__pycache__", "server_log*", "docker", "data", "data_640", "results", "runs",
                                                         "pools", "models", "ns_ss", "Archive", "paper_harness", "rig",
                                                         "continual_learning", "iq_streaming", "digital_twin"))
    settings = {
        "CAMERA_PORT": PORT,
        "SERVER_REPLY_MODE": "none",
        "CAMERA_SERVER_TIER": "none",
        "CAMERA_SERVER_LOG": os.path.join(log_dir, "gateway.log"),
        "CAMERA_SERVER_IMAGE_TIMEOUT_S": IMAGE_TIMEOUT,
        "CAMERA_SERVER_SUMMARY_IDLE_S": SUMMARY_IDLE,
    }
    with open(os.path.join(tree, "config.py"), "a") as handle:
        handle.write("\n# --- selftest overrides ---\n")
        for name, value in settings.items():
            handle.write("{} = {!r}\n".format(name, value))
    command = [sys.executable, "-u", os.path.join(tree, "apps", "video_analytics", "server.py")]
    return subprocess.Popen(command, cwd=tree,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            universal_newlines=True)


def wait_for_line(process, needle, timeout_s):
    """Read the gateway's output until a line contains `needle`."""
    deadline = time.time() + timeout_s
    collected = []
    while time.time() < deadline:
        line = process.stdout.readline()
        if not line:
            break
        collected.append(line)
        if needle in line:
            return line, collected
    raise AssertionError("never saw {!r}. output so far:\n{}".format(
        needle, "".join(collected)))


def send_pattern(sock, dest):
    """Send the crafted traffic. Returns nothing; the counts are the constants
    at the top of this file."""
    payload = b"\xab" * PAYLOAD_LEN
    sent_datagrams = []

    for image_id in range(N_IMAGES):
        # The first N_INCOMPLETE images are missing their last chunk, so they
        # can never be reassembled and must show up as timeouts.
        withhold_last = image_id < N_INCOMPLETE
        for chunk_idx in range(CHUNKS_PER_IMAGE):
            if withhold_last and chunk_idx == CHUNKS_PER_IMAGE - 1:
                continue
            datagram = protocol.pack_chunk(image_id, chunk_idx,
                                           CHUNKS_PER_IMAGE, payload)
            sock.sendto(datagram, dest)
            sent_datagrams.append(datagram)
            time.sleep(0.001)          # keep the kernel buffer out of it

    # The varied-size image: every chunk a different length.
    for chunk_idx, length in enumerate(VARIED_LENGTHS):
        sock.sendto(protocol.pack_chunk(VARIED_IMAGE_ID, chunk_idx,
                                        CHUNKS_PER_IMAGE, b"\xcd" * length),
                    dest)
        time.sleep(0.001)

    # Duplicates: chunks the server has already accepted.
    for datagram in sent_datagrams[:N_DUPLICATE]:
        sock.sendto(datagram, dest)
        time.sleep(0.001)

    # Malformed: a zero chunk count fails the validity rules.
    for i in range(N_MALFORMED):
        sock.sendto(protocol.pack_chunk(9000 + i, 0, 0, payload), dest)
        time.sleep(0.001)


def check(label, got, want):
    if got != want:
        raise AssertionError("{}: got {!r}, want {!r}".format(label, got, want))
    print("  ok  {:<28} {}".format(label, got))


def close_to(label, got, want, tolerance):
    if got is None or abs(got - want) > tolerance:
        raise AssertionError("{}: got {!r}, want ~{!r}".format(label, got, want))
    print("  ok  {:<28} {}".format(label, got))


def main():
    import tempfile
    log_dir = tempfile.mkdtemp(prefix="v2_selftest_")
    process = start_gateway(log_dir)
    try:
        wait_for_line(process, "UDP YOLO listening", 20)
        print("gateway up on :{}".format(PORT))

        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        send_pattern(sock, ("127.0.0.1", PORT))
        sock.close()
        print("sent {} datagrams ({} unique inc. one varied-size image, "
              "{} dup, {} malformed)".format(
                  EXPECTED_DATAGRAMS, EXPECTED_UNIQUE, N_DUPLICATE,
                  N_MALFORMED))

        line, _ = wait_for_line(process, "SUMMARY {",
                                SUMMARY_IDLE + IMAGE_TIMEOUT + 20)
        tree = json.loads(line.split("SUMMARY ", 1)[1])

        net = tree["network"]
        app = tree["application"]

        print("\n[network]")
        check("datagrams_received", net["datagrams_received"], EXPECTED_DATAGRAMS)
        check("chunks_expected", net["chunks_expected"], EXPECTED_EXPECTED)
        check("chunks_received_unique", net["chunks_received_unique"], EXPECTED_UNIQUE)
        check("duplicate_chunks", net["duplicate_chunks"], N_DUPLICATE)
        check("malformed_chunks", net["malformed_chunks"], N_MALFORMED)
        # Uniform chunks plus one image of ten different-sized chunks: this
        # only adds up if bytes are counted per chunk, not per image.
        check("bytes_received", net["bytes_received"], EXPECTED_BYTES)
        close_to("chunk_delivery_ratio", net["chunk_delivery_ratio"],
                 EXPECTED_UNIQUE / float(EXPECTED_EXPECTED), 1e-6)
        if net["kernel_udp_drops_source"] not in ("SO_RXQ_OVFL", "/proc/net/udp"):
            raise AssertionError("no kernel drop source: {!r}".format(
                net["kernel_udp_drops_source"]))
        print("  ok  {:<28} {}".format("kernel_udp_drops_source",
                                       net["kernel_udp_drops_source"]))

        print("\n[application]")
        check("images_seen", app["images_seen"], TOTAL_IMAGES)
        check("images_completed", app["images_completed"], EXPECTED_COMPLETE)
        check("images_timeout", app["images_timeout"], N_INCOMPLETE)
        check("images_inflight", app["images_inflight"], 0)
        close_to("mean_chunks_per_image", app["mean_chunks_per_image"],
                 float(CHUNKS_PER_IMAGE), 1e-6)

        # The whole reason this server exists: does chunk loss explain the
        # frame collapse? predicted = p ** N, observed = completed / seen.
        p = EXPECTED_UNIQUE / float(EXPECTED_EXPECTED)
        close_to("predicted_frame_ratio", app["predicted_frame_ratio"],
                 p ** CHUNKS_PER_IMAGE, 1e-4)
        close_to("observed_frame_ratio", app["observed_frame_ratio"],
                 EXPECTED_COMPLETE / float(TOTAL_IMAGES), 1e-6)

        print("\n[contract]")
        check("kind", tree["kind"], "udp_yolo_run_summary")
        for field in ("duration_s", "reason", "t_end", "per_source"):
            if field not in tree:
                raise AssertionError("SUMMARY is missing {!r}".format(field))
        print("  ok  {:<28} {}".format("top-level fields",
                                       "duration_s reason t_end per_source"))
        for field in ("service_ema_ms", "queue_budget_ms"):
            if field not in tree["gpu"]:
                raise AssertionError("gpu is missing {!r}".format(field))
        print("  ok  {:<28} {}".format("gpu.service_ema_ms/budget", "present"))

        # per_source keys on source IP, which is how a slice is attributed.
        if "127.0.0.1" not in tree["per_source"]:
            raise AssertionError("per_source missing the sending IP: {}".format(
                list(tree["per_source"])))
        source = tree["per_source"]["127.0.0.1"]
        check("per_source images_completed",
              source["application"]["images_completed"], EXPECTED_COMPLETE)

        print("\nPASS - the camera server counted the pattern exactly.")
        return 0
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()


if __name__ == "__main__":
    sys.exit(main())
