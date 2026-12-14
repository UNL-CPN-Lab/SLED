# Code written by Anthropic Claude, direction by Avhi Biswas (2026).
"""probe.py — is the server side up, and reachable on every slice?

The UDP workloads cannot tell you that for themselves. Raw UDP has no handshake
-- deliberately, because retransmits would hide exactly the loss we are here to
measure -- so a camera client pointed at a dead port sends happily for 120 s and
reports a perfect run with nothing delivered. That has wasted sessions.

So before a run, poke each server once and insist on an answer:

  telemetry :9000  echoes every datagram, so one round trip proves both that
                   the server is alive AND that this slice carries traffic end
                   to end. This is the strongest probe we have.
  camera    :9100  replies per SERVER_REPLY_MODE. With summary or annotated, a
                   one-chunk image comes back. With "none" there is nothing to
                   wait for and this can only be a send test.
  lidar     :9200  and message log :9300 echo a payload carrying the probe id, so one
                   round trip proves the server and the slice (not counted in their results).
  iperf     :5200  TCP, so simply connecting proves a listener. We connect and
                   close without running a test, so the single-session server
                   stays free for the real client.

Each probe leaves by the same tunnel its workload will use, so a pass means that
slice really carries data -- not just that a server exists somewhere.

Takes no arguments; everything comes from config.py. client.sh runs this first
and starts nothing if it fails.
"""
import os
import socket
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config                        # noqa: E402
from common import protocol          # noqa: E402


def probe_telemetry(host, port, device, timeout_s):
    """Send one telemetry datagram and wait for the echo. A full round trip."""
    sock = protocol.make_udp_socket(bind_device=device)
    sock.settimeout(timeout_s)
    try:
        sent_at = time.time_ns()
        sock.sendto(protocol.pack_telemetry(0, sent_at, b"probe"), (host, port))
        data, _addr = sock.recvfrom(4096)
        if protocol.parse_telemetry_reply(data) is None:
            return False, "reply too short to be an echo"
        return True, "echo in {:.1f} ms".format((time.time_ns() - sent_at) / 1e6)
    except socket.timeout:
        return False, "no echo within {:.0f}s".format(timeout_s)
    except OSError as error:
        return False, str(error)
    finally:
        sock.close()


def probe_camera(host, port, device, timeout_s, expect_reply):
    """Send a one-chunk image and, if the server replies, wait for it."""
    sock = protocol.make_udp_socket(bind_device=device)
    sock.settimeout(timeout_s)
    try:
        # A tiny non-JPEG blob. It will fail to decode, which is fine: we are
        # asking whether the server answers, not whether it can see anything.
        for datagram in protocol.build_datagrams(0xFFFFFF, b"probe" * 8):
            sock.sendto(datagram, (host, port))
        if not expect_reply:
            return True, "sent (SERVER_REPLY_MODE none: cannot confirm receipt)"
        started = time.time()
        while time.time() - started < timeout_s:
            data, _addr = sock.recvfrom(65535)
            if protocol.parse_summary_reply(data) is not None:
                return True, "summary reply in {:.1f} ms".format((time.time() - started) * 1e3)
            if protocol.parse_chunk(data)["ok"]:
                return True, "annotated reply in {:.1f} ms".format((time.time() - started) * 1e3)
        return False, "no reply within {:.0f}s".format(timeout_s)
    except socket.timeout:
        return False, "no reply within {:.0f}s".format(timeout_s)
    except OSError as error:
        return False, str(error)
    finally:
        sock.close()


