# E1AP audit for the 5+ PDU-session gNB (PHASE1_PLAN 6.2, D7), 2026-10-01

Read-only. The image's source tree was read by `docker create` (never started) + `docker cp` + `docker rm`
into the session scratchpad. Nothing was built, loaded or committed. Line numbers are the image's tree,
which is byte-identical to the repo working tree `ran/as-built/openairinterface5g` for every file below.

## 1. The base image

| item | value |
|---|---|
| tag / ID | `oai-gnb-slicing:v2.2-pcellfix` / `sha256:70ea0dfd155bd2364c212a76a199d0e2b80ddbe79ca88e67ff18a299b366b451` |
| created | 2026-09-20 00:25:49 -05:00 (buildkit, 21 layers, 7.86 GB). Not in `log/BUILDS.md`. |
| tree | `/root/openairinterface5g` (no `.git` in the image) |
| build dir | `cmake_targets/ran_build/build`: ninja, `AVX512:BOOL=OFF`, `AVX2:BOOL=ON`, `OAI_USRP:BOOL=ON`, rfsim and vrtsim ON, `T_TRACER:BOOL=ON`, `ENABLE_TELNETSRV:BOOL=ON`, `CCACHE_ACTIVE:BOOL=ON`, `CMAKE_BUILD_TYPE` empty |

**pcellfix is present.** md5 of the image's files against the repo:

| file | image | working tree | HEAD |
|---|---|---|---|
| openair2/RRC/NR/rrc_gNB.c | 5f1e195dab3f | 5f1e195dab3f | 8652a98eeb95 |
| openair2/RRC/NR/rrc_gNB_NGAP.c | d6ca9a3e03dc | d6ca9a3e03dc | 16ebfef435c0 |
| openair2/COMMON/e1ap_messages_types.h | cf736622febf | same | same |
| openair2/E1AP/lib/e1ap_bearer_context_management.c | 75aa7e9ede3f | same | same |
| openair2/LAYER2/nr_pdcp/cucp_cuup_handler.c | 6d904c79814a | same | same |
| openair2/RRC/NR/rrc_gNB_radio_bearers.c | 53c79d927208 | same | same |

The two RRC files equal the working tree (with the uncommitted pcellfix edits: the PCell added on the
`fallback_rrc_setup` path, and `DevAssert(cell)` turned into a guard in `rrc_gNB_send_NGAP_NAS_FIRST_REQ`),
not HEAD. So **patch 0001 is not needed**. Caveat: an identical tree does not prove the deployed binary was
built from it; `in_container_build.sh` checks the pcellfix log literal is in the rebuilt binary.

## 2. Where E1AP_MAX_NUM_PDU_SESSIONS (4) bites

`e1ap_messages_types.h:38`. It sizes `pduSession[]` in `e1ap_bearer_setup_req_t`, `pduSession[]`,
`pduSessionMod[]`, `pduSessionRem[]` in `e1ap_bearer_mod_req_t`, `pduSession[]` in
`e1ap_bearer_setup_resp_t`, and `pduSessionMod[]` in `e1ap_bearer_modif_resp_t`. It is OAI's array size
only: the ASN.1 bound `maxnoofPDUSessionResource` is 256 (38463-g80.R16.78.0.asn:4666), so the codec needs
no ASN.1 change.

**Append path (the documented crash).** `append_e1_drb_mod_req` (rrc_gNB.c:1099-1135) adds a PDU-session
entry per new session id under `DevAssert(req->numPDUSessionsMod < E1AP_MAX_NUM_PDU_SESSIONS)` (:1124).
The check is on the count before the increment, so 4 sessions fit and the 5th exits the gNB. Callers:

| caller | line | loops over | reached when |
|---|---|---|---|
| `cuup_notify_reestablishment` | :1155 | every DRB of the UE | RRC re-establishment (:977, :2654). With 5 slices the first re-establishment exits the gNB |
| `e1_send_bearer_updates` | :2490 | the DRBs in the F1 UE context setup/modification response | every DRB (re)configuration from the DU (:2652, :2803) |
| `e1_request_pdcp_status`, `e1_notify_pdcp_status` | :2517, :2540 | every DRB | inter-CU handover only |

**Setup path (silent).** `trigger_bearer_setup` (rrc_gNB_NGAP.c:380) writes
`bearer_req.pduSession[bearer_req.numPDUSessions++]` for each of `n` sessions with no bound check; `n`
comes from NGAP (up to `NGAP_MAX_PDU_SESSION` = 256). Today a single setup request carries one session,
but an Initial Context Setup that restores 5+ sessions would write past a stack array with no assert.
**0002 adds a bound check** (LOG_E and stop; the sessions left out get no bearer).

