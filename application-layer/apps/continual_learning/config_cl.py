# Code written by Anthropic Claude (Claude Code), direction by Avhi Biswas (2026).
"""config_cl.py: every setting of the continual-learning (CL) camera slice, in one place.

The workflow (DESIGN.md, decided 2026-10-07):

    UE camera --frames, 60 fps, camera slice--> workstation camera server --every frame--> HCC labeller (2 x V100)
    UE <--annotated image + latest training report-- workstation <--reply-----------------  YOLO12x labels it
                                                                                             |  shared /work spool
                                                       HCC trainer (2 x V100): YOLO12n learns from each frame once
                                                       (GPU 0, online); GPU 1 scores it on held-out frames -> report

Standard library only: the HCC jobs, the workstation and the selftest all import it. The camera server reaches the
labeller as its "hcc" compute tier (app_layer/config.py COMPUTE_TIERS: tcp://10.55.0.1:9302).
"""
import os

HERE = os.path.dirname(os.path.abspath(__file__))     # .../app_layer/apps/continual_learning
import sys                                            # noqa: E402
sys.path[:0] = [os.path.join(HERE, "..", "..", "common"), HERE]   # app_layer/common here; next to this file on HCC
import site_env                                       # noqa: E402  (site.env: accounts and site paths)

CLASS_NAMES = {0: "Palmer amaranth", 1: "Corn"}       # order fixed by best_weed.pt

# ─────────────────────────────────────────────────────────────────────────
# HCC (swan): paths, account, jobs — from app_layer/site.env (HCC_* keys)
# ─────────────────────────────────────────────────────────────────────────
HCC_SSH_HOST = site_env.get("HCC_SSH_HOST")           # ControlMaster mux: password + Duo by the user, ~8 h
HCC_ACCOUNT = site_env.get("HCC_ACCOUNT")
HCC_PARTITION = site_env.get("HCC_PARTITION")
HCC_QOS = site_env.get("HCC_QOS")                     # short = 6 h maximum, 16 CPUs per user (checked 2026-10-07)
HCC_ROOT = site_env.get("HCC_CL_ROOT")                # code/, models/, spool/, trained/, reports/, checkpoints/
HCC_PYTHON = site_env.get("HCC_PYTHON")               # tested with ultralytics 8.4.116, torch 2.6.0+cu124
LABEL_PORT = 9302                                     # the labeller's port on its node; the workstation tunnel
WORKSTATION_TUNNEL_PORT = 9302                        #   uses the same (= COMPUTE_TIERS["hcc"] in app_layer/config.py)

# ─────────────────────────────────────────────────────────────────────────
# Labeller: YOLO12x on 2 V100s, every frame
# ─────────────────────────────────────────────────────────────────────────
TEACHER_MODEL = "best_weed.pt"                        # in <HCC_ROOT>/models/; YOLO12x, names as CLASS_NAMES
TEACHER_IMGSZ = 640                                   # trained at 640
CONF_FLOOR = 0.10                                     # predict this low so the uncertain band is visible
ANNOTATE_CONF = 0.25                                  # boxes drawn on the annotated reply (and sent as "boxes")
HIGH = 0.40                                           # three-way rule (cl_policy.py): box >= HIGH is trusted,
                                                      # (0.50 until 2026-10-07: only 1 % of the smoke-test frames
                                                      #  qualified; the user chose 0.40)
LOW = 0.25                                            #   LOW <= box < HIGH is uncertain (frame set aside)
NEG_CAP_FRAC = 0.10                                   # "no weeds" frames <= 10 % of the frames trained on
HELDOUT_EVERY = 10                                    # 1 in 10 frame CONTENTS (sha1 of the JPEG) is held out for scoring and
                                                      # never trained: a repeated frame always lands on the same side
BATCH_MAX = 8                                         # frames per YOLO12x call, per GPU
BATCH_WAIT_MS = 4.0
SPOOL_MAX_PENDING = 5000                              # frames waiting for the trainer; above this, new frames are
                                                      # annotated but not queued for training (counted)
ASIDE_MAX = 2000                                      # uncertain frames kept for human review (oldest dropped)
REPORT_REFRESH_S = 1.0                                # how often the labeller re-reads the report files

# ─────────────────────────────────────────────────────────────────────────
# Trainer: YOLO12n, one training step per frame (online, single pass), GPU 0 of the trainer job
# ─────────────────────────────────────────────────────────────────────────
STUDENT_INIT = "yolo12n.pt"                           # COCO weights in <HCC_ROOT>/models/ (cl_hcc_up.sh fetches it);
                                                      # a checkpoint in checkpoints/ takes precedence (resume)
STUDENT_IMGSZ = 640
TRAIN_BATCH = 8                                       # frames per step (each frame is used once)
TRAIN_BATCH_WAIT_S = 0.5                              # wait this long to fill a batch, then step with what is there
LR = 0.002                                            # SGD; fine-tuning rate (Ultralytics' from-scratch default 0.01)
MOMENTUM = 0.937
WEIGHT_DECAY = 0.0005
AMP = True                                            # mixed precision on the V100
CHECKPOINT_EVERY_S = 30.0                             # save the student for the scorer this often
STATS_EVERY_S = 2.0                                   # trainer progress file (reports/trainer_stats.json)
KEEP_CHECKPOINTS = 5
TRAINED_MAX_BYTES = 100 * 1024 ** 3                   # trained frames are archived in trained/<day>/; oldest first

# ─────────────────────────────────────────────────────────────────────────
# Scorer: GPU 1 of the trainer job, every new checkpoint
# ─────────────────────────────────────────────────────────────────────────
EVAL_MAX_FRAMES = 500                                 # the newest held-out frames
EVAL_BATCH = 16
EVAL_NOTE = "agreement with YOLO12x labels on held-out frames, not ground truth"   # until a human-checked set exists

# ─────────────────────────────────────────────────────────────────────────
# Where the report goes
# ─────────────────────────────────────────────────────────────────────────
UE_REPORT_FILE = "latest_train_report.json"           # saved by the UE camera client and the workstation camera server


def spool_dirs(root):
    """The shared /work layout. Ultralytics finds a label by swapping /images/ for /labels/ in the image path."""
    return {
        "train_img": os.path.join(root, "spool", "train", "images"),
        "train_lbl": os.path.join(root, "spool", "train", "labels"),
        "held_img": os.path.join(root, "spool", "heldout", "images"),
        "held_lbl": os.path.join(root, "spool", "heldout", "labels"),
        "aside": os.path.join(root, "spool", "aside"),
        "trained": os.path.join(root, "trained"),
        "reports": os.path.join(root, "reports"),
        "checkpoints": os.path.join(root, "checkpoints"),
        "models": os.path.join(root, "models"),
        "eval": os.path.join(root, "eval"),
    }
