# Code written by Anthropic Claude, direction by Avhi Biswas (2026).
"""apps/telemetry/client.py — the telemetry workload (SD3), run from the UE.

    Sensor simulation
          ↓
    Telemetry frame        latest value of each sensor + how old it is
          ↓
    UDP packet             16-byte header (seq, send time) + frame as JSON
          ↓
    Network slice          chosen by which tunnel interface we send from
          ↓
    Echo server            apps/telemetry/server.py sends every packet straight back
          ↓
    RTT / loss metrics     matched by seq, timed by this machine's clock only

WHAT THE TRAFFIC LOOKS LIKE. A ~700-byte packet, 50 times a second. Inside it
is a fake robot's status: eight sensors that each update at their own rate
(IMU fast, GPS ten times a second, battery twice a second). Every packet
carries the LATEST reading from each sensor plus age_ms -- how old that
reading was when the packet went out. That is what real robot telemetry looks
like on the wire, which is why it is more than a block of padding.

The robot itself is deliberately simple: it drives in a slow arc so the
numbers change. The point is realistic traffic, not vehicle physics.

Runs with no arguments; every setting is in config.py. The one flag,
--print-sample, shows a frame and exits.  stdlib only, Python 3.7 or newer.
"""
import argparse
import json
import math
import os
import random
import socket
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))   # app_layer/

import config                                  # noqa: E402
from common import experiment_log, metrics, protocol   # noqa: E402


# =============================================================================
# 1. The simulated robot
# =============================================================================

# How often each sensor produces a new reading. A sensor faster than the send
# rate is simply fresh in every packet; slower ones show their real staleness.
SENSOR_RATE_HZ = {
    "imu": 200, "orientation": 100, "pose": 50, "gps": 10,
    "battery": 2, "temps": 1, "motors": 50, "system": 1,
}

# Lincoln, Nebraska: where the field trials are.
HOME_LAT = 40.820
HOME_LON = -96.700


def create_robot(robot_id="ugv-01"):
    """All of the robot's state, in one dict."""
    return {
        "id": robot_id,
        "rng": random.Random(),
        "x": 0.0, "y": 0.0, "heading": 0.0, "speed": 0.9,   # metres, radians, m/s
        "battery_pct": 87.0,
        # per sensor: its latest reading and when that reading was taken
        "sensors": dict((name, {"value": None, "read_at_ns": 0})
                        for name in SENSOR_RATE_HZ),
        "updates": dict((name, 0) for name in SENSOR_RATE_HZ),
    }


def move_robot(robot, dt_s):
    """Drive in a slow arc so position, heading and GPS keep changing."""
    robot["heading"] += 0.05 * dt_s
    robot["x"] += robot["speed"] * dt_s * math.cos(robot["heading"])
    robot["y"] += robot["speed"] * dt_s * math.sin(robot["heading"])
    robot["battery_pct"] = max(0.0, robot["battery_pct"] - 0.0008 * dt_s)


# One small function per sensor. Each returns one reading as a dict. They are
# kept boring on purpose -- to hook up the real robot, replace these.

def noise(robot, scale):
    return robot["rng"].gauss(0.0, scale)


def heading_deg(robot):
    return math.degrees(robot["heading"]) % 360.0


def read_imu(robot, uptime_s):
    return {"ax": round(noise(robot, 0.05), 4), "ay": round(noise(robot, 0.05), 4),
            "az": round(9.81 + noise(robot, 0.05), 4),
            "gx": round(noise(robot, 0.01), 4), "gy": round(noise(robot, 0.01), 4),
            "gz": round(0.05 + noise(robot, 0.01), 4)}


def read_orientation(robot, uptime_s):
    return {"roll": round(noise(robot, 0.5), 3), "pitch": round(noise(robot, 0.5), 3),
            "yaw": round(heading_deg(robot), 3)}


def read_pose(robot, uptime_s):
    return {"x": round(robot["x"], 3), "y": round(robot["y"], 3),
            "heading_deg": round(heading_deg(robot), 2),
            "speed_mps": round(robot["speed"] + noise(robot, 0.02), 3)}


def read_gps(robot, uptime_s):
    rng = robot["rng"]
    return {"lat": round(HOME_LAT + robot["y"] / 111000.0, 7),   # ~111 km per degree
            "lon": round(HOME_LON + robot["x"] / 85000.0, 7),
            "fix": 3, "sats": 12 + int(rng.random() * 3),
            "hdop": round(0.8 + rng.random() * 0.4, 2)}


def read_battery(robot, uptime_s):
    return {"pct": round(robot["battery_pct"], 2),
            "volts": round(24.0 * robot["battery_pct"] / 100.0 + 22.0, 2),
            "amps": round(6.0 + noise(robot, 0.4), 2)}


def read_temps(robot, uptime_s):
    return {"motor_c": round(41.0 + noise(robot, 1.2), 1),
            "driver_c": round(38.0 + noise(robot, 1.0), 1),
            "ambient_c": round(24.0 + noise(robot, 0.5), 1)}


