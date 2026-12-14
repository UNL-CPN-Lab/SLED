# SLED: Sensor SLicing from Edge to Datacenter

**OCUDU gNB with sensor-level slicing**

Reference implementation for the paper:

> Alan Subedi\*, Avhishek Biswas\*, Apala Pramanik, Amlan Balabantaray, Mikhail Titov, Santosh Pitla, Ozgur Kilic, Mehmet C. Vuran.
> *"SLED: Sensor SLicing from Edge to Datacenter."* IEEE AIoT 2026. (\*equal contribution)

This folder is the full OCUDU gNB source tree with **SLED** (sensor-level slicing) built into the scheduler and MAC.
It is the second RAN implementation of the paper, next to [`../OAI/`](../OAI/), and the one behind the OCUDU bars of
Fig. 7 (Sec. V-C2). OCUDU's own README is [`README.OCUDU.md`](README.OCUDU.md).

| | |
|---|---|
| Upstream base | CUDA-accelerated OCUDU, branch `nvcuda_accel_02` @ `b708b13` |
| SLED changes | 13 commits, 46 files, +3468 / -25 lines ([`misc/ran/vs-upstream/`](misc/ran/vs-upstream/)) |
| Paper result | Fig. 7: N = 3, 5, 7 slices on one UE, RF simulation; data in [`../../experiment-data/fig7-scalability-ocudu-vs-oai/`](../../experiment-data/fig7-scalability-ocudu-vs-oai/) |

## How it works

The slice policy is OCUDU's own `slicing` list in the gNB YAML, one entry per S-NSSAI; with SLED on,
`max_prb_policy_ratio` is the slice's share of the slots (its TDM weight):

```yaml
  slicing:
    - { sst: 1, sd: 1, sched_cfg: { max_prb_policy_ratio: 60 } }
    - { sst: 1, sd: 8, sched_cfg: { max_prb_policy_ratio: 30 } }
    - { sst: 1, sd: 3, sched_cfg: { max_prb_policy_ratio: 10 } }
```

SLED is off unless the gNB process has `OCUDU_SLICE_TDM=1` in its environment; without it the gNB runs OCUDU's
standard PRB-ratio slicing. The runs of the paper also set `OCUDU_SLICE_TDM_DL_FIXED_DEBIT=1`.

| variable | effect |
|---|---|
| `OCUDU_SLICE_TDM=1` | SLED on: every DL and UL slot belongs to one slice |
| `OCUDU_SLICE_TDM_DL_FIXED_DEBIT=1` | the DL credit round robin charges the slot's winner a fixed 100 credits (as the OAI implementation does) |
| `OCUDU_SLICE_TDM_UL_FALLBACK=1` | a UL slot whose owner has no data may go to another slice (off in the paper) |
| `OCUDU_SLICE_HINT_PERIOD_MS=N` | period of the slice hint MAC CE, 1-1000 ms (default 10) |

- **Downlink:** credit-based slot ownership. Each slot, every slice with data earns credit in proportion to its weight;
  the slice with the most credit owns the slot and pays for it; a lone active slice owns the slot without earning or
  paying.
- **Uplink:** deterministic slot ownership by weight. The owner of each uplink slot is a function of the frame number,
  the slot and the weights (reduced by their greatest common divisor: 60/30/10 gives 6/3/1 consecutive slots). A slice
  hint MAC CE (3 octets on a DL-SCH LCID that TS 38.321 reserves, `0b101110`) tells the UE each of its slices: slice
  identifier, LCID of its data bearer and weight. The UE runs the same function and fills each grant only from the
  slot owner's logical channels.
- **Logical channel groups:** each DRB gets its own logical channel group, so the UE's buffer status is reported per
  slice (up to 7 slices).

### Where the SLED changes are

