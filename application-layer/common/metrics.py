# Code written by Anthropic Claude, direction by Avhi Biswas (2026).
"""metrics.py — the measurement contract.

Everything downstream reads what this file produces:
postprocess_metrics.py (in this folder) parses the SUMMARY JSON by key name, and
every recorded result was written in these shapes. Change a key here and old
runs stop being joinable with new ones.

So the rule for this file is the opposite of the rest of v2: DO NOT tidy the
names. `up_mbps` is redundant with `offered_payload_mbps` and stays anyway,
because something still reads it.

The core of the file is compute_metrics(), which is a pure function: counters
in, metric tree out, no clock and no I/O. That is what makes the contract
testable without a radio.

Python 3.7 or newer; the clients import this.
"""
import json

from . import protocol


# The counter set IS the contract. Order is the order the original declared them.
COUNTER_KEYS = (
    "images_seen", "images_completed", "images_timeout",
    "chunks_expected", "chunks_received_unique",
    "duplicate_chunks", "malformed_chunks",
    "bytes_received",         # unique payload bytes — the delivery metric
    "raw_bytes_received",     # every datagram byte, including dups and headers
    "datagrams_received",
    "queue_dropped_images", "gpu_inferred_images", "decode_failures",
    "remote_failures",        # offload backend unreachable — never silent
    "reply_images_sent", "reply_chunks_sent", "reply_bytes_sent",
)

KIND_RUN = "udp_yolo_run_summary"
KIND_LIFETIME = "udp_yolo_lifetime_totals"


# ---------------------------------------------------------------- counters
def new_counters():
    return dict((k, 0) for k in COUNTER_KEYS)


def snapshot(counters):
    """A copy, for marking the start of a measurement window."""
    return dict(counters)


def counters_since(counters, start):
    """What happened during a window: now minus the snapshot taken at its
    start. A 'run' is always a delta, never a running total."""
    return dict((k, counters[k] - start.get(k, 0)) for k in COUNTER_KEYS)


def bump(counters, key, n=1):
    counters[key] = counters.get(key, 0) + n


# ---------------------------------------------------------------- percentiles
def percentile(sorted_values, fraction):
    """Linear interpolation between the two nearest ranks. Matches the original
    clients exactly, so percentiles are comparable across old and new results."""
    if not sorted_values:
        return 0.0
    k = (len(sorted_values) - 1) * fraction
    low = int(k)
    high = min(low + 1, len(sorted_values) - 1)
    if low == high:
        return float(sorted_values[low])
    return float(sorted_values[low]
                 + (sorted_values[high] - sorted_values[low]) * (k - low))


def percentile_block(values, decimals=1):
    """The {p50, p95, p99, max} shape used all over the SUMMARY JSON."""
    ordered = sorted(values)
    return {
        "p50": round(percentile(ordered, 0.50), decimals),
        "p95": round(percentile(ordered, 0.95), decimals),
        "p99": round(percentile(ordered, 0.99), decimals),
        "max": round(ordered[-1], decimals) if ordered else 0,
    }


