#!/usr/bin/env python3
# Code written by Anthropic Claude (Claude Code), direction by Avhi Biswas (2026).
"""cl_online_trainer.py: the CL slice's learner, on 2 V100s at HCC (cl_train_job.slurm). Two roles, one per GPU.

  train  (GPU 0) YOLO12n learns from every labelled frame exactly once, as it arrives: it takes up to TRAIN_BATCH
         ready frames from the spool (cl_label_server.py writes them), makes one optimiser step on them, and moves
         them to trained/<day>/ (kept as a dataset). Online, single pass: no epochs, no rounds. It writes its progress
         to reports/trainer_stats.json every STATS_EVERY_S and a checkpoint every CHECKPOINT_EVERY_S.
  score  (GPU 1) on every new checkpoint, scores the student on the newest held-out frames (never trained on) with
         Ultralytics' validator, and writes reports/latest_report.json (plus a copy in reports/history/). Until a
         human-checked set exists the scores are agreement with YOLO12x's labels, and the report says so.

The student starts from COCO yolo12n.pt with a 2-class head (Palmer amaranth, Corn), or resumes from the latest
checkpoint. The loss is Ultralytics' own detection loss (box, cls, dfl), called directly instead of its trainer,
because its trainer works in epochs over a fixed dataset.

    python cl_online_trainer.py train --root <HCC_CL_ROOT> --device 0
    python cl_online_trainer.py score --root <HCC_CL_ROOT> --device 0     (a different GPU)
"""
import argparse
import copy
import datetime
import json
import math
import os
import shutil
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
CL = os.path.dirname(HERE)
if CL not in sys.path:
    sys.path.insert(0, CL)

import config_cl as C          # noqa: E402