| Path | What it does |
|---|---|
| `lib/scheduler/slicing/slice_tdm*.{h,cpp}` | slot ownership: DL credit round robin, UL slot map by weight |
| `lib/scheduler/slicing/inter_slice_scheduler.*`, `ran_slice_candidate.h`, `slice_ue_repository.cpp` | hands each slot to the owning slice only |
| `lib/scheduler/ue_scheduling/intra_slice_scheduler.*`, `ue_context/logical_channel_system.*` | slice hint CE scheduling; the CEs leave room for data in the TB |
| `lib/mac/mac_dl/dl_sch_pdu_assembler.*`, `include/ocudu/ran/logical_channel/lcid_dl_sch.h` | slice hint MAC CE encoding |
| `lib/du/du_high/du_manager/ran_resource_management/du_bearer_resource_manager.cpp` | one logical channel group per DRB, starting at 1 |
| `include/ocudu/scheduler/config/slice_tdm_env.h`, `slice_rrm_policy_config.h`, `scheduler_expert_config.h` | the environment switches and the slice weights |
| `apps/units/flexible_o_du/o_du_high/du_high/du_high_config_*` | YAML parsing and validation; start-up warning when weights are set but SLED is off |
| `lib/phy/cuda/src/{nr_constants,transport_block}.cu` | CUDA PDSCH: code-block count of transport blocks without filler bits (not used in Fig. 7, CPU L1) |
| `lib/ran/band_helper.cpp`, `lib/scheduler/cell/cell_harq_manager.*`, `lib/phy/upper/upper_phy_factories.cpp` | interoperation with the OAI UE (n46 CORESET#0 table, k1/k2 range) and the GPU decoder pool cap |
| `tests/unittests/scheduler/slicing/`, `tests/unittests/scheduler/scheduler_slice_tdm_test.cpp`, `tests/unittests/du_manager/du_bearer_slice_tdm_test.cpp`, `tests/unittests/mac/dl_sch_pdu_assembler_test.cpp` | unit tests (slot ownership checked against reference hashes) |
| `configs/gnb_n46_40mhz_slicing_tdm_*.yml` | example configurations |

The full diff against upstream `b708b13` is [`misc/ran/vs-upstream/ALL-sled.patch`](misc/ran/vs-upstream/ALL-sled.patch)
(per-commit list in `COMMITS.txt`, file list in `STAT.txt`).

### What is in `misc/`

| Path | Contents |
|---|---|
| [`misc/ran/vs-upstream/`](misc/ran/vs-upstream/) | the diff of this tree against upstream OCUDU `b708b13` |
| [`misc/ue/patches/`](misc/ue/patches/) | the UE used in Fig. 7 (both stacks), as patches to the OAI nrUE (below) |
| [`misc/oai-gnb/`](misc/oai-gnb/) | the one change the OAI gNB of Fig. 7 had: no PDSCH in the mixed slot (`NO_MIXED_SLOT_DATA=1`); applies to [`../OAI/`](../OAI/) |
| [`misc/sim/`](misc/sim/) | the RF-simulation set-up of Fig. 7: ZMQ-to-rfsim IQ bridge, gNB and UE configurations, Open5GS core with one UPF per slice, Dockerfiles, run and parse scripts |

## Build

The tree builds like stock OCUDU (`README.OCUDU.md`; user manual at https://docs.ocudu.org). For the simulation,
the gNB needs the ZeroMQ radio driver (`-DENABLE_ZEROMQ=ON`). The image of the paper, `ocuslice-zmq-x86`, was built
with `misc/sim/docker/Dockerfile.ocuslice.x86` (CUDA build for an x86 GPU, `CUDA_ARCH=86`, ZeroMQ on; the slicing unit
tests run inside the build):

```bash
docker build -f misc/sim/docker/Dockerfile.ocuslice.x86 --build-arg BUILDER_IMAGE=<builder> \
    --build-arg CUDA_ARCH=86 --build-arg EXTRA_CMAKE_ARGS=-DENABLE_ZEROMQ=ON -t ocuslice-zmq-x86 .
```

The builder image adds ZeroMQ and ccache (`Dockerfile.builder-zmq`) to a CUDA + UHD 4.8 base
(`Dockerfile.base.arm64`, written for the DGX Spark; the x86 builder used a CUDA 12.8 x86 base image, whose exact
recipe was not recorded). In the simulation every L1 component runs on the CPU (`*_acceleration_mode: disabled` in
the configurations).

## The UE (Fig. 7, both stacks)

Both gNBs served the same UE: the OAI nrUE (`nr-uesoftmodem`, OAI `develop` 2026.w39, CPU build, rfsim radio) with
the SLED UE changes and six fixes found in this work:

| patch | what |
|---|---|
| `0000-sled-ue-mac.patch` | SLED in the UE MAC: slice hint CE handling, UL grant filled only from the slot owner's logical channels, shared UL slot map |
| `0003` | PDCP t-Reordering runs on every DRB (DRB 6 and up stalled the DL at N = 7) |
| `0004` | 256QAM LLR stores unaligned (crash at 256QAM with CSI-RS) |
| `0005` | UL logical channel prioritization over the slot owner's LCID and the control LCIDs only |
| `0006` | CQI from the configured `cqi-Table` (table2 at 256QAM) |
| `0007` | a corrupt DL MAC PDU delivers nothing (TS 38.321 5.13 drops at least that subPDU and the ones after it); RRCReject ignored unless T300 or T319 runs (TS 38.331 5.3.15.1) |
| `0008` | RLC UM keeps the SDU when the grant leaves only 2 bytes (also in stock OAI) |

The patches apply in order (`git apply`, from the OAI tree root) to the UE source the runs used, which is OAI
2026.w39 with a GPU physical-layer backend that the CPU build does not use; that source is not part of this release.
Applying them to stock OAI 2026.w39 is not verified. The OAI bars of Fig. 7 used the same UE binary, linked with the
OAI gNB's rfsim library.

## Running the Fig. 7 set-up

All on one x86 host (the runs used 32 threads): Open5GS core with one UPF per slice, the gNB, the IQ bridge and the
UE in Docker. Scripts in `misc/sim/scripts/` as they ran (paths are relative to the lab's working folder; see the
header of each):

| script | does |
|---|---|
| `../core/run_core.sh up` | the core: AMF/SMF and one UPF per slice (`core/net-10.79.0-7slice/`), subscribers seeded |
| `vc2_run.sh TAG N [UL_S DL_S]` | one run: gNB (`GNB_KIND=oai` for the OAI gNB), bridge (`bridge/zmq_rfsim_bridge.cpp`), UE, one saturating iperf3 UDP flow per slice, 240 s wall UL then 240 s wall DL |
| `vc2_campaign.sh CAMP "3 5 7" TRIALS` | repeated runs, retried when a run fails its checks |
| `vc2_u50.sh`, `vc2_oai_ourue.sh` | the OCUDU (50 / 36 / 36 runs) and OAI (35 per N) campaigns of Fig. 7 |
| `vc2_parse.py RUN` | per-slice throughput of a run, per simulated second (the simulator runs slower than real time; its clock factor is divided out) |

Configurations: `conf/ocudu/` (gNB YAML per N, `ssb_period` 20 ms, 256QAM, DCI 1_1; UE configuration; UE capability
with 256QAM), `conf/oai/` (OAI gNB per N with no data in the special slot, slice policies). Weights:
N = 3: 60/30/10; N = 5: 35/20/20/15/10; N = 7: 30/15/15/10/10/10/10. The SIM keys are the OAI test values.

## License

The OCUDU source remains under its own license (BSD-3-Clause-Open-MPI, `LICENSE`, with third-party licenses in
`LICENSES/` and `COPYRIGHTS.txt`). The SLED additions (the changes listed above and everything under `misc/`) are
covered by the SLED license in [`../OAI/LICENSE`](../OAI/LICENSE).