# ---------------------------------------------------------------- metric tree
def compute_metrics(counts, duration_s, images_inflight,
                    kernel_drops, kernel_drops_source):
    """Counters + a duration -> the [network] / [application] / [gpu] / [reply]
    tree. Pure: no clock, no sockets, no globals.

    The number this exists for is predicted_frame_ratio. An image of N chunks
    survives only if ALL N chunks arrive, so with per-chunk delivery p the
    expected frame delivery is p**N. Printing predicted next to observed
    answers the one question that matters when frames collapse: was it the
    network, or is it a bug in this program? If they agree, it was the network.
    """
    duration = max(duration_s, 1e-9)

    expected = counts["chunks_expected"]
    unique = counts["chunks_received_unique"]
    chunk_delivery = (float(unique) / expected) if expected else None

    seen = counts["images_seen"]
    frame_delivery = (float(counts["images_completed"]) / seen) if seen else None
    mean_chunks = (float(expected) / seen) if seen else None

    if chunk_delivery is not None and mean_chunks:
        predicted = chunk_delivery ** mean_chunks
    else:
        predicted = None

    on_the_wire = protocol.wire_bytes(counts["raw_bytes_received"],
                                      counts["datagrams_received"])

    return {
        "duration_s": round(duration, 3),
        "network": {
            "datagrams_received": counts["datagrams_received"],
            "bytes_received": counts["bytes_received"],
            "raw_datagram_bytes": counts["raw_bytes_received"],
            "wire_bytes": on_the_wire,
            "received_payload_mbps": round(
                counts["bytes_received"] * 8 / duration / 1e6, 3),
            "received_wire_mbps": round(on_the_wire * 8 / duration / 1e6, 3),
            "chunks_expected": expected,
            "chunks_received_unique": unique,
            "duplicate_chunks": counts["duplicate_chunks"],
            "malformed_chunks": counts["malformed_chunks"],
            "chunk_delivery_ratio": (round(chunk_delivery, 6)
                                     if chunk_delivery is not None else None),
            "chunk_loss_pct": (round(100.0 * (1.0 - chunk_delivery), 4)
                               if chunk_delivery is not None else None),
            "kernel_udp_drops": kernel_drops,
            "kernel_udp_drops_source": kernel_drops_source,
        },
        "application": {
            "images_seen": seen,
            "images_completed": counts["images_completed"],
            "images_timeout": counts["images_timeout"],
            "images_inflight": images_inflight,
            "frame_delivery_ratio": (round(frame_delivery, 6)
                                     if frame_delivery is not None else None),
            "completed_fps": round(counts["images_completed"] / duration, 3),
            "mean_chunks_per_image": (round(mean_chunks, 2)
                                      if mean_chunks else None),
            "predicted_frame_ratio": (round(predicted, 6)
                                      if predicted is not None else None),
            "observed_frame_ratio": (round(frame_delivery, 6)
                                     if frame_delivery is not None else None),
        },
        "gpu": {
            "gpu_inferred_images": counts["gpu_inferred_images"],
            "queue_dropped_images": counts["queue_dropped_images"],
            "decode_failures": counts["decode_failures"],
            "remote_failures": counts["remote_failures"],
        },
        "reply": {
            "reply_images_sent": counts["reply_images_sent"],
            "reply_chunks_sent": counts["reply_chunks_sent"],
            "reply_bytes_sent": counts["reply_bytes_sent"],
            "reply_dl_mbps": round(
                counts["reply_bytes_sent"] * 8 / duration / 1e6, 3),
        },
    }


def finish_run_metrics(tree, per_source, reason, service_ema_ms, queue_budget_ms,
                       ended_at):
    """Add the fields the camera server knows but compute_metrics() cannot.

    These are part of the contract too: postprocess_metrics.py reads
    gpu.service_ema_ms, and it keys the whole row off `kind`.
    """
    tree["per_source"] = per_source
    tree["gpu"]["service_ema_ms"] = round(service_ema_ms, 2)
    tree["gpu"]["queue_budget_ms"] = queue_budget_ms
    tree["kind"] = KIND_RUN
    tree["reason"] = reason
    tree["t_end"] = ended_at
    return tree


def summary_line(tree):
    """The line the run scripts look for and postprocess_metrics.py parses.

    sort_keys=True is not cosmetic: it makes two runs byte-comparable, which is
    what lets the selftest compare runs byte for byte.
    """
    return "SUMMARY " + json.dumps(tree, sort_keys=True)


def lifetime_line(tree):
    """Emitted once at shutdown, over the process's whole life rather than one
    run window. Different prefix on purpose — postprocess_metrics.py skips this
    kind, and only the per-run SUMMARY lines feed the tables."""
    tree["kind"] = KIND_LIFETIME
    return "LIFETIME " + json.dumps(tree, sort_keys=True)


# ---------------------------------------------------------------- human output
def format_percent(value):
    return "{:6.2f}%".format(value * 100.0) if value is not None else "   n/a"


