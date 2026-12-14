#!/usr/bin/env python3
# Code written by Anthropic Claude, direction by Avhi Biswas (2026).
"""bulk_relay.py: carries the Bulk Transfer TCP stream from the core on to iperf3 on an HPC node.

    UE iperf3 -c CORE:IPERF_PORT --SD8--> core: this relay on 0.0.0.0:IPERF_PORT
                                                 |  every connection is copied byte for byte, both ways
                                                 v
                   docker host <tunnel port> --ssh -L--> HPC node: iperf3 -s (bulk_sink_job.slurm)

../server.py starts it inside the core container when BULK_SERVER_TIER is "hcc" or "nersc" (config.py), in place of
the local iperf3 server. iperf3's control and data connections both go through it, so the UE's iperf3 client and its
report (rm_ip.json, with --get-server-output) are unchanged; the rate it reports is now the rate that reached the
datacenter. Uplink and downlink (-R) both work.

    python3 bulk_relay.py --listen-port 5200 --to 10.55.0.1:9320 --log /tmp/relay5200.log

Standard library only; runs on the core image's python3.
"""
import argparse
import socket
import sys
import threading
import time


def pump(source, sink, counter, key):
    """Copy one direction until it closes, then pass the close on (half-close keeps iperf3's ending intact)."""
    try:
        while True:
            data = source.recv(1 << 18)
            if not data:
                break
            sink.sendall(data)
            counter[key] += len(data)
    except OSError:
        pass
    finally:
        try:
            sink.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def handle(client, peer, target, log, number):
    t0 = time.time()
    try:
        upstream = socket.create_connection(target, timeout=10)
    except OSError as error:
        log("conn {} from {}:{}: cannot reach tcp://{}:{} ({}); is the tunnel up?".format(
            number, peer[0], peer[1], target[0], target[1], error))
        client.close()
        return
    upstream.settimeout(None)
    for sock in (client, upstream):
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    counter = {"to_node": 0, "to_ue": 0}
    forward = threading.Thread(target=pump, args=(client, upstream, counter, "to_node"), daemon=True)
    forward.start()
    pump(upstream, client, counter, "to_ue")
    forward.join()
    for sock in (client, upstream):
        sock.close()
    seconds = max(1e-9, time.time() - t0)
    log("conn {} from {}:{} closed after {:.1f} s: {} B to the node ({:.2f} Mbit/s), {} B back".format(
        number, peer[0], peer[1], seconds, counter["to_node"], counter["to_node"] * 8 / seconds / 1e6,
        counter["to_ue"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--listen-port", type=int, required=True)
    parser.add_argument("--to", required=True, help="host:port of the tunnel to the HPC node")
    parser.add_argument("--log", default="-", help="log file, or - for stdout")
    args = parser.parse_args()
    host, port = args.to.rsplit(":", 1)
    target = (host, int(port))
    out = sys.stdout if args.log == "-" else open(args.log, "a", buffering=1)
    lock = threading.Lock()

    def log(text):
        with lock:
            out.write("{} {}\n".format(time.strftime("%Y-%m-%dT%H:%M:%S"), text))
            out.flush()

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("0.0.0.0", args.listen_port))
    listener.listen(16)
    log("relay listening on 0.0.0.0:{} -> tcp://{}:{}".format(args.listen_port, host, port))
    number = 0
    while True:
        client, peer = listener.accept()
        number += 1
        threading.Thread(target=handle, args=(client, peer, target, log, number), daemon=True).start()


if __name__ == "__main__":
    sys.exit(main())
