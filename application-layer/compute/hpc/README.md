# HCC offload — cloud-tier GPU inference for the app layer

Moves the **inference hop** (and only that) of `udp_yolo/server.py` to an HCC
GPU node. The RAN-facing UDP protocol, every per-slice metric, and the
raw-UDP loss semantics stay byte-identical — the relay/measurement point stays
on the workstation; a completed JPEG rides a persistent TCP connection to the
GPU and detections (+ optional annotated JPEG for the DL echo) ride back.

```
UE cam ─UDP─> RAN slice ─> UPF ─> udp_yolo server (workstation, core netns)
                                     │ per-slice fair queues + GPU-budget admission
                                     │ --infer-backend tcp://10.55.0.1:9300
                                     ▼
                        SSH tunnel  0.0.0.0:9300 ──> login1 ──> cXXXX:9300
                                     ▼
                        hcc_infer_server.py  (V100/L40S, model resident)
```

Local A2000 ≈ 11.7 ms/frame vs HCC V100 ≈ 13.7 ms + ~3 ms network — HCC is
NOT a latency win; it buys **capacity** (bigger models, more parallel streams,
L40S/A100 tiers). The per-image timing CSV (`udp_yolo_timing.csv`) records
`offload_wall_ms` / `offload_net_ms` / remote `decode/infer` per frame, so
edge-vs-cloud is a measured comparison, not a guess.

## Files

`hcc_infer_server.py`, `yolo_job.slurm` and `nersc_yolo_job.slurm` are also copied to `../../apps/video_analytics/hpc/`, next to the app that uses them. If you change one, change both copies.

| file | role |
|---|---|
| `hcc_infer_server.py` | persistent TCP GPU server (runs on the compute node; model loads once, warm-up burned at start) |
| `yolo_job.slurm` | sbatch wrapper — writes `<node> <port> <jobid>` to `~/yolo_edge/server_node.txt` |
| `stage_to_hcc.sh` | copy kit to `hcc:~/yolo_edge/` over the SSH mux |
| `sink_up.sh` | bring-up of the Bulk Transfer and LiDAR Transfer ends on an HPC node (`../../apps/<app>/hpc/<app>_hpc_up.sh` call it); one ssh command per step, no waiting loop |
| `tunnel_up.sh` | open `ssh -L 0.0.0.0:9300:<node>:9300`, health-check, print the backend URL |
| `probe_offload.py` | health/latency probe (used by tunnel_up.sh; standalone too) |

## Bring-up (in order)

Fill the HCC keys of `app_layer/site.env` first (copy it from `site.env.example`): `HCC_SSH_HOST`, `HCC_USER`,
`HCC_ACCOUNT`, `HCC_WORK`, and `HCC_PYTHON` / `HCC_YOLO_WEIGHTS` if your venv or weights live elsewhere. The NERSC
tier uses the `NERSC_*` keys the same way (`nersc_tunnel_up.sh`, `nersc_yolo_job.slurm`).

```bash
ssh <HCC_SSH_HOST>                       # 1. YOU: password + Duo (mux persists ~8 h server-side)
app_layer/compute/hpc/stage_to_hcc.sh    # 2. copy kit + env sanity check; prints the exact sbatch line
ssh <HCC_SSH_HOST> 'cd ~/yolo_edge && sbatch -A <HCC_ACCOUNT> yolo_job.slurm'   # 3. allocate the GPU
#    (queue wait: seconds when idle GPUs exist — small/short jobs backfill well;
#     can be minutes-hours when the gpu partition is saturated. Check:
#     ssh <HCC_SSH_HOST> 'squeue -u <HCC_USER> -n yolo-edge')
app_layer/compute/hpc/tunnel_up.sh       # 4. tunnel + probe (rerun any time)
# 5. point the app server at it (it runs in the core netns): COMPUTE_TIERS["hcc"] in config.py,
#      tcp://10.55.0.1:9300 (the docker host as the core container sees it)
```

## Teardown

```bash
pkill -f 'ssh .*-L 0.0.0.0:9300:'        # tunnel
ssh <HCC_SSH_HOST> 'scancel <jobid>'                # release the GPU (be a good citizen)
```

## Gotchas (each cost us a debugging round — read before touching)

1. **127.0.0.1 inside the container is NOT the host.** yolo-srv runs with
   `--network container:open5gs-cp`; from there the tunnel entrance is the
   HOST's bridge IP (`10.55.0.1` on the rfsim net). That's why `tunnel_up.sh`
   binds `0.0.0.0`, and why the backend URL differs host vs container.
2. **Duo/session expiry (~8 h, server-side).** When it fires, the mux dies:
   tunnel drops, `remote_failures` starts counting on the app server (loudly —
   never a silent local fallback). Recovery = `ssh <HCC_SSH_HOST>` (you), rerun
   `tunnel_up.sh`.
3. **qos `short` = 6 h walltime max, and long jobs queue badly.** The slurm file
   asks for 4 h, 1 GPU, 4 CPUs — small enough to backfill. When the job ends,
   `server_node.txt` goes stale; `tunnel_up.sh` detects that and tells you to
   resubmit (the node usually CHANGES — always re-tunnel).
4. **First frame after job start is warm, not cold** — the server burns the
   ~7 s CUDA/cuDNN cold-start in its own warm-up before `READY`. If probe
   latency looks 100× off, the job just started or the GPU is shared.
5. **GPU tier matters.** Plain `--gres=gpu:1` lands on whatever backfills first
   (often V100, sometimes P100 — old). `sbatch --gres=gpu:l40s:1` forces the
   Ada tier that actually beats the local A2000, at the cost of queue time.
6. **Don't scp without the mux** — every ssh/scp here rides the ControlMaster;
   with it dead you get `Permission denied (gssapi...)`, which looks like an
   account problem but is just the missing Duo session (see 2).

## Wire protocol (framed TCP, big-endian)

```
request : [u32 req_id][u8 flags(bit0=annotated)][u8 jpeg_quality][u32 img_len][img]
response: [u32 req_id][u32 json_len][json][u32 ann_len][annotated]
json    : {ok, n_dets, boxes<=32, decode_ms, infer_ms, annotate_ms, total_ms,
           device, host}     # all remote times are durations (clock-skew-free)
```

Workstation-side derivation: `offload_net_ms = offload_wall_ms − remote total_ms`.