def read_motors(robot, uptime_s):
    return {"fl": round(robot["speed"] + noise(robot, 0.03), 3),
            "fr": round(robot["speed"] + noise(robot, 0.03), 3),
            "rl": round(robot["speed"] + noise(robot, 0.03), 3),
            "rr": round(robot["speed"] + noise(robot, 0.03), 3)}


def read_system(robot, uptime_s):
    return {"uptime_s": round(uptime_s, 1),
            "cpu_pct": round(18.0 + noise(robot, 3.0), 1),
            "mem_pct": round(37.0 + noise(robot, 1.5), 1), "tiller": "UP"}


SENSOR_READERS = {
    "imu": read_imu, "orientation": read_orientation, "pose": read_pose,
    "gps": read_gps, "battery": read_battery, "temps": read_temps,
    "motors": read_motors, "system": read_system,
}


def update_sensors(robot, now_ns, uptime_s):
    """Take a fresh reading from every sensor that is due one.

    This is the sensor scheduling: each sensor has its own period, and only
    updates when that much time has passed since its last reading. Sensors
    that are not due keep their old value, which is what makes age_ms vary
    from sensor to sensor within one packet.
    """
    for name, hz in SENSOR_RATE_HZ.items():
        sensor = robot["sensors"][name]
        # 1 ms of slack: a 50 Hz sensor checked by a 50 Hz loop sees gaps of
        # 19.9 ms as often as 20.1 ms, and without slack it skips every short
        # one and ends up at ~38 Hz. (the original client had this too.)
        if now_ns - sensor["read_at_ns"] >= 1e9 / hz - 1e6:
            sensor["value"] = SENSOR_READERS[name](robot, uptime_s)
            sensor["read_at_ns"] = now_ns
            robot["updates"][name] += 1


def build_telemetry(robot, seq, now_ns, uptime_s):
    """The frame that goes on the wire: latest reading of each sensor, each
    stamped with age_ms = how old it is right now."""
    frame = {"robot_id": robot["id"], "seq": seq,
             "t_frame_ns": now_ns, "uptime_s": round(uptime_s, 2)}
    for name, sensor in robot["sensors"].items():
        reading = dict(sensor["value"])
        reading["age_ms"] = round((now_ns - sensor["read_at_ns"]) / 1e6, 1)
        frame[name] = reading
    return frame


# =============================================================================
# 2. Packets, sending, and catching the echoes
# =============================================================================

def encode_packet(seq, frame, sent_at_ns, pad_to_bytes):
    """Header (seq + send time, 16 bytes) then the frame as compact JSON.

    seq is how an echo is matched back to the packet it answers. We keep the current time
    inside the packet so the server can log it; RTT is
    computed from our the timestamp in sent_at.
    """
    body = json.dumps(frame, separators=(",", ":")).encode()
    return protocol.pack_telemetry(seq, sent_at_ns, body, pad_to_bytes)


def receive_echoes_until(sock, deadline, sent_at, rtt_ms, stop_when_all_back=False):
    """Listen for echoes until `deadline`. Returns how many times the kernel
    reported "port unreachable" (a dead server) while we were listening.

    This is where the sender spends the time between ticks. Instead of
    sleeping blind, it waits on the socket, so each echo is timestamped the
    instant it arrives -- that is the RTT measurement -- while the next send
    still goes out exactly on its tick. One thread, no locks.

    stop_when_all_back is only for the final drain after the last send: once
    every packet has been answered there is nothing left to wait for. During
    the run it must stay False, or the next send would fire early.
    """
    refused = 0
    while True:
        if stop_when_all_back and not sent_at:
            return refused
        remaining = deadline - time.time()
        if remaining <= 0:
            return refused
        sock.settimeout(remaining)
        try:
            data = sock.recv(65535)
        except socket.timeout:
            return refused
        except ConnectionRefusedError:
            # The connected socket is telling us the last send hit a closed
            # port. The socket is still fine; count it and keep listening.
            refused += 1
            continue
        except OSError:
            return refused
        reply = protocol.parse_telemetry_reply(data)
        if reply is None:
            continue
        sent_ns = sent_at.pop(reply["seq"], None)   # None: duplicate or unknown
        if sent_ns is not None:
            rtt_ms.append((time.monotonic_ns() - sent_ns) / 1e6)


# =============================================================================
# 3. Results
# =============================================================================

