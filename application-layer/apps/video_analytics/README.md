# Video Analytics (eMBB-VA)

The robot's camera streams JPEG frames to an object detector and gets the annotated frames back.

| part | file | what it does |
|---|---|---|
| client (UE) | `client.py` | reads frames from `data/`, cuts each into 1,400 B chunks, sends them over UDP on the camera slice (`CAMERA_TUNNEL`), paced by `CAMERA_PACE_US`; reassembles the annotated replies |
| server (core) | `server.py` | rebuilds each frame from its chunks, queues it, runs detection on the tier `CAMERA_SERVER_TIER` names (`compute/backends.py`), sends the annotated frame back down the same slice |
| remote detector (HPC GPU node) | `hpc/` | for the `hcc` and `nersc` tiers: the YOLO server that runs on the GPU node (`hcc_infer_server.py`) and the Slurm jobs that start it at HCC and NERSC; see `hpc/README.md` |
| data | `data/` | not included in this release: the paper used 300 JPEG frames, 640x360, median 36.2 kB (any folder of `.jpg` works: `IMAGE_POOL` in `config.py`); `data_640/` (untracked) holds 1,000 larger photos |

Settings: the `CAMERA_*` and `SERVER_REPLY_MODE` entries in `../../config.py`. The wire format is in
`../../common/protocol.py`; the run-wide description, addressing and testing are in `../../README.md`.
Continual Learning reuses this client and server with its labeller on HCC (`../continual_learning/`).
