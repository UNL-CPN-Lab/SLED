"""
Robot telemetry sender — runs ON THE UE (Python 3.6.9 compatible).

Models a real mobile robot's telemetry: a consolidated multi-sensor JSON frame
(IMU accel/gyro/mag, fused orientation, pose/odometry, GPS, battery,
temperatures, per-motor state, system health) emitted at a steady rate over the
telemetry PDU-session (slice 2). The values are produced by a lightweight
kinematic model so the stream is plausibly time-correlated (a robot driving a
slow wander), not white noise.

Wire format is back-compatible with telemetry/server.py (the UDP echo server):
    bytes [0:8]   = sequence            (big-endian uint64)
    bytes [8:16]  = t_send wallclock ns (big-endian uint64)
    bytes [16:N]  = the JSON telemetry frame (UTF-8)   <- the realistic payload
The server echoes the whole datagram back (stamping its t_recv into [16:24] of
the FIRST 24 bytes only when the legacy binary path is used; here it just bounces
the body), so we measure round-trip latency + loss exactly as before — but now
each packet is a real, variably-sized robot telemetry frame.

Usage (inside the UE container), telemetry on slice 2:
    python3 robot_telemetry_sender.py --rate-hz 50 --duration 30 \\
        --host 10.56.2.1 --port 9000 --bind-dev oaitun_ue1p2 \\
        --csv /tmp/robottel_<tag>.csv --tag C_slice
"""

import argparse
import json
import math
import os
import random
import socket
import struct
import sys
import threading
import time


HDR = struct.Struct(">QQ")  # seq, t_send_ns


def now_ns():
    return int(time.time() * 1e9)


def percentile(sorted_vals, p):
    if not sorted_vals:
        return 0.0
    k = (len(sorted_vals) - 1) * p
    f = int(k)
    c = min(f + 1, len(sorted_vals) - 1)
    if f == c:
        return float(sorted_vals[f])
    return float(sorted_vals[f] + (sorted_vals[c] - sorted_vals[f]) * (k - f))


