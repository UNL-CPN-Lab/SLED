# compute — where an app's heavy work runs

Shared by every app. An app names a tier; this folder knows how to reach it.

| tier | runs on | reached by | files |
|---|---|---|---|
| `edge` | the core machine's GPU (A2000), or its CPU without one | in process | `backends.py` |
| `hcc` | Tesla V100 at the Holland Computing Center (campus HPC) | SSH tunnel to port 9302 | `backends.py`, `hpc/yolo_job.slurm`, `hpc/tunnel_up.sh`, `hpc/stage_to_hcc.sh`, `hpc/hcc_infer_server.py` |
| `nersc` | A100 at NERSC Perlmutter (DOE leadership facility) | SSH tunnel to port 9303 | `backends.py`, `hpc/nersc_yolo_job.slurm`, `hpc/nersc_tunnel_up.sh`, `hpc/nersc_probe.sh` |
| `none` | nowhere: the work is skipped (transfer only) | — | `backends.py` |

`backends.py` is what the Video Analytics server calls (`COMPUTE_TIERS` and `CAMERA_SERVER_TIER` in
`../config.py`). `hpc/probe_offload.py` checks that a remote tier answers. App-specific remote work stays with its app:
the Continual Learning labeller and trainer in `../apps/continual_learning/hpc/`, the IQ signal reports in
`../apps/iq_streaming/hpc/`; both reuse the tunnel and job pattern in `hpc/`. Bulk Transfer and LiDAR Transfer can
end at an HPC node instead of the core (`BULK_SERVER_TIER`, `LIDAR_SERVER_TIER`, not used in the paper): their node
side is in `../apps/bulk_transfer/hpc/` and `../apps/lidar/hpc/`, and both are brought up by `hpc/sink_up.sh`.

Accounts, user names and site paths for `hpc/` are not in these files: they are the `HCC_*` and `NERSC_*` keys of
`../site.env` (copy `../site.env.example`). `stage_to_hcc.sh` copies the two the HCC job needs to `~/yolo_edge/site.env`.