def probe_iperf(host, port, device, timeout_s):
    """Just connect. Running a real test would use up the single session the
    actual client needs."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout_s)
    try:
        if device:
            sock.bind((protocol.address_of_interface(device), 0))
        sock.connect((host, port))
        return True, "listener accepted a connection"
    except (socket.timeout, OSError) as error:
        return False, str(error)
    finally:
        sock.close()


def probe_payload(host, port, device, timeout_s, expect_echo, pool_dir):
    """LiDAR / Message Log: check the payload pool exists, then send one small payload with the probe id and wait for
    its echo. The server echoes a probe even with echo off, but does not count it."""
    if not os.path.isdir(pool_dir) or not any(not n.startswith(".") for n in os.listdir(pool_dir)):
        return False, "no payloads in {} - run python3 common/make_pools.py (on the host)".format(pool_dir)
    sock = protocol.make_udp_socket(bind_device=device)
    sock.settimeout(timeout_s)
    probe_id = 0xFFFFFF                          # common/payload_stream.PROBE_ID
    try:
        for datagram in protocol.build_datagrams(probe_id, b"probe" * 8):
            sock.sendto(datagram, (host, port))
        started = time.time()
        while time.time() - started < timeout_s:
            data, _addr = sock.recvfrom(65535)
            parsed = protocol.parse_chunk(data)
            if parsed["ok"] and parsed["image_id"] == probe_id:
                return True, "echo in {:.1f} ms".format((time.time() - started) * 1e3)
        return False, "no echo within {:.0f}s".format(timeout_s)
    except socket.timeout:
        return False, "no echo within {:.0f}s".format(timeout_s)
    except OSError as error:
        return False, str(error)
    finally:
        sock.close()


def describe(device):
    if not device:
        return "default route"
    try:
        return "{} [{}]".format(device, protocol.address_of_interface(device))
    except OSError:
        return "{} [NO ADDRESS]".format(device)


def main():
    if len(sys.argv) > 1:
        sys.exit("probe.py takes no arguments - edit config.py")
    host = config.CORE
    timeout = config.PROBE_TIMEOUT_S
    every = {      # app folder -> (label, port, tunnel, check); only the apps in config.APPS are probed
        "telemetry": ("telemetry", config.TELEMETRY_PORT, config.TELEMETRY_TUNNEL,
                      lambda: probe_telemetry(host, config.TELEMETRY_PORT, config.TELEMETRY_TUNNEL, timeout)),
        "video_analytics": ("video analytics", config.CAMERA_PORT, config.CAMERA_TUNNEL,
                            lambda: probe_camera(host, config.CAMERA_PORT, config.CAMERA_TUNNEL, timeout,
                                                 config.SERVER_REPLY_MODE != "none")),
        "bulk_transfer": ("bulk transfer", config.IPERF_PORT, config.IPERF_TUNNEL,
                          lambda: probe_iperf(host, config.IPERF_PORT, config.IPERF_TUNNEL, timeout)),
        "lidar": ("lidar", config.LIDAR_PORT, config.LIDAR_TUNNEL,
                  lambda: probe_payload(host, config.LIDAR_PORT, config.LIDAR_TUNNEL, timeout, config.LIDAR_ECHO,
                                        config.LIDAR_POOL)),
        "message_log": ("message log", config.MESSAGE_PORT, config.MESSAGE_TUNNEL,
                        lambda: probe_payload(host, config.MESSAGE_PORT, config.MESSAGE_TUNNEL, timeout,
                                              config.MESSAGE_ECHO, config.MESSAGE_POOL)),
    }
    unknown = [a for a in config.APPS if a not in every]
    if unknown:
        print("APPS in config.py names apps the probe does not know: {}".format(", ".join(unknown)),
              file=sys.stderr)
        return 1
    checks = [every[a] for a in config.APPS]

    print("probing {} from the UE".format(host), flush=True)
    failures = 0
    for name, port, device, run_check in checks:
        ok, detail = run_check()
        print("  {:<16} :{:<5} via {:<26} {}  {}".format(
            name, port, describe(device), "OK  " if ok else "FAIL", detail), flush=True)
        if not ok:
            failures += 1

    if failures:
        print("\n{} of {} checks failed - do NOT start the run.".format(
            failures, len(checks)), file=sys.stderr)
        print("usual causes: server not started, camera server still loading its "
              "model, the PDU session for that slice is down, or a leftover "
              "iperf3 session holding the single-session server.", file=sys.stderr)
        return 1
    print("\nall {} slices answered - safe to start the run.".format(len(checks)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