class RobotModel:
    """Kinematic + multi-sensor model. The continuous robot state advances every
    step, but each SENSOR publishes a fresh reading only at its OWN rate; the
    consolidated frame (sent at the frame rate) carries the latest published
    value of each sensor, with `age_ms` = how stale that reading is at send time.
    So a frame at 50 Hz shows IMU age ~0, GPS age 0-100 ms, temps age 0-1000 ms."""

    # per-sensor publish rates (Hz) — what each sensor's driver actually emits at
    RATES_HZ = {
        "imu": 200.0, "orientation": 100.0, "pose": 50.0, "gps": 10.0,
        "battery": 2.0, "temps": 1.0, "motors": 50.0, "system": 1.0,
    }
    ORDER = ["imu", "orientation", "pose", "gps", "battery", "temps", "motors", "system"]

    def __init__(self, robot_id="ugv-01", seed=None, rates=None):
        self.id = robot_id
        self.rng = random.Random(seed)
        self.t = 0.0
        # pose / kinematics (x east, y north, z up; yaw from north)
        self.x = 0.0; self.y = 0.0; self.z = 0.0
        self.yaw = 0.0; self.roll = 0.0; self.pitch = 0.0
        self.speed = 0.8; self.yaw_rate = 0.0
        self._vx = 0.0; self._vy = 0.0
        # slow-changing health state
        self.batt_v = 25.2; self.batt_pct = 100.0
        self.cpu_c = 48.0; self.amb_c = 23.0
        self.motor_c = [38.0, 38.0, 38.0, 38.0]
        # home GPS fix (Lincoln, NE) + ENU->geo scale
        self.lat0 = 40.8136; self.lon0 = -96.7026; self.alt0 = 362.0
        self._deg_per_m_lat = 1.0 / 111320.0
        self._deg_per_m_lon = 1.0 / (111320.0 * math.cos(math.radians(self.lat0)))
        # per-sensor publish state
        self.rates = dict(self.RATES_HZ)
        if rates:
            self.rates.update(rates)
        self._period = {k: 1.0 / v for k, v in self.rates.items()}
        self._last_pub = {k: -1e9 for k in self.rates}
        self._latched = {k: None for k in self.rates}   # name -> (value_dict, t_pub_ns)
        self.pub_counts = {k: 0 for k in self.rates}

    def _n(self, sigma):
        return self.rng.gauss(0.0, sigma)

    def step(self, dt):
        # --- advance continuous kinematics every step ---
        self.t += dt
        self.yaw_rate = 0.35 * math.sin(self.t * 0.25) + self._n(0.02)
        self.speed = 0.8 + 0.3 * math.sin(self.t * 0.13) + self._n(0.01)
        self.yaw = (self.yaw + self.yaw_rate * dt) % (2 * math.pi)
        self.roll = 0.03 * math.sin(self.t * 1.7) + self._n(0.005)
        self.pitch = 0.04 * math.sin(self.t * 1.1) + self._n(0.005)
        self._vx = self.speed * math.sin(self.yaw)
        self._vy = self.speed * math.cos(self.yaw)
        self.x += self._vx * dt; self.y += self._vy * dt
        self.batt_pct = max(0.0, self.batt_pct - dt * (0.02 + 0.01 * self.speed))
        self.batt_v = 21.0 + 4.2 * (self.batt_pct / 100.0) + self._n(0.01)
        load = 0.4 + 0.5 * abs(self.speed)
        self.cpu_c += dt * (0.5 * (50 + 25 * load - self.cpu_c)) + self._n(0.05)
        self.amb_c += dt * (0.1 * (23 - self.amb_c)) + self._n(0.02)
        for i in range(4):
            self.motor_c[i] += dt * (0.4 * (36 + 30 * load + 2 * i - self.motor_c[i])) + self._n(0.05)
        # --- publish each sensor only when its own period has elapsed (latch reading + time) ---
        for name in self.ORDER:
            if self.t - self._last_pub[name] >= self._period[name] - 1e-3:  # 1ms tol absorbs frame jitter
                self._latched[name] = (self._read(name), now_ns())
                self._last_pub[name] = self.t
                self.pub_counts[name] += 1

    def _read(self, name):
        """Sample sensor `name` from the current continuous state."""
        if name == "imu":
            g = 9.81
            return {"accel_mps2": [round(g * math.sin(self.pitch) + self._n(0.05), 4),
                                   round(-g * math.sin(self.roll) + self._n(0.05), 4),
                                   round(g * math.cos(self.roll) * math.cos(self.pitch) + self._n(0.08), 4)],
                    "gyro_rps": [round(self._n(0.01), 5), round(self._n(0.01), 5),
                                 round(self.yaw_rate + self._n(0.01), 5)],
                    "mag_uT": [round(22.0 * math.cos(self.yaw) + self._n(0.3), 3),
                               round(-22.0 * math.sin(self.yaw) + self._n(0.3), 3),
                               round(41.0 + self._n(0.3), 3)],
                    "temp_c": round(self.cpu_c - 6 + self._n(0.1), 2)}
        if name == "orientation":
            cy, sy = math.cos(self.yaw / 2), math.sin(self.yaw / 2)
            cr, sr = math.cos(self.roll / 2), math.sin(self.roll / 2)
            cp, sp = math.cos(self.pitch / 2), math.sin(self.pitch / 2)
            return {"roll_rad": round(self.roll, 5), "pitch_rad": round(self.pitch, 5),
                    "yaw_rad": round(self.yaw, 5),
                    "quat_wxyz": [round(cr * cp * cy + sr * sp * sy, 5),
                                  round(sr * cp * cy - cr * sp * sy, 5),
                                  round(cr * sp * cy + sr * cp * sy, 5),
                                  round(cr * cp * sy - sr * sp * cy, 5)]}
        if name == "pose":
            return {"xyz_m": [round(self.x, 3), round(self.y, 3), round(self.z, 3)],
                    "vel_mps": [round(self._vx, 3), round(self._vy, 3), 0.0],
                    "yaw_rate_rps": round(self.yaw_rate, 4)}
        if name == "gps":
            return {"lat": round(self.lat0 + self.y * self._deg_per_m_lat, 7),
                    "lon": round(self.lon0 + self.x * self._deg_per_m_lon, 7),
                    "alt_m": round(self.alt0 + self.z + self._n(0.2), 2),
                    "fix": 3, "sats": 11 + self.rng.randint(0, 3),
                    "hdop": round(0.7 + self._n(0.05), 2)}
        if name == "battery":
            return {"voltage_v": round(self.batt_v, 3),
                    "current_a": round(2.0 + 4.0 * self.speed + self._n(0.05), 3),
                    "soc_pct": round(self.batt_pct, 2),
                    "temp_c": round(30 + 0.05 * (100 - self.batt_pct) + self._n(0.1), 2)}
        if name == "temps":
            return {"cpu": round(self.cpu_c, 2), "ambient": round(self.amb_c, 2),
                    "motors": [round(m, 2) for m in self.motor_c]}
        if name == "motors":
            return {"units": [{"rpm": int(900 + 300 * self.speed + self._n(15)),
                               "current_a": round(0.8 + 1.5 * self.speed + self._n(0.05), 3)}
                              for _ in range(4)]}
        if name == "system":
            return {"cpu_pct": round(30 + 25 * abs(self.speed) + self._n(2), 1),
                    "mem_pct": round(58 + self._n(1.5), 1), "uptime_s": int(self.t),
                    "status": "OK" if self.batt_pct > 15 else "LOW_BATT"}
        return {}

    def telemetry(self, seq):
        """Consolidated frame: latest published value of each sensor + its age_ms."""
        now = now_ns()
        frame = {"seq": seq, "id": self.id, "t_robot_ns": now}
        for name in self.ORDER:
            latched = self._latched[name]
            if latched is None:
                continue
            val, t_pub_ns = latched
            entry = dict(val)
            entry["age_ms"] = round((now - t_pub_ns) / 1e6, 1)  # staleness at send time
            frame[name] = entry
        return frame


