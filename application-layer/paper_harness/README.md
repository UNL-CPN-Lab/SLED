# paper_harness — the exact code the published campaigns ran

Kept unchanged so the published data stays reproducible. The campaign scripts (`finalpaper/scripts/ul_pass.sh`,
`dl_pass.sh`, and the copies in each dataset's `campaign/` folder) mount or stage these files.

| folder | what it is | used by |
|---|---|---|
| `udp_yolo/server.py` | the inference gateway (Video Analytics server of the paper era; a second instance, `blob-srv`, received LiDAR / Message Log) | `ul_pass.sh`, `dl_pass.sh` mount it into the gateway container |
| `ue_client/` | `udp_yolo_sender.py` (camera; pointed at a payload pool for LiDAR / Message Log), `robot_telemetry_sender.py` | staged on the UE by `ota_pass/stage_ue_generators.sh` |
| `ota_pass/` | `uldl_multi.sh`, the UE side of one pass (camera streams + iperf3 + telemetry), and `stage_ue_generators.sh`, which copies it, the senders and the frames to the UE's `/tmp` | `ul_pass.sh`, `dl_pass.sh` run `/tmp/uldl_multi.sh` on the UE |

The apps in `../apps/` are the current versions of the same programs; new experiments should use those.

These scripts target the lab's rig and repo layout (`finalpaper/scripts/` drives them). The UE host and user are
`UE_HOST` / `UE_USER` in `../site.env`; the senders' default server address is `CORE_PUBLIC_IP` from the
environment (the harness passes `--host` explicitly).