def report(sent, send_errors, total_bytes, rtt_ms, elapsed_s, robot):
    """Build the SUMMARY (the shape postprocess_metrics.py reads), print one
    line a human can read, then hand it to experiment_log to save and print."""
    received = len(rtt_ms)          # every matched echo gave exactly one RTT
    summary = metrics.telemetry_summary(
        tag=TAG, n_sent=sent, n_received=received,
        n_lost=max(0, sent - received), send_errors=send_errors,
        rtt_values_ms=rtt_ms,
        mean_size=(total_bytes / sent) if sent else 0.0,
        bitrate_kbps=total_bytes * 8 / elapsed_s / 1000,
        elapsed_s=elapsed_s,
        extra={"rate_hz": config.TELEMETRY_RATE_HZ,
               "per_sensor_updates": dict(robot["updates"])})
    rtt = summary["rtt_ms"]
    print("{}: sent={} recv={} lost={} ({:.2f}%) mean_size={:.0f}B "
          "{:.1f} kbit/s | rtt p50={:.2f} p95={:.2f} p99={:.2f} max={:.2f} ms".format(
              TAG, sent, received, summary["lost"], summary["loss_pct"],
              summary["mean_size_bytes"], summary["bitrate_kbps"],
              rtt["p50"], rtt["p95"], rtt["p99"], rtt["max"]), flush=True)
    experiment_log.save_summary("rm_tel.json", summary)


# =============================================================================
# 4. Main
# =============================================================================

TAG = "telem"       # this workload's label in the results


def print_sample_and_exit():
    """Show one frame and its size, for checking what goes on the wire."""
    robot = create_robot()
    now_ns = time.time_ns()
    update_sensors(robot, now_ns, 0.0)
    frame = build_telemetry(robot, 0, now_ns, 0.0)
    size = len(json.dumps(frame, separators=(",", ":")))
    print(json.dumps(frame, indent=2))
    print("\nframe is {} bytes; at {:.0f} Hz that is {:.1f} kbit/s".format(
        size, config.TELEMETRY_RATE_HZ, size * 8 * config.TELEMETRY_RATE_HZ / 1000))


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--print-sample", action="store_true",
                   help="print one frame and its size, then exit")
    if p.parse_args(argv).print_sample:
        print_sample_and_exit()
        return 0

    config.apply_cpu_settings(config.NICE_TELEMETRY)   # keep off the radio's cores

    # bind_device pins this socket's egress to one tunnel interface. The UE
    # has three (one per PDU session = one per slice); this is the choice.
    # The large receive buffer is insurance: echoes are only read between
    # ticks, so if this host is starved of CPU for a few seconds they queue
    # in the kernel, and the default ~200 kB holds only ~300 of them.
    sock = protocol.make_udp_socket(bind_device=config.TELEMETRY_TUNNEL,
                                    recv_buffer=4 << 20)
    # A connected UDP socket does two things a plain one cannot: the kernel
    # reports "port unreachable" back to us if the server is down (so a dead
    # server shows as send errors, not as a silently dead link), and it drops
    # datagrams from anyone other than the server.
    sock.connect((config.CORE, config.TELEMETRY_PORT))
    period_s = 1.0 / config.TELEMETRY_RATE_HZ

    robot = create_robot()
    sent_at = {}        # seq -> monotonic send time (ns); popped when its echo returns
    rtt_ms = []         # one entry per echo received
    csv_rows = []
    sent = send_errors = total_bytes = 0

    print("telemetry -> {}:{} at {:.0f} Hz for {:.0f}s via {}".format(
        config.CORE, config.TELEMETRY_PORT, config.TELEMETRY_RATE_HZ,
        config.DURATION_S, config.TELEMETRY_TUNNEL or "default route"), flush=True)

    started = time.time()
    last_tick = started
    seq = 0
    while time.time() < started + config.DURATION_S:
        now = time.time()
        now_ns = time.time_ns()
        uptime_s = now - started

        move_robot(robot, now - last_tick)                       # robot moves
        last_tick = now
        update_sensors(robot, now_ns, uptime_s)                  # sensors that are due
        frame = build_telemetry(robot, seq, now_ns, uptime_s)    # latest values + age_ms
        packet = encode_packet(seq, frame, now_ns,
                               config.TELEMETRY_PAD_BYTES)       # header + JSON

        sent_at[seq] = time.monotonic_ns()      # for RTT; immune to clock steps
        try:
            sock.send(packet)                                    # onto the slice
            sent += 1
            total_bytes += len(packet)
            csv_rows.append((seq, now_ns, len(packet)))
        except OSError:
            send_errors += 1
        seq += 1

        # Until the next tick: catch echoes as they arrive (that is the RTT).
        # Ticks are counted from the start, so one slow send does not push
        # every later packet late. "Port unreachable" reports count as send
        # errors -- the kernel delivers them on the next socket call, which
        # is usually this one rather than the send itself.
        send_errors += receive_echoes_until(sock, started + seq * period_s,
                                            sent_at, rtt_ms)

    # Give the last echoes time to come back. Under contention RTTs of over a
    # second have been seen; stop early once every packet is accounted for.
    send_errors += receive_echoes_until(sock, time.time() + config.TELEMETRY_DRAIN_S,
                                        sent_at, rtt_ms, stop_when_all_back=True)
    elapsed_s = time.time() - started

    if config.TELEMETRY_CSV:                  # the optional per-packet log
        experiment_log.save_csv(config.TELEMETRY_CSV, "seq,t_send_ns,size_bytes",
                                "{},{},{}", csv_rows)
    report(sent, send_errors, total_bytes, rtt_ms, elapsed_s, robot)
    sock.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