class EchoSender:
    def __init__(self, host, port, bind_dev=None):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        if bind_dev:  # SO_BINDTODEVICE: route via the slice iface under host netns
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, bind_dev.encode())
        self.sock.settimeout(0.05)
        self.sock.connect((host, port))
        self.send_times = {}
        self.results = {}            # seq -> (t_send_ns, t_local_recv_ns, size)
        self.lock = threading.Lock()
        self.stop_evt = threading.Event()
        self.rx = threading.Thread(target=self._rx_loop, daemon=True)
        self.rx.start()

    def _rx_loop(self):
        while not self.stop_evt.is_set():
            try:
                data, _ = self.sock.recvfrom(8192)
            except socket.timeout:
                continue
            except OSError:
                return
            t_recv = now_ns()
            if len(data) < 16:
                continue
            seq, t_send_ns = HDR.unpack(data[:16])
            with self.lock:
                self.results[seq] = (t_send_ns, t_recv, len(data))

    def send(self, seq, payload_bytes):
        t_send_ns = now_ns()
        pkt = HDR.pack(seq, t_send_ns) + payload_bytes
        with self.lock:
            self.send_times[seq] = t_send_ns
        try:
            self.sock.send(pkt)
            return len(pkt), None
        except OSError as e:
            return 0, e

    def close(self):
        self.stop_evt.set()
        try:
            self.sock.close()
        except OSError:
            pass
        self.rx.join(timeout=1.0)