def log(msg):
    print("%s cl_train: %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


def write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(obj, fh, indent=1, allow_nan=False)
    os.replace(tmp, path)


def frame_time(name):
    """Labelling time (s) from a spool name <ms>_<seq>."""
    try:
        return int(name.split("_", 1)[0]) / 1000.0
    except ValueError:
        return None


# ===================================================================================== data
def letterbox(img, size):
    """Resize the long side to size, pad to size x size (grey 114, centred). Returns (image, scale, pad_x, pad_y)."""
    import cv2
    import numpy as np
    h, w = img.shape[:2]
    r = min(size / float(h), size / float(w))
    nh, nw = int(round(h * r)), int(round(w * r))
    out = np.full((size, size, 3), 114, np.uint8)
    py, px = (size - nh) // 2, (size - nw) // 2
    out[py:py + nh, px:px + nw] = cv2.resize(img, (nw, nh), interpolation=cv2.INTER_LINEAR)
    return out, r, px, py


def load_frame(img_path, lbl_path, size):
    """(CHW float image in [0, 1], [(cls, x, y, w, h)] normalised to the letterboxed image), or None if unreadable."""
    import cv2
    import numpy as np
    img = cv2.imread(img_path, cv2.IMREAD_COLOR)
    if img is None:
        return None
    h, w = img.shape[:2]
    lb, r, px, py = letterbox(img, size)
    boxes = []
    with open(lbl_path) as fh:
        for line in fh:
            p = line.split()
            if len(p) != 5:
                continue
            k, x, y, bw, bh = int(p[0]), float(p[1]), float(p[2]), float(p[3]), float(p[4])
            boxes.append((k, (x * w * r + px) / size, (y * h * r + py) / size, bw * w * r / size, bh * h * r / size))
    chw = np.ascontiguousarray(lb[:, :, ::-1].transpose(2, 0, 1)).astype(np.float32) / 255.0
    return chw, boxes


def make_batch(frames, device):
    """Ultralytics' batch dict for the detection loss: img, batch_idx, cls, bboxes (normalised xywh)."""
    import numpy as np
    import torch
    imgs = torch.from_numpy(np.stack([f[0] for f in frames])).to(device)
    bi, cl, bb = [], [], []
    for i, (_img, boxes) in enumerate(frames):
        for k, x, y, w, h in boxes:
            bi.append(i)
            cl.append([k])
            bb.append([x, y, w, h])
    return {"img": imgs,
            "batch_idx": torch.tensor(bi, dtype=torch.float32, device=device),
            "cls": torch.tensor(cl, dtype=torch.float32, device=device).view(-1, 1),
            "bboxes": torch.tensor(bb, dtype=torch.float32, device=device).view(-1, 4)}


# ===================================================================================== the student
def build_student(init, latest, device):
    """YOLO12n with a 2-class head: resume from the latest checkpoint, else COCO weights (or a yaml, in tests)."""
    from ultralytics import YOLO
    from ultralytics.cfg import get_cfg
    from ultralytics.nn.tasks import DetectionModel
    resumed = bool(latest and os.path.exists(latest))
    if resumed:
        model = YOLO(latest).model
    else:
        src = YOLO(init).model
        model = DetectionModel(copy.deepcopy(src.yaml), nc=len(C.CLASS_NAMES), verbose=False)
        if not init.endswith(".yaml"):
            model.load(src)                                   # every layer but the class head
    model.names = dict(C.CLASS_NAMES)
    model.nc = len(C.CLASS_NAMES)
    model.args = get_cfg()                                    # Ultralytics' loss gains (box 7.5, cls 0.5, dfl 1.5)
    model = model.float().to(device)
    for p in model.parameters():
        p.requires_grad_(True)
    model.train()
    return model, resumed


def save_checkpoint(model, path, extra):
    """An Ultralytics-loadable checkpoint (YOLO(path) works), written atomically."""
    import torch
    m = copy.deepcopy(model)
    if hasattr(m, "criterion"):
        del m.criterion
    m = m.half() if next(model.parameters()).is_cuda else m
    try:
        import ultralytics
        ver = ultralytics.__version__
    except Exception:
        ver = None
    tmp = path + ".tmp"
    torch.save({"model": m, "ema": None, "train_args": {"imgsz": C.STUDENT_IMGSZ}, "date": datetime.datetime.now().isoformat(),
                "version": ver, "cl": extra}, tmp)
    os.replace(tmp, path)


class Trainer(object):
    def __init__(self, root, device, init=None, imgsz=C.STUDENT_IMGSZ):
        import torch
        self.torch = torch
        self.d = C.spool_dirs(root)
        for k in ("train_img", "train_lbl", "trained", "reports", "checkpoints"):
            os.makedirs(self.d[k], exist_ok=True)
        self.device = torch.device("cuda:%s" % device if str(device).isdigit() and torch.cuda.is_available()
                                   else "cpu")
        self.imgsz = imgsz
        init = init or os.path.join(self.d["models"], C.STUDENT_INIT)
        self.latest = os.path.join(self.d["checkpoints"], "latest.pt")
        self.model, self.resumed = build_student(init, self.latest, self.device)
        self.opt = torch.optim.SGD(self.model.parameters(), lr=C.LR, momentum=C.MOMENTUM, nesterov=True,
                                   weight_decay=C.WEIGHT_DECAY)
        self.amp = C.AMP and self.device.type == "cuda"
        self.scaler = torch.amp.GradScaler("cuda", enabled=self.amp)
        self.stats = {"steps": 0, "frames_trained": 0, "negatives_trained": 0, "boxes_trained": 0,
                      "unreadable": 0, "loss": None, "loss_box": None, "loss_cls": None, "loss_dfl": None,
                      "frames_per_s": None, "lag_s": None, "pending": 0, "resumed": self.resumed,
                      "started": time.time(), "device": str(self.device), "imgsz": imgsz, "batch": C.TRAIN_BATCH,
                      "lr": C.LR}
        prev = self._load_stats()
        if self.resumed and prev:                            # counts continue across job restarts
            for k in ("steps", "frames_trained", "negatives_trained", "boxes_trained"):
                self.stats[k] = int(prev.get(k) or 0)
        self.t_stats = self.t_ckpt = time.time()
        self.trained_bytes = self._du(self.d["trained"])
        log("student on %s, %s, batch %d, imgsz %d" % (self.device, "resumed from latest.pt" if self.resumed
                                                       else "from %s" % os.path.basename(init), C.TRAIN_BATCH, imgsz))

    def _load_stats(self):
        try:
            with open(os.path.join(self.d["reports"], "trainer_stats.json")) as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return None

    @staticmethod
    def _du(root):
        n = 0
        for dp, _dn, fn in os.walk(root):
            for f in fn:
                try:
                    n += os.path.getsize(os.path.join(dp, f))
                except OSError:
                    pass
        return n

    def ready(self):
        names = sorted(f[:-4] for f in os.listdir(self.d["train_lbl"]) if f.endswith(".txt"))
        self.stats["pending"] = len(names)
        return names

    def take(self):
        """Up to TRAIN_BATCH ready frames, oldest first; waits up to TRAIN_BATCH_WAIT_S to fill the batch."""
        end = time.time() + C.TRAIN_BATCH_WAIT_S
        names = self.ready()
        while len(names) < C.TRAIN_BATCH and time.time() < end:
            time.sleep(0.05)
            names = self.ready()
        return names[:C.TRAIN_BATCH]

    def step(self, names):
        """One optimiser step on these frames (each used once), then archive them. Returns the number trained."""
        torch = self.torch
        frames, used = [], []
        for n in names:
            img = os.path.join(self.d["train_img"], n + ".jpg")
            lbl = os.path.join(self.d["train_lbl"], n + ".txt")
            f = load_frame(img, lbl, self.imgsz) if os.path.exists(img) else None
            if f is None:
                self.stats["unreadable"] += 1
                self._archive(n, drop=True)
                continue
            frames.append(f)
            used.append(n)
        if not frames:
            return 0
        t0 = time.time()
        batch = make_batch(frames, self.device)
        with torch.autocast(device_type=self.device.type, dtype=torch.float16, enabled=self.amp):
            loss, items = self.model.loss(batch)
        loss = loss.sum()
        if not math.isfinite(float(loss)):
            log("non-finite loss, step skipped")
            self.opt.zero_grad(set_to_none=True)
        else:
            self.opt.zero_grad(set_to_none=True)
            self.scaler.scale(loss).backward()
            self.scaler.unscale_(self.opt)
            torch.nn.utils.clip_grad_norm_(self.model.parameters(), max_norm=10.0)
            self.scaler.step(self.opt)
            self.scaler.update()
        dt = max(time.time() - t0, 1e-6)
        if isinstance(items, dict):                          # ultralytics >= 8.4.1xx: {"box": t, "cls": t, "dfl": t}
            vals = [items[k] for k in ("box", "cls", "dfl") if k in items] or list(items.values())
            it = [float(torch.as_tensor(v).detach().float().sum()) for v in vals[:3]]
        else:                                                 # older: a tensor (box, cls, dfl)
            it = [float(v) for v in items.detach().float().cpu().view(-1)[:3]]
        a = 0.1                                               # running averages
        for k, v in zip(("loss_box", "loss_cls", "loss_dfl"), it):
            self.stats[k] = round(v if self.stats[k] is None else (1 - a) * self.stats[k] + a * v, 4)
        self.stats["loss"] = round(sum(self.stats[k] for k in ("loss_box", "loss_cls", "loss_dfl")), 4)
        fps = len(frames) / dt
        self.stats["frames_per_s"] = round(fps if self.stats["frames_per_s"] is None
                                           else 0.8 * self.stats["frames_per_s"] + 0.2 * fps, 1)
        ft = frame_time(used[-1])
        self.stats["lag_s"] = None if ft is None else round(time.time() - ft, 2)
        self.stats["steps"] += 1
        self.stats["frames_trained"] += len(frames)
        self.stats["negatives_trained"] += sum(1 for f in frames if not f[1])
        self.stats["boxes_trained"] += sum(len(f[1]) for f in frames)
        for n in used:
            self._archive(n)
        return len(frames)

    def _archive(self, name, drop=False):
        """Move a trained frame to trained/<day>/{images,labels}/ (or delete an unreadable one); oldest go first
        above TRAINED_MAX_BYTES."""
        day = time.strftime("%Y%m%d")
        for sub, ext in (("images", ".jpg"), ("labels", ".txt")):
            src = os.path.join(self.d["train_img" if sub == "images" else "train_lbl"], name + ext)
            if not os.path.exists(src):
                continue
            if drop:
                os.remove(src)
                continue
            dst_dir = os.path.join(self.d["trained"], day, sub)
            os.makedirs(dst_dir, exist_ok=True)
            self.trained_bytes += os.path.getsize(src)
            os.replace(src, os.path.join(dst_dir, name + ext))
        if self.trained_bytes > C.TRAINED_MAX_BYTES:
            for day_dir in sorted(os.listdir(self.d["trained"]))[:-1]:          # never today's
                p = os.path.join(self.d["trained"], day_dir)
                self.trained_bytes -= self._du(p)
                shutil.rmtree(p, ignore_errors=True)
                if self.trained_bytes <= C.TRAINED_MAX_BYTES:
                    break

    def housekeeping(self, force=False):
        now = time.time()
        if force or now - self.t_stats >= C.STATS_EVERY_S:
            self.t_stats = now
            self.stats["t"] = now
            write_json(os.path.join(self.d["reports"], "trainer_stats.json"), self.stats)
        if force or now - self.t_ckpt >= C.CHECKPOINT_EVERY_S:
            self.t_ckpt = now
            extra = {k: self.stats[k] for k in ("steps", "frames_trained", "loss")}
            step_path = os.path.join(self.d["checkpoints"], "step_%09d.pt" % self.stats["steps"])
            save_checkpoint(self.model, step_path, extra)
            shutil.copyfile(step_path, self.latest + ".tmp2")
            os.replace(self.latest + ".tmp2", self.latest)
            old = sorted(f for f in os.listdir(self.d["checkpoints"]) if f.startswith("step_"))
            for f in old[:-C.KEEP_CHECKPOINTS]:
                os.remove(os.path.join(self.d["checkpoints"], f))

    def run(self, duration_s=None):
        end = None if duration_s is None else time.time() + duration_s
        while end is None or time.time() < end:
            names = self.take()
            if names:
                self.step(names)
            self.housekeeping()
        self.housekeeping(force=True)


# ===================================================================================== the scorer
def per_class(box, names):
    """{class name: {map50, map, precision, recall}} for the classes present in the held-out labels."""
    out = {}
    idx = getattr(box, "ap_class_index", None)
    idx = [] if idx is None else list(idx)
    for i, k in enumerate(idx):
        def at(arr):
            try:
                return round(float(arr[i]), 4)
            except (IndexError, TypeError):
                return None
        out[names.get(int(k), str(int(k)))] = {"map50": at(box.ap50), "map": at(box.ap), "precision": at(box.p),
                                               "recall": at(box.r)}
    return out


def score_once(root, device, imgsz=C.STUDENT_IMGSZ, checkpoint=None, prev=None):
    """Score the latest checkpoint on the newest held-out frames; write and return the report (None: nothing yet)."""
    from ultralytics import YOLO
    d = C.spool_dirs(root)
    os.makedirs(d["eval"], exist_ok=True)
    ckpt = checkpoint or os.path.join(d["checkpoints"], "latest.pt")
    if not os.path.exists(ckpt):
        return None
    names = sorted(f[:-4] for f in os.listdir(d["held_lbl"]) if f.endswith(".txt"))[-C.EVAL_MAX_FRAMES:]
    names = [n for n in names if os.path.exists(os.path.join(d["held_img"], n + ".jpg"))]
    if not names:
        return None
    lst = os.path.join(d["eval"], "heldout.txt")
    with open(lst, "w") as fh:
        fh.write("".join(os.path.join(d["held_img"], n + ".jpg") + "\n" for n in names))
    yml = os.path.join(d["eval"], "data.yaml")
    with open(yml, "w") as fh:
        fh.write("path: %s\ntrain: %s\nval: %s\nnames:\n%s" % (d["eval"], lst, lst, "".join(
            "  %d: %s\n" % (k, v) for k, v in sorted(C.CLASS_NAMES.items()))))
    t0 = time.time()
    res = YOLO(ckpt).val(data=yml, imgsz=imgsz, batch=C.EVAL_BATCH, device=device, plots=False, verbose=False,
                         workers=2, project=os.path.join(d["eval"], "runs"), name="val", exist_ok=True)
    box = res.box
    try:
        import torch
        cl = torch.load(ckpt, map_location="cpu", weights_only=False).get("cl") or {}
    except Exception:
        cl = {}
    rep = {"v": 1, "t": time.time(), "checkpoint": os.path.basename(os.path.realpath(ckpt)), "trainer_at_checkpoint": cl,
           "eval": {"frames": len(names), "map50": round(float(box.map50), 4), "map": round(float(box.map), 4),
                    "precision": round(float(box.mp), 4), "recall": round(float(box.mr), 4),
                    "per_class": per_class(box, C.CLASS_NAMES), "seconds": round(time.time() - t0, 1),
                    "note": C.EVAL_NOTE}}
    if prev and prev.get("eval"):
        rep["delta"] = {k: round(rep["eval"][k] - prev["eval"][k], 4) for k in ("map50", "map", "precision", "recall")
                        if prev["eval"].get(k) is not None}
    os.makedirs(os.path.join(d["reports"], "history"), exist_ok=True)
    write_json(os.path.join(d["reports"], "history", "report_%d.json" % int(rep["t"])), rep)
    write_json(os.path.join(d["reports"], "latest_report.json"), rep)
    return rep


def score_loop(root, device, imgsz=C.STUDENT_IMGSZ):
    d = C.spool_dirs(root)
    latest = os.path.join(d["checkpoints"], "latest.pt")
    seen, prev = 0.0, None
    try:
        with open(os.path.join(d["reports"], "latest_report.json")) as fh:
            prev = json.load(fh)
    except (OSError, ValueError):
        pass
    while True:
        mt = os.path.getmtime(latest) if os.path.exists(latest) else 0.0
        if mt > seen:
            seen = mt
            try:
                rep = score_once(root, device, imgsz, prev=prev)
                if rep:
                    prev = rep
                    log("scored %s on %d held-out frames: mAP50 %.3f mAP50-95 %.3f (%.0f s)"
                        % (rep["checkpoint"], rep["eval"]["frames"], rep["eval"]["map50"], rep["eval"]["map"],
                           rep["eval"]["seconds"]))
            except Exception as e:
                log("scoring failed: %r" % (e,))
        time.sleep(2.0)


def main(argv=None):
    ap = argparse.ArgumentParser(description="CL slice online trainer (YOLO12n) and scorer at HCC")
    ap.add_argument("role", choices=("train", "score"))
    ap.add_argument("--root", default=C.HCC_ROOT)
    ap.add_argument("--device", default="0")
    ap.add_argument("--init", default=None, help="student start weights (default <root>/models/%s)" % C.STUDENT_INIT)
    ap.add_argument("--imgsz", type=int, default=C.STUDENT_IMGSZ)
    args = ap.parse_args(argv)
    if args.role == "train":
        Trainer(args.root, args.device, args.init, args.imgsz).run()
    else:
        score_loop(args.root, args.device, args.imgsz)
    return 0


if __name__ == "__main__":
    sys.exit(main())
