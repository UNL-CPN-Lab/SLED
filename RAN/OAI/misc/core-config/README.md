# core-config/ — the original shared Open5GS core (legacy, superseded by per-scenario cores)

This folder holds the Open5GS 5G-core configuration, subscriber seed, and slice-provisioning logic from the rfsim-multislice era, before the `configs/` scenario structure existed. It is **not** the live core: every deployment scenario under `configs/` carries its own `core/` directory (Alan Subedi's `config1`/`config2` cores are the canonical baseline), and nothing references this folder anymore — its last consumer, the rfsim multislice compose, was removed with the rest of the pre-scenario deployment generation on 2026-08-19. The folder is kept because its provisioning design is the ancestor of every scenario core and the documentation below still explains that design accurately.

Authorship note: in this branch's history the folder arrived whole in the 2026-07-29 unification commit (Avhi); it predates the scenario structure and is not Alan's work — his core configs live under `configs/config1-tdm/core/` and `configs/config2-multi-upf-tdm/core/`.

## The design (which every scenario core inherits)

A single-PLMN (`001-01`, TAC 7) Open5GS deployment that advertises a default S-NSSAI plus data slices, each slice mapped to its own DNN and its own UPF subnet, so multiple PDU sessions from one IMSI land on disjoint GTP tunnels. That per-slice-subnet layout is what makes per-slice delivered bytes directly readable from tunnel interface counters — the measurement backbone of the whole project. Subscriber provisioning is two-stage: the image's built-in entrypoint seeds a single-bearer subscriber from `subscriber_db.csv`, then `add_user_slices.py` (pymongo, idempotent delete-then-insert) replaces it with the multi-slice subscriber once MongoDB is up.

## Files

| file | role |
|---|---|
| `open5gs-5gc.yml` | the full 5GC config this stack loaded: all NFs, NGAP/GTP-U on 10.55.0.10, per-slice DNNs and `10.56.x.0/24` subnets |
| `open5gs-5gc.yml.in` | older template variant that also carries the 4G/EPC path; mounted historically but never passed to the 5GC |
| `add_user_slices.py` | MongoDB subscriber provisioning — writes the multi-slice subscriber (key/OPc matching the UE config, 5QI 9, 1 Gbps AMBR) |
| `startup.sh` | container entrypoint: launch 5GC, wait for Mongo, provision slices, wait |
| `startup-core.sh` | variant entrypoint that additionally daemonizes iperf3 servers on ports 5200–5210 for per-slice throughput tests; never referenced by any compose |
| `subscriber_db.csv` | the srsRAN-style single-UE seed (IMSI 001010000000001) consumed by the image's built-in provisioning |

Five backup/duplicate files (`*.presd12`, `*.bak6`, `*.bak_sd1234_*`) were removed 2026-08-19: the presd12 pair were byte-identical to the live files and the bak trio were 4-slice snapshots from the retired FDM era. All recoverable from git history.
