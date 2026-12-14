# Continual-learning (CL) camera slice: design (decided 2026-10-07)

Code written by Anthropic Claude (Claude Code), direction by Avhi Biswas (2026).

This replaces the 2026-10-05 design (edge YOLO11n detection and frame selection, rounds; `Archive/DESIGN_20261005.md`),
which replaced the 2026-10-01 one (UE uploads over its own slice). Both are in `Archive/`.

## Decisions (the user, 2026-10-07)

| # | question | decision |
|---|---|---|
| 1 | Edge detection / frame selection | **None.** The workstation forwards every camera frame to HCC. |
| 2 | Where labelling and training run | **HCC, 4 V100s**: two jobs of 2 V100s (HCC has 18 nodes with 2 V100s and one with 4). |
| 3 | Labeller | **YOLO12x** (`best_weed.pt`, classes `{0: Palmer amaranth, 1: Corn}`) labels and annotates every frame. |
| 4 | Student | **YOLO12n**, from COCO `yolo12n.pt`, 2-class head. |
| 5 | How it learns | **Each frame once, as it arrives** (online, single pass): one optimiser step per small batch of new frames. No epochs, no rounds. |
| 6 | Which frames | **All frames** (60 fps). |
| 7 | What the UE gets | The **annotated image** (from YOLO12x) and the **latest training report**, in every reply. |
| 8 | The trained YOLO12n | **Stays at HCC** (checkpoints kept). YOLO12x keeps making the live annotations. |

## The loop

```
 ROBOT / UE            RADIO: camera slice    WORKSTATION                 BACKHAUL       HCC: cl-label job (2 x V100)
 camera only           ~18 Mb/s at 60 fps     camera server, tier "hcc"   ssh tunnel     cl_label_server.py
┌────────────┐                     ┌────────────────────────┐                     ┌──────────────────────────────┐
│ frames      │──── 60 fps ───────►│ forwards every frame    │──── every frame ───►│ YOLO12x on GPU 0 and 1, in   │
│             │                     │ (no ML at the edge)     │                     │ turn: boxes + annotated image│
│             │◄─ annotated image ──│ relays the reply, keeps │◄─ reply + report ───│ three-way rule -> /work spool│
│             │   + training report │ latest_train_report.json│                     └──────────────┬───────────────┘
└────────────┘                     └────────────────────────┘                                    │ shared /work
                                                                                  ┌──────────────▼───────────────┐
                                                                                  │ HCC: cl-train job (2 x V100)  │
                                                                                  │ GPU 0: YOLO12n, one step per  │
                                                                                  │   new batch; each frame once  │
                                                                                  │ GPU 1: scores each checkpoint │
                                                                                  │   on held-out frames -> report│
                                                                                  └───────────────────────────────┘
```

1. **Capture.** The robot streams frames on the camera slice, as in every camera run.
2. **Forward.** The camera server's `hcc` compute tier (`app_layer/config.py`, `tcp://10.55.0.1:9302`) sends every frame
   through the ssh tunnel to the labeller. Same protocol as Exp 1's HCC tier.
3. **Label and annotate** (`hpc/cl_label_server.py`). YOLO12x, one copy per GPU, labels each frame at confidence 0.10.
   - The reply goes back at once: the image annotated with boxes ≥ 0.25, those boxes, and the latest training report.
   - The frame goes to the `/work` spool by the three-way rule (`cl_policy.py`):
     - every box ≥ 0.40: a training frame (label = those boxes);
     - any box in [0.25, 0.40): **set aside** for human review, never trained on;
     - (HIGH was 0.50 until the 2026-10-07 smoke test, where only 1 % of frames qualified; the user chose 0.40.)
     - no box ≥ 0.25: a "no weeds" frame, at most 10 % of the trained frames.
   - Every 10th usable frame is **held out** for scoring and never trained on.
4. **Learn** (`hpc/cl_online_trainer.py train`, GPU 0). YOLO12n takes up to 8 ready frames, makes one optimiser step
   (Ultralytics' detection loss, SGD lr 0.002, mixed precision), and archives them in `trained/<day>/`. Each frame is
   used exactly once. Every 30 s it saves a checkpoint.
5. **Score** (`... score`, GPU 1). Each new checkpoint is scored on the newest 500 held-out frames with Ultralytics'
   validator: mAP50, mAP50-95, precision and recall, overall and per class, and the change since the last score.
6. **Report.** The labeller puts a summary of the newest report (a few hundred bytes) in every reply; the camera
   server passes it to the UE, and both save it as `latest_train_report.json`.

## What the report can and cannot say

- Scores compare YOLO12n with **YOLO12x's labels**, not with the truth: they measure how fast the student catches up
  with the teacher. The report says so (`note`). A human-checked test set would turn them into accuracy.
- There is no replay of the original training data (it does not exist on this side), so nothing protects old fields
  from being forgotten. With one field streaming, this is the intended single-pass setting.
- Online learning has no epochs: the student sees each frame once. The report shows how far it lags the stream
  (`lag_s`) and how fast it trains (`frames_per_s`). If one V100 cannot keep up with 60 fps, the spool grows and the
  labeller stops queuing new frames above 5,000 waiting (counted as `spool_full`); annotation is never affected.

## Limits

- HCC `short` queue: 6 h per job, 16 CPUs per user (both jobs use 8). A 4.5 h campaign fits.
- Backhaul: every frame goes to HCC, about 18 Mb/s at 60 fps, as in Exp 1's HCC tier.
- YOLO12x throughput on a V100 is not measured yet; two copies should cover 60 fps. The labeller logs frames per GPU.

## Humans

- Review the set-aside frames (`spool/aside/`, up to 2,000 kept).
- Label a fixed test set per field, which turns the report's agreement scores into accuracy.
