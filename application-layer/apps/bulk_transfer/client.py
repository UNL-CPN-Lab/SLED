# Code written by Anthropic Claude, direction by Avhi Biswas (2026).
"""apps/bulk_transfer/client.py — runs the iperf3 traffic for SD8.

The script:
1. Gets the UE tunnel IP address.
2. Starts iperf3 using the settings in config.py.
3. Sends traffic through the selected network slice.
4. Collects the iperf3 results.
5. Saves the results in the format used by the project metrics.

iperf3 handles the actual TCP traffic. This script only configures
and runs it, then saves the results.

For uplink, the UE sends the traffic.
For downlink, the server sends the traffic and the UE receives it.
"""
import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))   # app_layer/

import config                        # noqa: E402
from common import experiment_log, protocol   # noqa: E402

TAG = "iperf_sd8"                    # this workload's label in the results


def iperf_command(bind_address):
    """The iperf3 command line, built from config.py."""
    command = ["iperf3", "-c", config.CORE, "-p", str(config.IPERF_PORT),
               "-t", str(int(config.DURATION_S)),
               "-C", config.IPERF_CONGESTION,
               "-J", "--get-server-output"]
    if bind_address:
        command += ["-B", bind_address]
    if config.IPERF_REVERSE:
        command.append("-R")
    if config.IPERF_PARALLEL > 1:
        command += ["-P", str(config.IPERF_PARALLEL)]
    return command


def rate_block(report, key):
    """One of iperf3's end.sum_sent / end.sum_received blocks, as plain
    numbers. Missing pieces come back as zeros rather than raising."""
    block = (report.get("end") or {}).get(key) or {}
    return {
        "bytes": block.get("bytes", 0),
        "seconds": round(block.get("seconds", 0.0), 3),
        "mbps": round(block.get("bits_per_second", 0.0) / 1e6, 3),
        "retransmits": block.get("retransmits", 0),
    }


def summarize(report, bind_address, elapsed_s):
    """iperf3's report -> the SUMMARY shape postprocess_metrics.py reads.

    offered_totals is what makes this land in metrics_per_app.csv. A TCP
    stream has no images, so images_sent is 0 and the rate fields carry the
    meaning. The full iperf numbers sit underneath in their own block so
    nothing is lost in translation.
    """
    sent = rate_block(report, "sum_sent")
    received = rate_block(report, "sum_received")
    duration = sent["seconds"] or received["seconds"] or elapsed_s

    summary = {
        "tag": TAG,
        "server": "{}:{}".format(config.CORE, config.IPERF_PORT),
        "kind_hint": "iperf3_tcp",
        "direction": "downlink" if config.IPERF_REVERSE else "uplink",
        "offered_totals": {
            "images_sent": 0, "chunks_sent": 0, "send_errors": 0,
            "payload_bytes_sent": sent["bytes"],
            "wire_bytes_sent": sent["bytes"],
            "elapsed_s": round(duration, 2),
            "offered_payload_mbps": sent["mbps"],
            "offered_wire_mbps": sent["mbps"],
        },
        "iperf": {
            "sent": sent, "received": received,
            "retransmits": sent["retransmits"],
            "congestion": config.IPERF_CONGESTION,
            "parallel_streams": config.IPERF_PARALLEL,
            "bind_address": bind_address,
            "bind_dev": config.IPERF_TUNNEL,
            "reverse": config.IPERF_REVERSE,
        },
    }
    if config.IPERF_REVERSE:
        # The server was the sender; what arrived here is the delivered downlink.
        summary["downlink"] = {"dl_mbps": received["mbps"],
                               "dl_bytes_recv": received["bytes"]}
    return summary


def main():
    if len(sys.argv) > 1:
        sys.exit("client.py takes no arguments - edit config.py")
    config.apply_cpu_settings(config.NICE_IPERF)     # keep off the radio's cores

    # The tunnel's address is looked up now, not written down: it changes on
    # every re-attach. Empty IPERF_TUNNEL means the default route (not sliced).
    bind_address = None
    if config.IPERF_TUNNEL:
        try:
            bind_address = protocol.address_of_interface(config.IPERF_TUNNEL)
        except OSError as error:
            print(error, file=sys.stderr)
            return 2
    else:
        print("warning: IPERF_TUNNEL is empty, so this traffic takes the "
              "default route and is NOT pinned to a slice", file=sys.stderr)

    print("{} {} -> {}:{} via {} for {:.0f}s".format(
        TAG, "downlink (-R)" if config.IPERF_REVERSE else "uplink",
        config.CORE, config.IPERF_PORT,
        "{} [{}]".format(config.IPERF_TUNNEL, bind_address) if bind_address
        else "default route", config.DURATION_S), flush=True)

    started = time.time()
    try:
        result = subprocess.run(iperf_command(bind_address),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                universal_newlines=True,
                                timeout=config.DURATION_S + 40)
    except subprocess.TimeoutExpired:
        print("iperf3 did not finish within {:.0f}s".format(
            config.DURATION_S + 40), file=sys.stderr)
        return 1
    except FileNotFoundError:
        print("no iperf3 on this host. Install it; the UE side needs the "
              "binary too.", file=sys.stderr)
        return 2
    elapsed_s = time.time() - started

    try:
        report = json.loads(result.stdout)
    except ValueError:
        print("iperf3 produced no usable JSON (exit {}).".format(result.returncode),
              file=sys.stderr)
        print((result.stderr or result.stdout or "").strip()[:500], file=sys.stderr)
        return 1
    if report.get("error"):
        # Usual cause: a leftover session holding the single-session server.
        print("iperf3 error: {}".format(report["error"]), file=sys.stderr)
        print("if it says the server is busy, restart it: "
              "python3 apps/bulk_transfer/server.py", file=sys.stderr)
        return 1

    # rm_ip.json is iperf3's OWN report, untouched. It has to keep that name and
    # shape: the analysis scripts read end.sum_received and the per-second intervals straight out of it.
    experiment_log.save_text("rm_ip.json", result.stdout)
    # The translated SUMMARY goes in its own file, rm_ip_summary.json (saved
    # below); postprocess_metrics.py finds it by content (offered_totals),
    # not by name.
    summary = summarize(report, bind_address, elapsed_s)

    sent, received = summary["iperf"]["sent"], summary["iperf"]["received"]
    print("{}: sent {:.2f} Mbps ({} B)  received {:.2f} Mbps ({} B)  "
          "retransmits={}  {:.1f}s".format(
              TAG, sent["mbps"], sent["bytes"], received["mbps"],
              received["bytes"], summary["iperf"]["retransmits"], elapsed_s),
          flush=True)
    if config.IPERF_REVERSE:
        print("  downlink delivered at the UE: {:.2f} Mbps".format(
            received["mbps"]), flush=True)
    experiment_log.save_summary("rm_ip_summary.json", summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