def render_run_summary(tree, queue_depth, queue_max):
    """The block a human watches go past in `docker logs`. Returned as a list
    of lines so it can be tested without capturing stdout."""
    net = tree["network"]
    app = tree["application"]
    gpu = tree["gpu"]
    lines = ["=" * 78]
    lines.append("UDP-YOLO RUN SUMMARY  (reason={}, {:.1f}s)".format(
        tree.get("reason", "?"), tree["duration_s"]))
    lines.append("[network]     datagrams={}  unique_payload={:.2f} MB  wire={:.2f} MB".format(
        net["datagrams_received"], net["bytes_received"] / 1e6,
        net["wire_bytes"] / 1e6))
    lines.append("              received_payload={:.2f} Mbps  received_wire={:.2f} Mbps".format(
        net["received_payload_mbps"], net["received_wire_mbps"]))
    lines.append("              chunks: expected={} unique={} dup={} malformed={}".format(
        net["chunks_expected"], net["chunks_received_unique"],
        net["duplicate_chunks"], net["malformed_chunks"]))
    loss = net["chunk_loss_pct"]
    lines.append("              chunk_delivery={}  chunk_loss={}  kernel_udp_drops={} ({})".format(
        format_percent(net["chunk_delivery_ratio"]),
        "{:.3f}%".format(loss) if loss is not None else "n/a",
        net["kernel_udp_drops"], net["kernel_udp_drops_source"]))
    lines.append("[application] images: seen={} completed={} timeout={} inflight={}".format(
        app["images_seen"], app["images_completed"], app["images_timeout"],
        app["images_inflight"]))
    lines.append("              frame_delivery={}  completed_fps={:.2f}".format(
        format_percent(app["frame_delivery_ratio"]), app["completed_fps"]))
    if app["predicted_frame_ratio"] is not None:
        lines.append(
            "  >>> p^N CHECK: p={:.5f}  N={:.1f}  ->  predicted {} vs observed {} <<<".format(
                net["chunk_delivery_ratio"], app["mean_chunks_per_image"],
                format_percent(app["predicted_frame_ratio"]).strip(),
                format_percent(app["observed_frame_ratio"]).strip()))
    lines.append("[gpu]         inferred={} queue_dropped={} decode_fail={} queue_end={} "
                 "(cap {}) svc_ema={}ms budget={}ms".format(
                     gpu["gpu_inferred_images"], gpu["queue_dropped_images"],
                     gpu["decode_failures"], queue_depth, queue_max,
                     gpu.get("service_ema_ms", "-"),
                     gpu.get("queue_budget_ms", "-")))
    for source_ip in sorted(tree.get("per_source", {})):
        part = tree["per_source"][source_ip]
        pnet, papp = part["network"], part["application"]
        pgpu, preply = part["gpu"], part["reply"]
        lines.append(
            "[src {:15s}] recv={:6.2f} Mbps frames={}/{} ({}) fps={:5.1f} "
            "inferred={} qdrop={} replyDL={:.2f} Mbps".format(
                source_ip, pnet["received_payload_mbps"],
                papp["images_completed"], papp["images_seen"],
                format_percent(papp["frame_delivery_ratio"]).strip(),
                papp["completed_fps"], pgpu["gpu_inferred_images"],
                pgpu["queue_dropped_images"], preply["reply_dl_mbps"]))
    lines.append("=" * 78)
    return lines


# ---------------------------------------------------------------- sender side
#
# The sender is authoritative for OFFERED load only. Delivery and
# reconstruction truth live on the server, which is the only place that can
# see what actually arrived.

def new_phase(name, started_at):
    return {"name": name, "rows": [], "t0": started_at, "t1": started_at,
            "images_sent": 0, "chunks_sent": 0, "send_errors": 0,
            "payload_bytes_sent": 0, "wire_bytes_sent": 0}


def record_image(phase, row, now):
    phase["t1"] = now
    phase["rows"].append(row)
    phase["images_sent"] += 1
    phase["chunks_sent"] += row["chunks_sent"]
    phase["send_errors"] += row["send_errors"]
    phase["payload_bytes_sent"] += row["payload_bytes_sent"]
    phase["wire_bytes_sent"] += row["wire_bytes_sent"]


