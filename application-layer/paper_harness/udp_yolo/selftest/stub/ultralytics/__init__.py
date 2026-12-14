"""Stub ultralytics for udp_yolo server selftest — no GPU, instant inference.

_Box mimics the ultralytics box interface the server's detail loop touches
(b.cls[0], b.conf[0], b.xyxy[0]) so the summary/annotated box-JSON path runs
instead of tripping the decode-failure counter.

STUB_INFER_MS env (default 0): sleep this long per inference — lets tests
simulate a slow GPU to exercise the queue's GPU-rate admission budget.
"""
import os
import time

_INFER_MS = float(os.environ.get("STUB_INFER_MS", "0"))


class _Box:
    cls = [0]
    conf = [0.9]
    xyxy = [[0.0, 0.0, 1.0, 1.0]]


class _Result:
    def __init__(self):
        self.boxes = [_Box()]  # one fake detection


class YOLO:
    def __init__(self, name):
        self.names = {0: "stub"}

    def __call__(self, img, verbose=False):
        if _INFER_MS > 0:
            time.sleep(_INFER_MS / 1e3)
        return [_Result()]
