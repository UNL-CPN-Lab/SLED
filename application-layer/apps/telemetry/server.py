# Code written by Anthropic Claude, direction by Avhi Biswas (2026).
"""apps/telemetry/server.py — the telemetry server (SD3).

    UE packet arrives      16-byte header (seq, UE send time) + JSON
          ↓
    stamp it               add OUR receive time -> 24-byte header
          ↓
    send it straight back  to whoever sent it
          ↓
    one CSV line           t_recv_ns, seq, t_send_ns, src_ip, src_port, size

That is the whole program. It echoes rather than just receives because the UE
wants a round-trip time and the two machines' clocks are not synchronised: the
UE put its own send time in the packet, so when it comes home the UE subtracts
using only its own clock. This server never needs to know the UE's time.

No queue, no threads, nothing dropped: telemetry is small and the point is
latency, so every packet is handled the instant it arrives.

Runs in the core container so the UE reaches it at CORE:TELEMETRY_PORT.
Takes no arguments; port and log path come from config.py.
"""
import os
import signal
import sys
import time
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))   # app_layer/

import config                        # noqa: E402
from common import protocol            # noqa: E402

REPORT_EVERY_S = 5.0                 # a rate line in the log, so you can see it is alive


def open_log(path):
    """Append-only CSV, one line per packet. The '#' banner marks each server
    start; readers use comment='#'."""
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    handle = open(path, "a", buffering=1)
    handle.write("# telemetry_echo start ts={}\n".format(
        datetime.now().isoformat(timespec="microseconds")))
    handle.write("t_recv_ns,seq,t_send_ns,src_ip,src_port,size\n")
    return handle


def make_reply(data, received_at_ns):
    """Same packet back, with our receive time inserted.

    The reply header is 24 bytes where the request's was 16: bytes 16-24 of
    the original are replaced by the receive time, and everything after byte
    24 is kept. That is the original server's exact behaviour, so an old client and this server
    still agree on the packet size.
    """
    request = protocol.parse_telemetry_request(data)
    if request is None:                          # too short to stamp: bounce it
        return data, 0, 0
    tail = data[24:] if len(data) >= 24 else b""
    reply = protocol.pack_telemetry_reply(request["seq"], request["t_send_ns"],
                                          received_at_ns, tail)
    return reply, request["seq"], request["t_send_ns"]


def main():
    sock = protocol.make_udp_socket(recv_buffer=8 << 20)
    sock.bind(("0.0.0.0", config.TELEMETRY_PORT))
    log = open_log(config.TELEMETRY_SERVER_LOG)
    def on_sigterm(_signum, _frame):    # docker stop sends SIGTERM; treat it like Ctrl-C
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, on_sigterm)

    print("telemetry echo listening on 0.0.0.0:{}".format(config.TELEMETRY_PORT),
          flush=True)

    packets = 0
    total_bytes = 0
    started = time.time()
    next_report = started + REPORT_EVERY_S

    try:
        while True:
            data, addr = sock.recvfrom(65535)
            received_at = time.time_ns()

            reply, seq, sent_at = make_reply(data, received_at)
            try:
                sock.sendto(reply, addr)
            except OSError as error:
                print("sendto {} failed: {}".format(addr, error),
                      file=sys.stderr, flush=True)

            # src_ip is the slice: the UPF masquerades, so SD3 arrives as 10.55.0.13.
            log.write("{},{},{},{},{},{}\n".format(
                received_at, seq, sent_at, addr[0], addr[1], len(data)))

            packets += 1
            total_bytes += len(data)
            if time.time() >= next_report:
                elapsed = time.time() - started
                print("  rx pkts={} bytes={} ({:.0f}s, {:.1f} pkt/s, {:.1f} kB/s)".format(
                    packets, total_bytes, elapsed, packets / elapsed,
                    total_bytes / elapsed / 1024), flush=True)
                next_report = time.time() + REPORT_EVERY_S
    except KeyboardInterrupt:
        print("\nshutdown", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