def phase_summary(phase):
    """One phase's offered-load totals, in the original key names."""
    elapsed = max(phase["t1"] - phase["t0"], 1e-6)
    rows = phase["rows"]
    n = len(rows)

    def with_status(code):
        return [r for r in rows if r["status"] == code]

    decoded = with_status(protocol.STATUS_DECODED)
    walls = [r["wall_ms"] for r in decoded]
    infers = [r["inf_ms"] for r in decoded]
    offered_payload_mbps = round(
        phase["payload_bytes_sent"] * 8 / elapsed / 1e6, 3)

    return {
        "name": phase["name"],
        "n_images": n,
        "n_decoded": len(decoded),
        "n_decode_fail": len(with_status(protocol.STATUS_DECODE_FAILED)),
        "n_incomplete": len(with_status(protocol.STATUS_INCOMPLETE)),
        "n_no_response": len(with_status(-1)),
        "n_fire_and_forget": len(with_status(-2)),
        "completion_rate_pct": round(len(decoded) / n * 100, 2) if n else 0,
        "loss_failures": len(with_status(protocol.STATUS_INCOMPLETE))
                         + len(with_status(-1)),
        "elapsed_s": round(elapsed, 2),
        "images_sent": phase["images_sent"],
        "chunks_sent": phase["chunks_sent"],
        "send_errors": phase["send_errors"],
        "payload_bytes_sent": phase["payload_bytes_sent"],
        "wire_bytes_sent": phase["wire_bytes_sent"],
        "offered_payload_mbps": offered_payload_mbps,
        "offered_wire_mbps": round(
            phase["wire_bytes_sent"] * 8 / elapsed / 1e6, 3),
        # Redundant with offered_payload_mbps. Kept because older tooling reads
        # it; removing it would silently blank a column somewhere.
        "up_mbps": offered_payload_mbps,
        "wall_ms": percentile_block(walls),
        "inf_ms": percentile_block(infers),
    }


def combine_phases(phase_summaries, total_elapsed_s):
    """Totals across every phase, as `offered_totals` in the SUMMARY JSON.
    postprocess_metrics.py keys on this field to recognise a sender row.

    total_elapsed_s must be the UNROUNDED sum of the phases' elapsed times.
    The rounded elapsed_s is for reading; dividing by it would inflate the rate
    on any run short enough to round badly.
    """
    total = {"n_images": 0, "n_decoded": 0, "images_sent": 0, "chunks_sent": 0,
             "send_errors": 0, "payload_bytes_sent": 0, "wire_bytes_sent": 0}
    for summary in phase_summaries:
        for key in total:
            total[key] = total[key] + summary.get(key, 0)
    elapsed = max(total_elapsed_s, 1e-6)
    total["elapsed_s"] = round(total_elapsed_s, 2)
    total["offered_payload_mbps"] = round(
        total["payload_bytes_sent"] * 8 / elapsed / 1e6, 3)
    total["offered_wire_mbps"] = round(
        total["wire_bytes_sent"] * 8 / elapsed / 1e6, 3)
    return total


def telemetry_summary(tag, n_sent, n_received, n_lost, send_errors,
                      rtt_values_ms, mean_size, bitrate_kbps, elapsed_s,
                      extra=None):
    """The telemetry sender's SUMMARY. postprocess_metrics.py recognises a
    telemetry row by the presence of rtt_ms together with loss_pct."""
    ordered = sorted(rtt_values_ms)
    block = percentile_block(ordered, decimals=3)
    block["n"] = len(ordered)
    block["mean"] = round(sum(ordered) / len(ordered), 3) if ordered else 0
    summary = {
        "tag": tag,
        "sent": n_sent,
        "recv": n_received,
        "lost": n_lost,
        "send_err": send_errors,
        "loss_pct": round((n_lost / n_sent * 100) if n_sent else 0, 3),
        "mean_size_bytes": round(mean_size, 1),
        "bitrate_kbps": round(bitrate_kbps, 2),
        "elapsed_s": round(elapsed_s, 2),
        "rtt_ms": block,
    }
    if extra:
        summary.update(extra)
    return summary
