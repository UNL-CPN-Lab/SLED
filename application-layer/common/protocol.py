# Code written by Anthropic Claude, direction by Avhi Biswas (2026).
"""protocol.py — every byte that goes on the wire, in one place.

Written as plain functions: bytes in, bytes out. Nothing here opens a socket,
keeps a connection, or logs. That is deliberate — the whole file can be tested
by calling functions with literals, which is how selftest/test_contract.py
checks that the same bytes go on the wire as before.

WIRE FORMATS ARE FROZEN. They match the original implementation byte for byte,
so old and new clients and servers can talk to each other and old results stay
comparable. Do not "clean up" a struct.

Python 3.7 or newer: the UE-side clients import this and run on a stock
python3 with no venv.
"""
import fcntl
import socket
import struct

# ---------------------------------------------------------------- wire formats
#
# Uplink chunk: 14-byte header + JPEG bytes for this chunk.
#   image_id uint32 | chunk_idx uint32 | total_chunks uint32 | payload_len uint16
# Payload <= 1400 keeps the datagram under 1500 MTU.
CHUNK_HEADER = struct.Struct(">IIIH")

# Summary reply, 21 bytes. status: 2=decoded, 1=decode failed,
# 0=incomplete/timed out, 3=dropped because the queue was full.
SUMMARY_REPLY = struct.Struct(">IBIIIf")

# Offload link to the remote inference server (framed TCP, not UDP).
# Request:  req_id uint32 | flags uint8 | jpeg_quality uint8 | img_len uint32
# Reply:    req_id uint32 | json_len uint32 | <json> | ann_len uint32 | <jpeg>
OFFLOAD_REQUEST = struct.Struct(">IBBI")
OFFLOAD_REPLY_HEAD = struct.Struct(">II")
OFFLOAD_ANNOTATED_LEN = struct.Struct(">I")
OFFLOAD_FLAG_ANNOTATED = 0x01

# Telemetry echo. The client sends seq + its own send time; the server echoes
# both back plus its receive time, so the client gets RTT with no clock sync.
TELEMETRY_REQUEST = struct.Struct(">QQ")    # 16 bytes
TELEMETRY_REPLY = struct.Struct(">QQQ")     # 24 bytes

# The annotated downlink is a blob, chunked with the SAME header the uplink
# uses, so the client reassembles it with the same code.
ANNOTATED_META_LEN = struct.Struct(">I")

DEFAULT_CHUNK_PAYLOAD = 1400
UDP_IP_OVERHEAD = 28        # 8 B UDP + 20 B IPv4, for wire-byte accounting

STATUS_INCOMPLETE = 0
STATUS_DECODE_FAILED = 1
STATUS_DECODED = 2
STATUS_QUEUE_DROPPED = 3


