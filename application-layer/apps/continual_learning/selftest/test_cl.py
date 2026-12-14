#!/usr/bin/env python3
# Code written by Anthropic Claude (Claude Code), direction by Avhi Biswas (2026).
"""Offline tests of the CL slice (DESIGN.md): no radio, no GPU, no HCC.

  Spool         the three-way rule routes frames: train / held out / set aside / "no weeds" cap / spool full
  LabelServer   a stand-in teacher behind the real wire protocol: the camera server's remote backend gets the
                annotated image, the boxes and the training report
  Trainer       real Ultralytics YOLO12n on the CPU (small images): each frame trained exactly once, archived,
                progress file and a loadable checkpoint
  Scorer        Ultralytics' validator on the held-out frames -> latest_report.json -> the reply summary
  PassThrough   the camera server puts the report in its reply to the UE; the UE client keeps and summarises it

Needs ultralytics + torch + cv2 (the conda env "sionna" here):
    ~/miniconda3/envs/sionna/bin/python app_layer/apps/continual_learning/selftest/test_cl.py
"""
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
CL = os.path.dirname(HERE)
APP = os.path.dirname(os.path.dirname(CL))   # app_layer/
for _p in (CL, os.path.join(CL, "hpc"), APP, os.path.join(APP, "compute"), os.path.join(APP, "apps", "video_analytics")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import cv2                      # noqa: E402
import numpy as np              # noqa: E402

import cl_policy as P           # noqa: E402


def _load(name, path):
    """Import a module from a file path (the video-analytics client and server are apps/video_analytics/client.py
    and server.py, not importable by package name)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod
import config_cl as C           # noqa: E402
import cl_label_server as LS    # noqa: E402


def jpeg(w=160, h=120, seed=0):
    rng = np.random.default_rng(seed)
    img = rng.integers(0, 255, (h, w, 3), dtype=np.uint8)
    cv2.rectangle(img, (40, 30), (100, 90), (0, 200, 0), -1)
    return cv2.imencode(".jpg", img)[1].tobytes()


def box(conf, cls=0, xywhn=(0.4, 0.5, 0.3, 0.4)):
    return {"cls": cls, "name": C.CLASS_NAMES[cls], "conf": conf, "xywhn": list(xywhn), "xyxy": [40.0, 30.0, 100.0, 90.0]}


def wait_until(fn, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.02)
    return fn()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cl_test_")
        self.root = os.path.join(self.tmp, "cl_slice")
        self.d = C.spool_dirs(self.root)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def count(self, key, ext):
        p = self.d[key]
        return len([f for f in os.listdir(p) if f.endswith(ext)]) if os.path.isdir(p) else 0


# ===================================================================================== spool
class Spool(Base):
    def test_routes_by_decision(self):
        import hashlib
        sp = LS.Spool(self.root)
        blobs = [jpeg(seed=i) for i in range(40)]
        held = [b for b in blobs if int(hashlib.sha1(b).hexdigest()[:8], 16) % C.HELDOUT_EVERY == 0]
        got = [sp.offer(b, P.ACCEPT, [box(0.9)], "ok") for b in blobs]
        got.append(sp.offer(jpeg(), P.REVIEW, [], "uncertain"))
        self.assertEqual(got.count("heldout"), len(held))
        self.assertEqual(got.count("train"), 40 - len(held))
        self.assertEqual(got[-1], "aside")
        # the same frame content always goes to the same side (no leakage from a looping pool)
        again = [sp.offer(b, P.ACCEPT, [box(0.9)], "ok") for b in blobs]
        self.assertEqual(again, got[:40])
        self.assertTrue(wait_until(lambda: self.count("train_lbl", ".txt") == 2 * (40 - len(held))
                                   and self.count("held_lbl", ".txt") == 2 * len(held)))
        self.assertEqual(self.count("train_img", ".jpg"), 2 * (40 - len(held)))
        self.assertEqual(self.count("aside", ".jpg"), 1)
        lbl = open(os.path.join(self.d["train_lbl"], sorted(os.listdir(self.d["train_lbl"]))[0])).read()
        self.assertEqual(lbl, "0 0.400000 0.500000 0.300000 0.400000\n")

    def test_negative_cap_and_spool_full(self):
        sp = LS.Spool(self.root)
        self.assertEqual(sp.offer(jpeg(), P.NEGATIVE, [], "none"), "skipped")   # no confident frame yet: cap 0
        for i in range(9):
            sp.offer(jpeg(seed=i), P.ACCEPT, [box(0.9)], "ok")
        # 9 accepted -> at most 1 negative (10 % of 10)
        self.assertIn(sp.offer(jpeg(), P.NEGATIVE, [], "none"), ("train", "heldout"))
        self.assertEqual(sp.offer(jpeg(), P.NEGATIVE, [], "none"), "skipped")
        self.assertEqual(sp.c["neg_capped"], 2)
        old = C.SPOOL_MAX_PENDING
        try:
            C.SPOOL_MAX_PENDING = 0
            sp.pending_cache = (0.0, 0)
            res = [sp.offer(jpeg(), P.ACCEPT, [box(0.9)], "ok") for _ in range(3)]
            self.assertIn("skipped", res)
            self.assertGreaterEqual(sp.c["spool_full"], 1)
        finally:
            C.SPOOL_MAX_PENDING = old


# ===================================================================================== label server
class FakeTeacher(object):
    """Frame k gets: confident box, uncertain box, or nothing, in turn."""
    def __init__(self):
        self.n = 0

    def predict(self, images):
        out = []
        for _ in images:
            self.n += 1
            kind = self.n % 3
            boxes = [box(0.9), box(0.12)] if kind == 1 else [box((C.LOW + C.HIGH) / 2)] if kind == 2 else []
            out.append(LS.Pred(boxes))
        return out

    @staticmethod
    def plot(pred, min_conf):
        return np.zeros((48, 64, 3), np.uint8)


class LabelServer(Base):
    def test_wire_protocol_reply_and_report(self):
        import backends                                           # the camera server's real remote backend
        srv = LS.LabelServer([FakeTeacher(), FakeTeacher()], LS.Spool(self.root), LS.Reports(self.root), "test")
        lsock = srv.listen(0, "127.0.0.1")
        port = lsock.getsockname()[1]
        infer = backends.make_remote_backend("127.0.0.1", port)
        r = infer(jpeg(), True, 80)
        self.assertTrue(r["ok"])
        self.assertIsNone(r["train"])                             # no report yet
        self.assertGreater(len(r["annotated"]), 100)
        self.assertTrue(all(b["conf"] >= C.ANNOTATE_CONF for b in r["boxes"]))
        # the trainer's and scorer's files appear: the next replies carry the summary
        os.makedirs(self.d["reports"], exist_ok=True)
        json.dump({"t": time.time(), "steps": 12, "frames_trained": 96, "lag_s": 0.8, "frames_per_s": 70.0,
                   "loss": 3.21}, open(os.path.join(self.d["reports"], "trainer_stats.json"), "w"))
        json.dump({"t": time.time(), "eval": {"map50": 0.41, "map": 0.22, "precision": 0.5, "recall": 0.45,
                                              "frames": 40, "per_class": {"Corn": {"map50": 0.6}}},
                   "delta": {"map50": 0.03}}, open(os.path.join(self.d["reports"], "latest_report.json"), "w"))
        srv.reports.t = 0.0
        r = infer(jpeg(seed=1), True, 80)
        t = r["train"]
        self.assertEqual((t["steps"], t["frames_trained"], t["eval"]["map50"]), (12, 96, 0.41))
        self.assertEqual(t["eval"]["map50_per_class"], {"Corn": 0.6})
        self.assertEqual(t["eval"]["delta_map50"], 0.03)
        self.assertIn("not ground truth", t["note"])
        self.assertLess(len(json.dumps(t)), 600)                  # a few hundred bytes per reply
        meta = LS.probe("127.0.0.1", port)
        self.assertEqual(meta["ok"], 1)
        for k in range(6):                                        # all three decisions reach the spool
            infer(jpeg(seed=10 + k), False, 80)
        self.assertTrue(wait_until(lambda: srv.spool.c["accept"] >= 2 and srv.spool.c["review"] >= 2))
        lsock.close()


class RealTeacher(Base):
    WEIGHTS = os.path.join(CL, "models", "best_weed.pt")
    IMAGES = os.path.join(APP, "apps", "video_analytics", "data")

    def test_yolo12x_teacher_on_a_bundle_image(self):
        if not (os.path.exists(self.WEIGHTS) and os.path.isdir(self.IMAGES)):
            self.skipTest("best_weed.pt or the weed bundle is not here")
        img = cv2.imread(os.path.join(self.IMAGES, sorted(os.listdir(self.IMAGES))[0]))
        t = LS.YoloTeacher(self.WEIGHTS, "cpu")                 # also checks the class names
        pred = t.predict([img])[0]
        for b in pred.boxes:
            self.assertGreaterEqual(b["conf"], C.CONF_FLOOR)
            self.assertTrue(all(0.0 <= v <= 1.0 for v in b["xywhn"]))
            self.assertIn(b["name"], C.CLASS_NAMES.values())
        decision, kept, _ = P.classify(pred.boxes, C.HIGH, C.LOW, C.CLASS_NAMES)
        self.assertIn(decision, P.DECISIONS)
        P.yolo_label_text(kept)                                  # a valid label file
        drawn = t.plot(pred, C.ANNOTATE_CONF)
        self.assertEqual(drawn.shape, img.shape)


# ===================================================================================== trainer + scorer
def make_frames(d, n, kind="train", seed=0):
    img_d, lbl_d = (d["train_img"], d["train_lbl"]) if kind == "train" else (d["held_img"], d["held_lbl"])
    os.makedirs(img_d, exist_ok=True)
    os.makedirs(lbl_d, exist_ok=True)
    names = []
    for i in range(n):
        name = "%013d_%09d" % (int(time.time() * 1000) - 1000, seed * 1000 + i)
        with open(os.path.join(img_d, name + ".jpg"), "wb") as fh:
            fh.write(jpeg(seed=seed * 1000 + i))
        with open(os.path.join(lbl_d, name + ".txt"), "w") as fh:
            fh.write("%d 0.4375 0.5 0.375 0.5\n" % (i % 2))
        names.append(name)
    return names


class TrainerScorer(Base):
    def test_online_training_each_frame_once_then_score(self):
        import cl_online_trainer as T
        from ultralytics import YOLO
        saved = (C.TRAIN_BATCH, C.TRAIN_BATCH_WAIT_S, C.EVAL_BATCH)
        C.TRAIN_BATCH, C.TRAIN_BATCH_WAIT_S, C.EVAL_BATCH = 4, 0.05, 4
        try:
            make_frames(self.d, 10, "train")
            make_frames(self.d, 6, "heldout", seed=1)
            tr = T.Trainer(self.root, "cpu", init="yolo12n.yaml", imgsz=128)
            before = [p.detach().clone() for p in tr.model.parameters()]
            steps = 0
            while True:
                names = tr.take()
                if not names:
                    break
                tr.step(names)
                steps += 1
            tr.housekeeping(force=True)
            s = tr.stats
            self.assertEqual((s["frames_trained"], steps, s["steps"]), (10, 3, 3))      # 4 + 4 + 2: each once
            changed = sum(1 for a, b in zip(before, tr.model.parameters()) if not a.equal(b.detach()))
            self.assertGreater(changed, len(before) // 2)                              # the steps learned
            self.assertEqual(self.count("train_lbl", ".txt"), 0)                       # spool emptied
            day = os.listdir(self.d["trained"])[0]
            self.assertEqual(len(os.listdir(os.path.join(self.d["trained"], day, "images"))), 10)
            self.assertTrue(s["loss"] is not None and s["loss"] > 0)
            stats = json.load(open(os.path.join(self.d["reports"], "trainer_stats.json")))
            self.assertEqual(stats["frames_trained"], 10)
            latest = os.path.join(self.d["checkpoints"], "latest.pt")
            m = YOLO(latest)
            self.assertEqual(dict(m.names), C.CLASS_NAMES)
            # scorer: Ultralytics' validator on the held-out frames
            rep = T.score_once(self.root, "cpu", imgsz=128)
            self.assertEqual(rep["eval"]["frames"], 6)
            for k in ("map50", "map", "precision", "recall"):
                self.assertTrue(0.0 <= rep["eval"][k] <= 1.0)
            self.assertIn("not ground truth", rep["eval"]["note"])
            self.assertEqual(rep["trainer_at_checkpoint"]["frames_trained"], 10)
            summ = LS.train_summary(rep, stats)
            self.assertEqual(summ["frames_trained"], 10)
            self.assertIn("map50", summ["eval"])
            # a restarted trainer resumes from the checkpoint and keeps counting
            tr2 = T.Trainer(self.root, "cpu", init="yolo12n.yaml", imgsz=128)
            self.assertTrue(tr2.resumed)
            self.assertEqual(tr2.stats["frames_trained"], 10)
        finally:
            C.TRAIN_BATCH, C.TRAIN_BATCH_WAIT_S, C.EVAL_BATCH = saved


# ===================================================================================== workstation + UE
class PassThrough(unittest.TestCase):
    def test_camera_server_reply_carries_report(self):
        CS = _load("camera_server", os.path.join(APP, "apps", "video_analytics", "server.py"))
        from common import protocol
        sent = []

        class Sock(object):
            def sendto(self, data, addr):
                sent.append(data)
        st = CS.new_state()
        train = {"v": 1, "frames_trained": 5, "eval": {"map50": 0.3}}
        CS.send_reply(Sock(), st, 7, ("127.0.0.1", 9), protocol.STATUS_DECODED, 1, 1, 9.5, [], b"\xff\xd8x", train)
        table = protocol.new_reassembly()
        blob = None
        for dg in sent:
            parsed = protocol.parse_chunk(dg)
            ev = protocol.accept_chunk(table, protocol.image_key("127.0.0.1", 9, parsed["image_id"]),
                                       ("127.0.0.1", 9), parsed, time.time())
            if ev["kind"] == "completed":
                blob = ev["blob"]
        meta, _jpg = protocol.parse_annotated_blob(blob)
        self.assertEqual(json.loads(meta.decode())["train"], train)

    def test_ue_client_keeps_and_summarises_report(self):
        CC = _load("camera_client", os.path.join(APP, "apps", "video_analytics", "client.py"))
        from common import experiment_log
        tmp = tempfile.mkdtemp()
        saved = experiment_log.path_for
        experiment_log.path_for = lambda name: os.path.join(tmp, name)
        try:
            log = CC.new_run_log()
            CC.note_train_report(log, {"frames_trained": 3})
            CC.note_train_report(log, {"frames_trained": 4})
            self.assertEqual(log["train_reports"], 2)
            self.assertEqual(json.load(open(os.path.join(tmp, CC.TRAIN_REPORT_FILE)))["frames_trained"], 3)  # 1/s
            self.assertEqual(log["train"]["frames_trained"], 4)
        finally:
            experiment_log.path_for = saved
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=1)
