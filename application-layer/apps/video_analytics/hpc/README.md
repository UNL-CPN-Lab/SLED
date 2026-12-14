# Video Analytics: the code that runs on the HPC GPU node

When `CAMERA_SERVER_TIER` is `hcc` or `nersc`, the camera server (`../server.py`, on the core machine) does not run the detector itself. It rebuilds each frame from its UDP chunks and sends the finished JPEG over a TCP connection, through an SSH tunnel, to the server in this folder, which runs on a GPU node at the HPC site. The server sends back the detected boxes, its own timings and, if asked, the annotated JPEG. The radio side, the slice queues and every measurement stay on the core machine.

| file | what it is |
|---|---|
| `hcc_infer_server.py` | the GPU server. It loads YOLO weights once (Ultralytics; the paper used `yolo11n.pt`), listens on one TCP port, decodes each JPEG and runs up to `--batch-max` waiting images in one model call. The request and reply format is at the top of the file. Needs Python with `torch`, `ultralytics` and `Pillow`; `opencv-python` is optional and makes decoding faster |
| `yolo_job.slurm` | starts the server at HCC (Swan): 1 V100, qos `short`, 4 h |
| `nersc_yolo_job.slurm` | starts the server at NERSC (Perlmutter): 1 A100 on a shared node, qos `shared` |

These three files are copies of the ones in `../../../compute/hpc/`, kept here so the app's remote code sits next to the app. The bring-up scripts (`stage_to_hcc.sh`, `tunnel_up.sh`, `nersc_tunnel_up.sh`, `probe_offload.py`) and the steps are in `../../../compute/hpc/`, and `stage_to_hcc.sh` copies the files from there. If you change one of these files, change both copies.

The job scripts read the Python path and the weights path from `~/yolo_edge/site.env` (written by `stage_to_hcc.sh` from your `site.env`). The account goes on the `sbatch` command line.