**CU-UP loops** (cucp_cuup_handler.c, direct mode):
- `e1_bearer_context_setup` (:180): copies `req->numPDUSessions` entries into `resp.pduSession[]`, bounded
  by the request. Fine.
- `e1_bearer_context_modif` (:306): the modify loop is bounded. The remove loop (:395) writes
  `modif.pduSessionMod[i]` for `i < numPDUSessionsRem` and keeps incrementing `numPDUSessionsMod`, so
  with both lists present it overwrites modify entries and the count can exceed the array.
  **Pre-existing, not reached** by setup or re-establishment (modify only). Flagged, not patched.

**E1AP codec** (openair2/E1AP/lib/e1ap_bearer_context_management.c). Encoders loop over the struct's
counts. Decoders copy `list.count` items into the fixed arrays **without checking list.count <= MAX**
(:740 setup request, :1010 setup response, :1869/:1882 modification request, :2366 modification
response): an oversized message from a peer would overflow. This gNB is monolithic and E1 is a direct
function call (`cucp_cuup_direct.c` / `cuup_cucp_direct.c`), so the codec is not on our path. If a split
CU-CP/CU-UP is ever used, add `list.count <= E1AP_MAX_NUM_PDU_SESSIONS` checks there first.

## 3. Cost of raising it to 8

Measured with a `sizeof` probe compiled against the image's header (gcc, x86-64):

| struct | MAX 4 | MAX 8 | where it lives |
|---|---|---|---|
| e1ap_bearer_setup_req_t | 210 KB | 421 KB | stack: trigger_bearer_setup |
| e1ap_bearer_mod_req_t | 630 KB | 1.26 MB | stack: all four append callers, rrc_gNB_NGAP.c:1599 |
| e1ap_bearer_setup_resp_t | 274 KB | 547 KB | stack: CU-UP e1_bearer_context_setup |
| e1ap_bearer_modif_resp_t | 548 KB | 1.10 MB | stack: CU-UP e1_bearer_context_modif |

- In direct mode the RRC frame and the CU-UP frame are on one thread: about 2.4 MB at 8 (about 1.2 MB at 4).
  OAI sets no pthread stack size (only the T tracer calls `pthread_attr_setstacksize`), so tasks get the
  default, RLIMIT_STACK at start: 8 MB unless changed, and compose.yaml sets no stack ulimit. It fits.
  **[U]** confirm `ulimit -s` in the rfsim smoke-test container.
- ITTI allocates each message at its own type's size (intertask_interface.cpp:92), so only E1AP messages
  grow: the CU-UP -> RRC modification response becomes a 1.1 MB malloc per message.
- The header is in the ITTI message union, so most of openair2/openair3 recompiles [E: tens of minutes on
  8 cores]. `in_container_build.sh` rebuilds `nr-softmodem` plus every CMake target with an object that
  includes the header (from `ninja -t deps`), with the cached config, and never re-runs cmake.

## 4. Other per-UE limits at 5-6 slices

| limit | value | status |
|---|---|---|
| gNB `MAX_NUM_SLICE` (nr_mac_gNB.h:101) | 8 | `SL_info.list[MAX_NUM_SLICE + 1]` (nr_mac_gNB.h:628) = 9 slots: slice 0 + 7 snssaiList entries + the NULL terminator fit exactly; s5 uses 6 entries |
| gNB UL `nr_ul_hard_slice_select` | 8 slices | fine |
| UE cap8 `ul_slice_lcids[8]` | 8 | fine (the as-built tree's 4-entry table is NOT what cap8 runs) |
| `E1AP_MAX_NUM_DRBS` | 32 | fine |
| open5gs `OGS_MAX_NUM_OF_SESS` per slice | 4 | handled by cutting the default slice to [srsapn] |

## 5. Not done

- No compile of the patched tree on the workstation (the full OAI build environment lives in the image).
  0002 only adds an `if`/`LOG_E`/`break` using fields the same function already uses, plus the constant.
- No rfsim test (5-6 sessions, and a re-establishment if one can be provoked): that is the gate for s5_iq_cl.
- `append_e1_drb_mod_req` still DevAsserts at 9+ sessions; unreachable with at most 6 slices. A softer
  `LOG_E; return false` is a one-line option if you want it.