# ---------------------------------------------------------------- chunking
def chunk_count(n_bytes, chunk_size=DEFAULT_CHUNK_PAYLOAD):
    """How many chunks a blob of this size becomes. Always at least 1, so a
    zero-length blob still produces one (empty) chunk rather than none."""
    if chunk_size < 1:
        raise ValueError("chunk_size must be >= 1")
    return max(1, (n_bytes + chunk_size - 1) // chunk_size)


def split_blob(blob, chunk_size=DEFAULT_CHUNK_PAYLOAD):
    """Cut a blob into the payload pieces that will go on the wire."""
    total = chunk_count(len(blob), chunk_size)
    pieces = []
    for i in range(total):
        pieces.append(blob[i * chunk_size:(i + 1) * chunk_size])
    return pieces


def pack_chunk(image_id, chunk_idx, total_chunks, payload):
    """One datagram, ready for sendto()."""
    header = CHUNK_HEADER.pack(image_id & 0xFFFFFFFF, chunk_idx,
                               total_chunks, len(payload))
    return header + payload


def build_datagrams(image_id, blob, chunk_size=DEFAULT_CHUNK_PAYLOAD):
    """A whole image as a list of ready-to-send datagrams.

    Pure: same inputs always give the same bytes. This is the function the
    client and the server's annotated-reply path both use, which is what
    stops the two from drifting apart.
    """
    pieces = split_blob(blob, chunk_size)
    total = len(pieces)
    return [pack_chunk(image_id, i, total, pieces[i]) for i in range(total)]


def parse_chunk(data):
    """Read one received datagram.

    Returns a dict, always. `ok` says whether the datagram is usable; a caller
    counts the bad ones as malformed rather than crashing on them. The three
    validity rules are the original ones: a positive chunk count, an index inside
    that count, and a payload whose real length matches the declared one.
    """
    if len(data) < CHUNK_HEADER.size:
        return {"ok": False, "reason": "short header"}
    image_id, chunk_idx, total_chunks, payload_len = CHUNK_HEADER.unpack(
        data[:CHUNK_HEADER.size])
    payload = data[CHUNK_HEADER.size:CHUNK_HEADER.size + payload_len]
    ok = (total_chunks > 0
          and chunk_idx < total_chunks
          and len(payload) == payload_len)
    return {"ok": ok, "image_id": image_id, "chunk_idx": chunk_idx,
            "total_chunks": total_chunks, "payload": payload,
            "reason": "" if ok else "failed validity rules"}


# ---------------------------------------------------------------- replies
def pack_summary_reply(image_id, status, n_received, n_total, n_detections,
                       inference_ms):
    return SUMMARY_REPLY.pack(image_id, status, n_received, n_total,
                              n_detections, float(inference_ms))


def parse_summary_reply(data):
    """None if this datagram is not a summary reply (it may be an annotated
    chunk instead — the client receives both on one socket)."""
    if len(data) != SUMMARY_REPLY.size:
        return None
    image_id, status, n_recv, n_total, n_dets, inf_ms = SUMMARY_REPLY.unpack(data)
    return {"image_id": image_id, "status": status, "n_received": n_recv,
            "n_total": n_total, "n_detections": n_dets,
            "inference_ms": inf_ms}


def pack_annotated_blob(meta_json_bytes, annotated_jpeg):
    """[u32 meta_len][meta json][annotated jpeg] — the downlink payload that
    then gets chunked with build_datagrams()."""
    return (ANNOTATED_META_LEN.pack(len(meta_json_bytes))
            + meta_json_bytes + annotated_jpeg)


def parse_annotated_blob(blob):
    """Split a reassembled downlink blob back into (meta bytes, jpeg bytes).
    Returns (None, b"") if the blob is too short or the length is a lie."""
    head = ANNOTATED_META_LEN.size
    if len(blob) < head:
        return None, b""
    (meta_len,) = ANNOTATED_META_LEN.unpack(blob[:head])
    if len(blob) < head + meta_len:
        return None, b""
    return blob[head:head + meta_len], blob[head + meta_len:]


# ---------------------------------------------------------------- telemetry
def pack_telemetry(seq, t_send_ns, body=b"", size=0):
    """Telemetry datagram: 16-byte header, then the body, then zero padding up
    to `size` if the caller wants a fixed packet size."""
    packet = TELEMETRY_REQUEST.pack(seq, t_send_ns) + body
    if size > len(packet):
        packet = packet + b"\x00" * (size - len(packet))
    return packet


def parse_telemetry_request(data):
    if len(data) < TELEMETRY_REQUEST.size:
        return None
    seq, t_send_ns = TELEMETRY_REQUEST.unpack(data[:TELEMETRY_REQUEST.size])
    return {"seq": seq, "t_send_ns": t_send_ns}


def pack_telemetry_reply(seq, t_send_ns, t_recv_ns, tail=b""):
    """The echo. Note the reply header is 24 bytes where the request was 16 —
    the server's receive time is inserted. the original server dropped the request's bytes 16:24
    when re-attaching the tail, and this keeps that behaviour."""
    return TELEMETRY_REPLY.pack(seq, t_send_ns, t_recv_ns) + tail


def parse_telemetry_reply(data):
    if len(data) < TELEMETRY_REPLY.size:
        return None
    seq, t_send_ns, t_recv_ns = TELEMETRY_REPLY.unpack(
        data[:TELEMETRY_REPLY.size])
    return {"seq": seq, "t_send_ns": t_send_ns, "t_recv_ns": t_recv_ns}


# ---------------------------------------------------------------- offload link
def pack_offload_request(req_id, blob, want_annotated, jpeg_quality):
    flags = OFFLOAD_FLAG_ANNOTATED if want_annotated else 0
    return (OFFLOAD_REQUEST.pack(req_id & 0xFFFFFFFF, flags,
                                 int(jpeg_quality) & 0xFF, len(blob)) + blob)


# ---------------------------------------------------------------- reassembly
#
# One image is identified by (src_ip, src_port, image_id) — NEVER by image_id
# alone. Two senders on two slices both start at image_id 0, and keying on the
# id alone silently interleaves their chunks into one corrupt blob.
#
# These functions mutate a plain dict in place instead of returning a new one.
# That is a deliberate exception to the functional style in this file: this
# runs once per datagram at line rate, and copying the table per packet would
# make the measurement itself the bottleneck.

def image_key(src_ip, src_port, image_id):
    return (src_ip, src_port, image_id)


def new_reassembly():
    """State for a reassembler.

    pending  key -> {"chunks": {idx: bytes}, "total": int, "addr": .., "t0": ..}
    finished key -> time it finished, so late stragglers can be recognised as
             duplicates instead of re-opening an image that already completed.
    """
    return {"pending": {}, "finished": {}}


def accept_chunk(state, key, addr, parsed, now):
    """Feed one parsed chunk in. Returns an event dict describing what it was,
    so the caller can bump exactly one counter and nothing else.

    event["kind"] is one of:
      "malformed"  unusable, or it disagrees with the image's chunk count
      "duplicate"  an index we already have, or a straggler for a finished image
      "accepted"   a new chunk stored
      "completed"  a new chunk that was the last one; event["blob"] is the image
    event["first_sight"] is True when this chunk created the image, which is
    when images_seen and chunks_expected get bumped.
    """
    if not parsed["ok"]:
        return {"kind": "malformed", "first_sight": False}

    if key in state["finished"]:
        return {"kind": "duplicate", "first_sight": False}

    first_sight = False
    entry = state["pending"].get(key)
    if entry is None:
        entry = {"chunks": {}, "total": parsed["total_chunks"],
                 "addr": addr, "t0": now}
        state["pending"][key] = entry
        first_sight = True

    if entry["total"] != parsed["total_chunks"]:
        # The same image arriving with two different chunk counts. Something is
        # wrong upstream; count it, do not try to reconcile it.
        return {"kind": "malformed", "first_sight": first_sight,
                "total_chunks": parsed["total_chunks"]}

    idx = parsed["chunk_idx"]
    if idx in entry["chunks"]:
        return {"kind": "duplicate", "first_sight": first_sight,
                "total_chunks": parsed["total_chunks"]}

    entry["chunks"][idx] = parsed["payload"]

    if len(entry["chunks"]) < entry["total"]:
        return {"kind": "accepted", "first_sight": first_sight,
                "total_chunks": parsed["total_chunks"],
                "payload_len": len(parsed["payload"])}

    del state["pending"][key]
    state["finished"][key] = now
    blob = join_chunks(entry)
    return {"kind": "completed", "first_sight": first_sight,
            "total_chunks": entry["total"],
            "payload_len": len(parsed["payload"]),
            "blob": blob, "entry": entry}


def join_chunks(entry):
    """Concatenate a complete image's chunks in index order."""
    return b"".join(entry["chunks"][i] for i in range(entry["total"]))


def expire_pending(state, now, timeout_s):
    """Drop images that never completed. Returns the (key, entry) pairs that
    timed out so the caller can count them and reply if it wants to."""
    stale = []
    for key, entry in list(state["pending"].items()):
        if now - entry["t0"] > timeout_s:
            stale.append((key, entry))
            del state["pending"][key]
            state["finished"][key] = now
    return stale


def expire_finished(state, now, ttl_s):
    """Forget finished images once stragglers can no longer plausibly arrive,
    so the table does not grow for the life of the process."""
    for key, t in list(state["finished"].items()):
        if now - t > ttl_s:
            del state["finished"][key]


def forget_oldest(state, keep):
    """Bound the pending table when the downlink is lossy and images pile up
    half-finished. Drops the oldest entries; the client only uses this on its
    receive side, where an unfinished reply is simply a lost reply."""
    pending = state["pending"]
    if len(pending) <= keep:
        return 0
    ordered = sorted(pending.items(), key=lambda kv: kv[1]["t0"])
    n_drop = len(pending) - keep
    for key, _entry in ordered[:n_drop]:
        del pending[key]
    return n_drop


# ---------------------------------------------------------------- sockets
def bind_to_device(sock, device):
    """Pin this socket's egress to one interface.

    This is the slice selector. oaitun_ue1 / oaitun_ue1p2 / oaitun_ue1p3 are
    three PDU sessions carrying three NSSAI SDs, and which one a packet leaves
    by is what decides which slice's weight it is scheduled against. Needs
    root (or NET_ADMIN).
    """
    if not device:
        return
    # SO_BINDTODEVICE is 25 on Linux; the socket module does not expose it.
    so_bindtodevice = getattr(socket, "SO_BINDTODEVICE", 25)
    sock.setsockopt(socket.SOL_SOCKET, so_bindtodevice,
                    device.encode() + b"\x00")


SIOCGIFADDR = 0x8915


def address_of_interface(name):
    """The IPv4 address currently on an interface, e.g. oaitun_ue1p2.

    Worth having because the UE's tunnel addresses are handed out fresh on
    every re-attach, so anything that hard-codes them is wrong by the next
    session. Tools that want an address rather than an interface name (iperf3's
    -B) can resolve it here at run time instead.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        packed = struct.pack("256s", name.encode()[:15])
        return socket.inet_ntoa(
            fcntl.ioctl(sock.fileno(), SIOCGIFADDR, packed)[20:24])
    except OSError as error:
        raise OSError("no IPv4 address on {!r}: {} (is the PDU session up?)"
                      .format(name, error))
    finally:
        sock.close()


def make_udp_socket(bind_device=None, send_buffer=0, recv_buffer=0):
    """A UDP socket with the options this layer always wants."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    if send_buffer:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, send_buffer)
    if recv_buffer:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, recv_buffer)
    bind_to_device(sock, bind_device)
    return sock


def wire_bytes(raw_bytes, n_datagrams):
    """Payload bytes plus per-datagram UDP+IP overhead."""
    return raw_bytes + UDP_IP_OVERHEAD * n_datagrams
