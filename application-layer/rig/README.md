# rig — testbed staging that is not an app

| item | what it is |
|---|---|
| `six_slice/` | generated diffs that stage the gNB, core and UE configs for 3 to 6 slices (stages s2-s5). Stage `s3_cl_iq_tel` set the rig up for the paper's Table III (Continual Learning / IQ / Telemetry at 40/50/10). Its selftest and generator check the diffs against the current working tree, so they report drift as the tree moves |
| `rfsim_pass.sh` | runs the Video Analytics / Bulk Transfer / Telemetry set end to end on the RF simulator (`configs/config2-multi-upf-tdm`); paths updated 2026-10-27, not re-run since |

The UE host, user and repo path these scripts use are `UE_HOST`, `UE_USER`, `UE_REPO` in `../site.env`. The pass
scripts expect the lab repo's layout (`configs/`, `finalpaper/scripts/`); the repo root is found from the script's
own location. Its selftest (`six_slice/selftest/`) dry-runs the patches against those files, so it only passes in
the lab repo.
