# Code written by Anthropic Claude, direction by Avhi Biswas (2026).
"""apps/bulk_transfer/server.py — start the greedy-TCP server(s) for SD8.

    kill any leftover iperf3 on OUR port(s)
          ↓
    iperf3 -s on each port     one server per port, logging to /tmp/ip<port>.log
          ↓
    connect to each port       proves a listener accepted us, leaves no log entry

iperf3 is wrapped, not reimplemented: it is the instrument every published
throughput number came from.

TWO THINGS THIS EXISTS TO GET RIGHT, both of which have cost real debugging:

1. THE BINARY IS ONLY IN THE CORE IMAGE. Not in the app-layer images, not on the
   workstation. A sidecar started from udp-yolo-server:gpu looks like a server
   and is not. So this script runs its commands inside the core container --
   directly if it is already in there, through `docker exec` if it is run from
   the workstation. It tells which by looking for /.dockerenv.

2. THE SERVER IS SINGLE SESSION. A leftover iperf3 from a probe or a previous
   run does not error; it silently refuses the next client and the run comes
   back empty. So every start kills what was on OUR port first - and only ours:
   the sensorslicer core starts its own iperf3 daemons on 5200-5210 at boot,
   and other tests may be using the other ports.

BULK_SERVER_TIER "hcc" / "nersc" (not used in the paper): no local iperf3. A relay (hpc/bulk_relay.py) takes
IPERF_PORT in the core instead and carries each connection on, through the ssh tunnel, to iperf3 on an HPC node, so
the UE's iperf3 measures the rate that reaches the datacenter. Bring the node side up first: hpc/bulk_hpc_up.sh.

Takes no arguments; ports, the tier and the container name come from config.py.

    python3 apps/bulk_transfer/server.py      # from the workstation (server.sh does this)
"""
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))   # app_layer/

import config                        # noqa: E402

LOG_DIR = "/tmp"                     # /tmp/ip<port>.log, the name the analysis scripts expect
RELAY = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hpc", "bulk_relay.py")
RELAY_IN_CORE = "/tmp/bulk_relay.py"  # where the relay is copied inside the core container


def inside_a_container():
    return os.path.exists("/.dockerenv")


def run(command, stdin_text=None):
    """Run inside the core container: directly if we are already in it,
    otherwise via docker exec from the workstation."""
    if not inside_a_container():
        command = ["docker", "exec"] + (["-i"] if stdin_text is not None else []) + [config.CORE_CONTAINER] + command
    return subprocess.run(command, input=stdin_text, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          universal_newlines=True)


def have_iperf3():
    return run(["sh", "-c", "command -v iperf3"]).returncode == 0


def kill_leftovers(ports):
    """A previous server on our port is worse than none: it accepts the
    connection and refuses the test. Only our ports are touched."""
    for port in ports:
        run(["sh", "-c", "pkill -9 -f 'iperf3 -s -p {}( |$)' 2>/dev/null; exit 0".format(port)])
        run(["sh", "-c", "pkill -9 -f 'bulk_relay.py --listen-port {}( |$)' 2>/dev/null; exit 0".format(port)])
    time.sleep(1.0)


def start(port):
    """One detached server on this port, logging to /tmp/ip<port>.log."""
    logfile = "{}/ip{}.log".format(LOG_DIR, port)
    run(["sh", "-c", "rm -f {log}; (iperf3 -s -p {port} --logfile {log} "
                     ">/dev/null 2>&1 &)".format(log=logfile, port=port)])
    return logfile


def start_relay(port, target):
    """The relay in place of iperf3 on this port, logging to /tmp/relay<port>.log."""
    with open(RELAY) as handle:
        run(["sh", "-c", "cat > " + RELAY_IN_CORE], stdin_text=handle.read())
    logfile = "{}/relay{}.log".format(LOG_DIR, port)
    run(["sh", "-c", "rm -f {log}; (python3 {relay} --listen-port {port} --to {host}:{to} --log {log} "
                     ">/dev/null 2>&1 &)".format(log=logfile, relay=RELAY_IN_CORE, port=port,
                                                 host=target[0], to=target[1])])
    return logfile


def tunnel_answers(target):
    """Can the core reach the tunnel's listening port? (It cannot tell whether iperf3 runs behind it:
    hpc/bulk_hpc_up.sh checks that.)"""
    result = run(["python3", "-c",
                  "import socket; s=socket.socket(); s.settimeout(3); "
                  "s.connect(('{}', {})); s.close(); print('up')".format(*target)])
    return "up" in result.stdout


def is_listening(port):
    """Connect and hang up, without running a test. A real iperf3 test would
    write a fake result into the server's log, which is kept as a result file.
    A bare connect leaves nothing behind and still proves a listener accepted us."""
    result = run(["python3", "-c",
                  "import socket; s=socket.socket(); s.settimeout(3); "
                  "s.connect(('127.0.0.1', {})); s.close(); print('up')".format(port)])
    return "up" in result.stdout


def main():
    where = "here" if inside_a_container() else "in " + config.CORE_CONTAINER
    if not have_iperf3():
        print("no iperf3 binary {}.".format(where), file=sys.stderr)
        print("iperf3 lives only in the open5gs core image. Run this from the "
              "workstation (it will docker exec into {}) or inside that "
              "container.".format(config.CORE_CONTAINER), file=sys.stderr)
        return 2

    target = config.hpc_sink("bulk_transfer", config.BULK_SERVER_TIER)
    if target is not None:
        return start_remote(target, where)

    kill_leftovers(config.IPERF_SERVER_PORTS)
    logs = [(port, start(port)) for port in config.IPERF_SERVER_PORTS]
    time.sleep(1.5)

    failed = 0
    for port, logfile in logs:
        if is_listening(port):
            print("  :{} listening -> {}".format(port, logfile))
        else:
            print("  :{} FAILED to accept a connection".format(port), file=sys.stderr)
            failed += 1
    if failed:
        print("{} of {} servers did not come up".format(failed, len(logs)),
              file=sys.stderr)
        return 1
    print("iperf3 servers up {} on {}".format(
        where, " ".join(str(p) for p, _ in logs)), flush=True)
    return 0


def start_remote(target, where):
    """BULK_SERVER_TIER "hcc" / "nersc": the relay on IPERF_PORT, to iperf3 on the HPC node. One port only: the node
    runs one iperf3 server, and an iperf3 server takes one test at a time."""
    port = config.IPERF_PORT
    if not tunnel_answers(target):
        print("tier {}: nothing listens on tcp://{}:{} as seen from the core. Bring the node side up first: "
              "apps/bulk_transfer/hpc/bulk_hpc_up.sh {}".format(config.BULK_SERVER_TIER, target[0], target[1],
                                                                 config.BULK_SERVER_TIER), file=sys.stderr)
        return 1
    kill_leftovers(config.IPERF_SERVER_PORTS)
    logfile = start_relay(port, target)
    time.sleep(1.5)
    if not is_listening(port):
        print("  :{} relay FAILED to accept a connection; see {} {}".format(port, where, logfile), file=sys.stderr)
        return 1
    print("  :{} relay listening -> tcp://{}:{} (iperf3 on the {} node) -> {}".format(
        port, target[0], target[1], config.BULK_SERVER_TIER, logfile))
    print("bulk relay up {} on {}".format(where, port), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
