# Code written by Anthropic Claude, direction by Avhi Biswas (2026).
"""backends.py — where a completed image gets turned into detections.

Three backends, one shape. Each is a function you call to build it, and it
hands back a single `infer(blob, want_annotated, quality)` function. No
classes: the state a backend needs (a loaded model, an open socket) lives in
the closure, and the camera server only ever sees a function.

Every backend returns the same result dict, so the Video Analytics server never asks which
backend it is holding:

    ok            did we get detections
    n_dets        how many
    boxes         list of {cls, name, conf, xyxy} for the annotated reply
    annotated     annotated JPEG bytes, or b"" if none was asked for
    decode_ms / infer_ms / annotate_ms       stage times
    offload_wall_ms / offload_net_ms         remote only, else 0.0
    bytes_up / bytes_down                    remote only, else 0
    train         the CL slice's latest training report (remote CL labeller only), else None

THIS IS THE ONLY MODULE THAT IMPORTS PIL OR ULTRALYTICS. The senders import
common/ and run on the UE host with no venv and no torch, so nothing they can
reach may pull in a GPU stack.
"""
import io
import json
import socket
import struct
import time

from common import protocol


def empty_result():
    return {"ok": False, "n_dets": 0, "boxes": [], "annotated": b"", "train": None,
            "decode_ms": 0.0, "infer_ms": 0.0, "annotate_ms": 0.0,
            "offload_wall_ms": 0.0, "offload_net_ms": 0.0,
            "bytes_up": 0, "bytes_down": 0}


# ---------------------------------------------------------------- transfer only
def make_transfer_backend():
    """No decode, no inference, no GPU.

    For the generic blob tier: a completed reassembly simply means delivered.
    Used when the question is 'did the bytes cross the link', not 'what is in
    the picture'. With SERVER_REPLY_MODE annotated the server echoes the blob back,
    which makes a downlink load out of it.
    """
    def infer(blob, want_annotated, quality):
        result = empty_result()
        result["ok"] = True
        result["annotated"] = blob if want_annotated else b""
        return result

    return infer


# ---------------------------------------------------------------- local GPU
def make_local_backend(model_name, device=None):
    """YOLO on this host's GPU (the A2000 on the workstation).

    The model is loaded once, here, and warmed by the first real image.
    """
    from PIL import Image
    from ultralytics import YOLO

    model = YOLO(model_name)
    names = model.names
    if hasattr(names, "items"):
        name_of = dict(names)
    else:
        name_of = dict((i, n) for i, n in enumerate(names))

    def infer(blob, want_annotated, quality):
        result = empty_result()
        started = time.time()
        image = Image.open(io.BytesIO(blob)).convert("RGB")
        decoded_at = time.time()
        result["decode_ms"] = (decoded_at - started) * 1e3

        if device:
            predictions = model(image, verbose=False, device=device)
        else:
            predictions = model(image, verbose=False)
        inferred_at = time.time()
        result["infer_ms"] = (inferred_at - decoded_at) * 1e3

        first = predictions[0]
        if first.boxes is not None:
            result["n_dets"] = int(len(first.boxes))
            for box in first.boxes:
                class_id = int(box.cls[0])
                result["boxes"].append({
                    "cls": class_id,
                    "name": name_of.get(class_id, str(class_id)),
                    "conf": round(float(box.conf[0]), 3),
                    "xyxy": [round(float(v), 1) for v in box.xyxy[0]],
                })

        if want_annotated:
            result["annotated"] = encode_annotated(first, quality)
            result["annotate_ms"] = (time.time() - inferred_at) * 1e3

        result["ok"] = True
        return result

    return infer


def encode_annotated(prediction, quality):
    """Draw the boxes and JPEG-encode the result for the downlink."""
    from PIL import Image

    bgr = prediction.plot()               # HxWx3 numpy, BGR, boxes drawn
    rgb = bgr[:, :, ::-1]
    buffer = io.BytesIO()
    Image.fromarray(rgb).save(buffer, format="JPEG", quality=int(quality))
    return buffer.getvalue()