def run(args):
    model = RobotModel(robot_id=args.robot_id, seed=args.seed)
    s = EchoSender(args.host, args.port, bind_dev=(args.bind_dev or None))
    period = 1.0 / args.rate_hz
    print("[{}] robot telemetry -> {}:{}  rate={}Hz duration={}s dev={}".format(
        args.tag, args.host, args.port, args.rate_hz, args.duration,
        args.bind_dev or "-"), flush=True)

    t0 = time.time(); next_t = t0; seq = 0
    sizes = []; n_send_err = 0; last_step = t0
    while time.time() - t0 < args.duration:
        sleep_for = next_t - time.time()
        if sleep_for > 0:
            time.sleep(sleep_for)
        now = time.time()
        model.step(max(now - last_step, 1e-4)); last_step = now
        frame = model.telemetry(seq)
        payload = json.dumps(frame, separators=(",", ":")).encode("utf-8")
        n, err = s.send(seq, payload)
        if err is not None:
            n_send_err += 1
        else:
            sizes.append(n)
        seq += 1
        next_t += period

    n_sent = seq
    drain = time.time() + args.recv_timeout
    while time.time() < drain:
        with s.lock:
            if len(s.results) >= n_sent:
                break
        time.sleep(0.02)

    rtts = []; rows = []
    with s.lock:
        for i in range(n_sent):
            t_send = s.send_times.get(i, 0)
            ent = s.results.get(i)
            if ent is None:
                rows.append((i, t_send, 0, 0, 1))
            else:
                _, t_recv, sz = ent
                rtts.append(t_recv - t_send)
                rows.append((i, t_send, t_recv, sz, 0))
    s.close()

    n_recv = len(rtts); n_lost = n_sent - n_recv
    loss_pct = (n_lost / n_sent * 100) if n_sent else 0
    rtts_ms = sorted(r / 1e6 for r in rtts)
    dur = time.time() - t0
    mean_sz = (sum(sizes) / len(sizes)) if sizes else 0
    bitrate_kbps = (sum(sizes) * 8 / dur / 1000) if dur else 0

    summary = {
        "tag": args.tag, "host": args.host, "port": args.port,
        "rate_hz": args.rate_hz, "duration_s": round(dur, 3),
        "sent": n_sent, "recv": n_recv, "lost": n_lost,
        "send_err": n_send_err, "loss_pct": round(loss_pct, 3),
        "mean_pkt_B": round(mean_sz, 1), "uplink_kbps": round(bitrate_kbps, 1),
        "field_update_hz": ({k: round(c / dur, 1) for k, c in model.pub_counts.items()}
                            if dur else {}),
        "rtt_ms": {
            "min": round(rtts_ms[0], 3) if rtts_ms else 0,
            "p50": round(percentile(rtts_ms, 0.5), 3),
            "p95": round(percentile(rtts_ms, 0.95), 3),
            "p99": round(percentile(rtts_ms, 0.99), 3),
            "max": round(rtts_ms[-1], 3) if rtts_ms else 0,
            "mean": round(sum(rtts_ms) / len(rtts_ms), 3) if rtts_ms else 0,
        },
    }
    print("[{}] sent={} recv={} lost={} ({:.2f}%) pkt~{:.0f}B {:.0f}kbps "
          "rtt_ms p50={} p95={} p99={} max={}".format(
              args.tag, n_sent, n_recv, n_lost, loss_pct, mean_sz, bitrate_kbps,
              summary["rtt_ms"]["p50"], summary["rtt_ms"]["p95"],
              summary["rtt_ms"]["p99"], summary["rtt_ms"]["max"]), flush=True)

    if args.csv:
        os.makedirs(os.path.dirname(args.csv) or ".", exist_ok=True)
        with open(args.csv, "w") as f:
            f.write("seq,t_send_ns,t_local_recv_ns,size_back,lost\n")
            for row in rows:
                f.write(",".join(str(x) for x in row) + "\n")
        print("[{}] csv -> {}".format(args.tag, args.csv), flush=True)

    print("SUMMARY " + json.dumps(summary), flush=True)
    return 0


def main():
    ap = argparse.ArgumentParser(description="Realistic multi-sensor robot telemetry over UDP")
    ap.add_argument("--host", default="10.56.2.1", help="telemetry server (slice2 gw)")
    ap.add_argument("--port", type=int, default=9000)
    ap.add_argument("--rate-hz", type=float, default=50.0, help="telemetry frame rate")
    ap.add_argument("--duration", type=float, default=30.0)
    ap.add_argument("--recv-timeout", type=float, default=2.0)
    ap.add_argument("--bind-dev", default="", help="slice iface, e.g. oaitun_ue1p2 (host netns)")
    ap.add_argument("--robot-id", default="ugv-01")
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--csv", default="")
    ap.add_argument("--tag", default="robot_tel")
    # one-shot preview of a single frame (no network), for inspection
    ap.add_argument("--print-sample", action="store_true",
                    help="print one telemetry JSON frame and exit")
    args = ap.parse_args()

    if args.print_sample:
        m = RobotModel(robot_id=args.robot_id, seed=args.seed)
        m.step(0.02)
        frame = m.telemetry(0)
        body = json.dumps(frame, separators=(",", ":")).encode("utf-8")
        print(json.dumps(frame, indent=2))
        print("\n# packet body = {} bytes  (+16 B header)  "
              "=> at {} Hz ~= {:.1f} kbps uplink".format(
                  len(body), args.rate_hz, len(body) * 8 * args.rate_hz / 1000))
        return 0

    return run(args)


if __name__ == "__main__":
    sys.exit(main())
