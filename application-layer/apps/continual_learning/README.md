# Continual-learning (CL) camera slice: how to run it

Code written by Anthropic Claude (Claude Code), direction by Avhi Biswas (2026). Design: `DESIGN.md`.

Every camera frame goes from the workstation to HCC, where YOLO12x labels and annotates it and YOLO12n learns from it
once, online. The UE gets the annotated image and the latest training report in every reply.

## Files

| file | what |
|---|---|
| `config_cl.py` | every setting: HCC paths and account, thresholds, spool limits, trainer and scorer settings |
| `cl_policy.py` | the three-way rule (train / set aside / "no weeds"), unchanged |
| `hpc/cl_label_server.py` | the labeller: YOLO12x on 2 GPUs, the reply, the spool, the report summary; `probe` subcommand |
| `hpc/cl_online_trainer.py` | `train` (YOLO12n, each frame once) and `score` (held-out scores -> report) |
| `hpc/cl_label_job.slurm`, `hpc/cl_train_job.slurm` | the two HCC jobs, 2 x V100, 8 CPUs, 6 h each, account `HCC_ACCOUNT` (site.env) |
| `hpc/cl_hcc_up.sh` | bring up / status / down, from the workstation |
| `selftest/test_cl.py` | offline tests (no radio, no GPU, no HCC) |
| `Archive/` | the two earlier designs and their code |

Changed outside this folder: `app_layer/compute/backends.py` (the remote reply's `train` field), `server/camera_server.py`
(forwards it to the UE and keeps `latest_train_report.json` next to its log), `client/camera_client.py` (keeps it next
to the run's results, adds `train_report` and `train_reports` to its SUMMARY).

## Run

1. **HCC login** (yours): fill the HCC keys of `app_layer/site.env` (from `site.env.example`), then
   `ssh <HCC_SSH_HOST>` once (password + Duo). It lasts about 8 h.
2. **Bring up HCC** from the workstation:
   ```bash
   app_layer/apps/continual_learning/hpc/cl_hcc_up.sh --submit
   ```
   This copies the code, copies `best_weed.pt` (119 MB) and fetches `yolo12n.pt` the first time, and submits both
   jobs (2 x V100 each, up to 6 h). It then waits for the labeller, opens the tunnel on 9302 and probes it. Without
   `--submit` it only reconnects to running jobs.
3. **Camera server on the `hcc` tier**: `CAMERA_SERVER_TIER = "hcc"` in `app_layer/config.py`, then the usual start.
4. **Run the camera** on the UE as usual (60 fps, pacing from the slice ratio). The UE saves
   `latest_train_report.json` with its results, and the SUMMARY carries the newest report.
5. **Watch:** `cl_hcc_up.sh --status` shows both jobs, the newest report and the trainer's progress.
6. **Finish:** `cl_hcc_up.sh --down` closes the tunnel and cancels both jobs. Everything stays under
   `<HCC_CL_ROOT>/`: `trained/` (the labelled frames used), `spool/aside/` (frames for human review),
   `checkpoints/` (YOLO12n), `reports/` (every report).

## The report the UE gets (in every reply)

```json
{"v": 1, "note": "vs YOLO12x labels, not ground truth",
 "steps": 1520, "frames_trained": 12160, "lag_s": 0.9, "frames_per_s": 62.0, "loss": 3.1, "stats_age_s": 1.2,
 "eval": {"map50": 0.41, "map": 0.22, "precision": 0.55, "recall": 0.47, "frames": 500,
          "map50_per_class": {"Palmer amaranth": 0.38, "Corn": 0.44}, "delta_map50": 0.02},
 "eval_age_s": 12.0}
```
The full report (per-class precision and recall too) is `reports/latest_report.json` at HCC, with history in
`reports/history/`.

## Tests

```bash
~/miniconda3/envs/sionna/bin/python app_layer/apps/continual_learning/selftest/test_cl.py
```
7 tests, about 10 s on 2 cores. They cover:
- the spool rules;
- the labeller behind the real protocol, with the camera server's own remote backend;
- the real YOLO12x on one bundle image;
- real YOLO12n online training on the CPU: each frame once, the weights change, the checkpoint is loadable and
  training resumes from it;
- the scorer with Ultralytics' validator;
- the pass-through to the UE.

Not covered offline: throughput on the V100s. The first HCC run shows it: the labeller logs frames per GPU, and the
report shows `frames_per_s` and `lag_s`.