# ---------------------------------------------------------------- remote GPU
def make_remote_backend(host, port, timeout_s=10.0):
    """Send the JPEG to the remote inference server and get detections back.

    This is the compute-placement knob: the RAN-facing UDP protocol and every
    per-slice metric stay identical, and only the inference hop moves to a V100
    at HCC or an A100 at NERSC. Because that is the point, a failure here is
    counted and reported, never silently retried into local inference — a run
    that quietly fell back to the edge would look like a successful remote run.

    One of these per worker thread: the call is blocking request/response on
    its own connection.
    """
    state = {"sock": None, "req_id": 0}

    def connect():
        sock = socket.create_connection((host, port), timeout=3.0)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.settimeout(timeout_s)
        state["sock"] = sock

    def close():
        if state["sock"] is not None:
            try:
                state["sock"].close()
            except OSError:
                pass
        state["sock"] = None

    def read_exactly(n):
        chunks = []
        have = 0
        while have < n:
            piece = state["sock"].recv(n - have)
            if not piece:
                raise ConnectionError("remote closed the connection")
            chunks.append(piece)
            have += len(piece)
        return b"".join(chunks)

    def one_attempt(blob, want_annotated, quality):
        if state["sock"] is None:
            connect()
        state["req_id"] = (state["req_id"] + 1) & 0xFFFFFFFF
        request = protocol.pack_offload_request(
            state["req_id"], blob, want_annotated, quality)

        started = time.time()
        state["sock"].sendall(request)
        reply_id, json_len = protocol.OFFLOAD_REPLY_HEAD.unpack(
            read_exactly(protocol.OFFLOAD_REPLY_HEAD.size))
        meta = json.loads(read_exactly(json_len).decode())
        (annotated_len,) = protocol.OFFLOAD_ANNOTATED_LEN.unpack(
            read_exactly(protocol.OFFLOAD_ANNOTATED_LEN.size))
        annotated = read_exactly(annotated_len) if annotated_len else b""
        wall_ms = (time.time() - started) * 1e3

        if reply_id != state["req_id"]:
            raise ConnectionError("req_id mismatch (got {} want {})".format(
                reply_id, state["req_id"]))

        result = empty_result()
        result["ok"] = bool(meta.get("ok"))
        result["n_dets"] = int(meta.get("n_dets", 0))
        result["boxes"] = meta.get("boxes", [])
        result["annotated"] = annotated
        result["train"] = meta.get("train")      # CL slice: the latest training report from HCC, if any
        # Remote stage times are durations measured on the remote clock, so
        # they are comparable even though the two hosts are not synchronised.
        result["decode_ms"] = float(meta.get("decode_ms", 0.0))
        result["infer_ms"] = float(meta.get("infer_ms", 0.0))
        result["annotate_ms"] = float(meta.get("annotate_ms", 0.0))
        result["offload_wall_ms"] = wall_ms
        # Whatever the round trip cost beyond the remote's own work is network.
        result["offload_net_ms"] = max(
            0.0, wall_ms - float(meta.get("total_ms", 0.0)))
        result["bytes_up"] = len(request)
        result["bytes_down"] = 12 + json_len + annotated_len
        return result

    def infer(blob, want_annotated, quality):
        last_error = None
        for _attempt in (1, 2):        # one reconnect, then give up loudly
            try:
                return one_attempt(blob, want_annotated, quality)
            except (OSError, ValueError, ConnectionError,
                    struct.error, json.JSONDecodeError) as error:
                last_error = error
                close()
        raise ConnectionError("remote inference failed: {}".format(last_error))

    return infer


# ---------------------------------------------------------------- chooser
def make_backend(spec, model_name, transfer_only, timeout_s=10.0, device=None):
    """Build the backend for one compute tier (config.COMPUTE_TIERS).

    tier     spec                     what happens to an image
    edge     'local'                  YOLO on this machine's GPU (RTX A2000)
    hcc      'tcp://10.55.0.1:9302'   sent to hcc_infer_server.py on a V100 at HCC
    nersc    'tcp://10.55.0.1:9303'   sent to the same server on an A100 at NERSC
    none     transfer_only            nothing; a rebuilt image simply counts as delivered

    The camera server cannot tell them apart: every one hands back the same
    infer(blob, want_annotated, quality) function.
    """
    if transfer_only:
        return make_transfer_backend(), "transfer"
    if spec and spec.startswith("tcp://"):
        hostport = spec[len("tcp://"):]
        host, port = hostport.rsplit(":", 1)
        return make_remote_backend(host, int(port), timeout_s), spec
    return make_local_backend(model_name, device), "local"
