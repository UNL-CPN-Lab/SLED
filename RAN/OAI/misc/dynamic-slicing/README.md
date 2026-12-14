# Runtime slice control over E2

The gNB applies a new slice policy (per-slice `min/dedicated/max` ratios, activation or pooling of a
pre-provisioned S-NSSAI) at a slot boundary through the API in
`openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_slice_ctrl.{c,h}`; DL and UL TDM credits are reset on apply.
Two control paths drive that API: the telnet module `telnetsrv_slice` (`slice show`, `slice ratio ...`,
`slice policy ...`, `slice activate ...`, `slice deactivate ...`) and the E2 SLICE service model in
`openair2/E2AP/RAN_FUNCTION/CUSTOMIZED/ran_func_slice.c`.

| Path | Contents |
|---|---|
| `flexric/0001-slice-sm-ratio-alg-xapp-ctrl-race-fix.patch` | FlexRIC patch, base commit `6a595d8b243601b7148f60b5cb2cec47658e58c5` (https://gitlab.eurecom.fr/mosaic5g/flexric): SLICE SM algorithm `SLICE_ALG_SM_V0_RATIO` with per-slice byte/PRB counters, RIC CONTROL FAILURE outcome, 100 ms / 1000 ms indication periods, xApp control race fix |
| `slice_dyn_xapp/` | xApp source (`slice_dyn_xapp.c`, `CMakeLists.txt`); built inside the patched FlexRIC tree as `examples/xApp/c/slice_dyn` |

Build order: check out FlexRIC at the base commit, apply the patch, build and install FlexRIC (service
model libraries in `/usr/local/lib/flexric`), then build the gNB with `-DE2_AGENT=ON -DE2AP_VERSION=E2AP_V2
-DKPM_VERSION=KPM_V2_03` and the patched tree at `openair2/E2AP/flexric`. The gNB connects to the
nearRT-RIC through an `e2_agent` block in `gnb.conf` (`near_ric_ip_addr`, `sm_dir`). The xApp commands are
`show`, `ratio <sst> <sd> <min> <ded> <max>`, `policy sst:sd:min:ded:max ...`,
`add-sensor <sst> <sd> <ratio>`, `remove-sensor <sst> <sd>`, `serve [--port] [--bind]` and `repl`.
These components correspond to the images `oai-gnb-slicing:v2.7-dyn-e2-ultdm-wip` and `flexric-ric:dyn`.
