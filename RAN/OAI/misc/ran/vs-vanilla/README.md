# CPN Agentic 6G RAN Developer - Workflow Documentation

**Baseline:** OAI-5G  **Ours:** gNB scheduler **v8.5.0** / UE MAC **v2.0.0** (images `oai-gnb-slicing:v2.1-tdm`, `oai-nr-ue-slicing:v2.1-tdm`), preserved as this repository's root source tree ([`../../../`](../../../))


---

## Scheduler and Core files changed by Agent 

Total diff vs vanilla is 2525 lines across 38 files. **Six files carry the whole story** (~1,790 lines, 71%).

| # | File | Lines | What to say about it |
|---|---|---|---|
| 1 | [`openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c`](../../../openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c) | **1190** | **The core.** Downlink slice selection, weighted round-robin, per-slot slice ownership, and the LCID filter that guarantees one transport block carries exactly one slice's data. |
| 2 | [`openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_ulsch.c`](../../../openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_ulsch.c) | **236** | Uplink slice selection + per-slice PRB caps. The v8.5.0 rework that fixed gNB/UE disagreeing on slot ownership. |
| 3 | [`openair2/LAYER2/NR_MAC_COMMON/nr_mac_common.c`](../../../openair2/LAYER2/NR_MAC_COMMON/nr_mac_common.c) | **62** | **The elegant bit — lead with this.** `nr_ul_slice_index_for_slot()`: one deterministic function compiled into *both* gNB and UE, so the two ends agree on who owns each uplink slot with **zero per-slot signalling**. |
| 4 | [`openair2/LAYER2/NR_MAC_gNB/nr_mac_gNB.h`](../../../openair2/LAYER2/NR_MAC_gNB/nr_mac_gNB.h) | **100** | The data model: slice structs, per-UE slice state, byte budgets. Shows the design, not just the edits. |
| 5 | [`openair2/LAYER2/NR_MAC_UE/nr_ue_procedures.c`](../../../openair2/LAYER2/NR_MAC_UE/nr_ue_procedures.c) + [`nr_ue_scheduler.c`](../../../openair2/LAYER2/NR_MAC_UE/nr_ue_scheduler.c) | **153** | UE side: receives the slice-hint MAC control element, applies owner-priority logical-channel filtering with work-conserving fallback. |
| 6 | [`openair2/GNB_APP/gnb_config.c`](../../../openair2/GNB_APP/gnb_config.c) | **49** | Policy plumbing: `SliceConf` → [`slice_policy.json`](../../configs/config4-n46-5500/slice_policy.json) → live ratios. Changing 60/30/10 is a JSON edit + restart, no rebuild. |

Per-file patches are in this directory (`*.patch`), plus [`ALL-slicing-core.patch`](./ALL-slicing-core.patch) (2238 lines) for the whole set in one file.

---

## What the AI actually added

Not "edits to existing code" — these are new constructs that did not exist in OAI.

### 1. Six new functions

| Function | Where | What it does |
|---|---|---|
| **`nr_ul_slice_index_for_slot()`** | [`nr_mac_common.c`](../../../openair2/LAYER2/NR_MAC_COMMON/nr_mac_common.c) | **The centrepiece.** Given `(frame, slot, weights)`, returns which slice owns this uplink slot. Compiled into **both** gNB and UE. |
| `nr_update_slice_policy()` | [`gNB_scheduler_dlsch.c`](../../../openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c) | Parses [`slice_policy.json`](../../configs/config4-n46-5500/slice_policy.json) into live per-slice ratios (json-c) |
| `nr_store_dl_slice_info()` | [`gNB_scheduler_dlsch.c`](../../../openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c) | Maps each logical channel to its slice, per UE |
| `nr_get_ue_active_slice_list()` | [`gNB_scheduler_dlsch.c`](../../../openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c) | Which slices actually have data buffered right now |
| `nr_slice_preprocess()` | [`gNB_scheduler_dlsch.c`](../../../openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c) | Slice selection (superseded by inline logic; retained) |
| `post_process_dlsch_into()` | [`gNB_scheduler_dlsch.c`](../../../openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c) | Refactor of OAI's PDU assembly, parameterised by target so a second PDSCH could be built off-thread |

### 2. A new protocol message — `NR_MAC_CE_SLICE_HINT`

A **custom MAC control element** on reserved LCID `0x2E`, designed end to end. This is a genuine air-interface protocol extension, not a config change:

```c
typedef struct {
  uint8_t SLICE_ID;     // Slice ID (informational)
  uint8_t TARGET_LCID;  // LCID to prioritise for UL (0xFF = drain all)
  uint8_t TARGET_SLOT;  // v8.5.0: repurposed to carry the slice's policy weight
} __attribute__((__packed__)) NR_MAC_CE_SLICE_HINT;
```

Note the v8.5.0 refinement: the third byte originally carried a slot number and was **repurposed to carry the policy weight** — so the UE learns the ratios themselves and can compute slot ownership independently, instead of being told slot by slot.

### 3. New data structures ([`nr_mac_gNB.h`](../../../openair2/LAYER2/NR_MAC_gNB/nr_mac_gNB.h))

`NR_slice_info_t`, `NR_slice_prb_policy_t`, `NR_Slices_t`, `nr_macrlc_slice_info_t`, `nr_slice_stats_t`, plus per-UE slice state (`slice_for_this_sched`, `slice_byte_budget[]`, `dl_sl_info[]`, `avail_slice_list[]`) and `SL_iterator` — a slice-iteration macro mirroring OAI's own `UE_iterator`, i.e. written to match house style. `MAX_NUM_SLICE 8`.

### 4. Two new methods added

Both are described in the doc comment of `nr_ul_slice_index_for_slot()` — quote it verbatim to a sceptical audience:

> *The mapping indexes UL-capable slots by their **rank inside the frame** (fair for any TDD
> pattern, unlike a raw `slot%N` which skews when UL slots sit at fixed indices). Weights are
> **reduced by their GCD** so bursts stay short (60/30/10 -> 6/3/1).*

- **TDD-aware ranking.** In TDD only some slots are uplink. A naive `slot % num_slices` lands unevenly on them and silently skews the ratios. Counting only UL-capable slots fixes it for *any* TDD pattern.
- **GCD reduction.** 60/30/10 reduces to 6/3/1, so the cycle is 10 slots instead of 100 — the 10 % slice waits ~4.5 ms rather than ~45 ms. Same ratios, 10x better latency.

Neither is obvious, and both are the difference between "ratios roughly hold" and the measured 59.7/30.3/10.0 %.

---

# The five capabilities we added

Each one names the files to open and says, in plain English, what changed. Annotated C (added code, explained block by block) is in [`annotated/`](./annotated) — read that rather than the raw patches.

---

## 1. RRM policy — the network operator can state what each slice is owed

**What it is.** RRM = Radio Resource Management. A small JSON file declares each slice's share of the radio. Vanilla OAI has no such concept: there is nothing to express "this traffic is entitled to 30%".

**What we changed.** A new gNB config key `SliceConf` points at a policy file. At startup the gNB reads it and attaches a ratio to every slice. Changing the split is a text edit and a container restart — **no recompile**.

| File | Look at | What it does |
|---|---|---|
| [`slice_policy.json`](../../configs/config4-n46-5500/slice_policy.json) | whole file | the policy itself: `rrmPolicyRatio` per slice |
| [`MACRLC_nr_paramdef.h`](../../../openair2/GNB_APP/MACRLC_nr_paramdef.h) | L83 | new config key `SliceConf` |
| [`gnb_config.c`](../../../openair2/GNB_APP/gnb_config.c) | L1659-1706 | builds the slice list from the `snssaiList` in `gnb.conf` |
| [`gNB_scheduler_dlsch.c`](../../../openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c) | **L735-819** | `nr_update_slice_policy()` parses `rrmPolicyRatio` (json-c) |

Annotated: [`config_and_ce.annotated.c`](./annotated/config_and_ce.annotated.c)

> Honest note: the JSON accepts `min_ratio`, `max_ratio` and `dedicated_ratio`, but only
> **`max_ratio`** actually drives scheduling. The other two are parsed and ignored.

---

## 2. Slice-aware MAC scheduling — the scheduler learns who each packet belongs to

**What it is.** Vanilla OAI's scheduler sees only "logical channels" — anonymous data queues. It has no idea two queues belong to different customers. Before you can guarantee anyone a share, the scheduler has to know who is who.

**What we changed.** Every logical channel is now tagged with the slice it belongs to, and each slot the scheduler works out which slices actually have data waiting.

| File | Look at | What it does |
|---|---|---|
| [`gNB_scheduler_dlsch.c`](../../../openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c) | **L835** | `nr_store_dl_slice_info()` — maps each logical channel to its slice |
| same | **L865** | `nr_get_ue_active_slice_list()` — which slices have data buffered right now |
| [`nr_mac_gNB.h`](../../../openair2/LAYER2/NR_MAC_gNB/nr_mac_gNB.h) | L602-641, L748-767 | the slice data model + per-UE slice state |

Annotated: [`nr_mac_gNB_h.annotated.c`](./annotated/nr_mac_gNB_h.annotated.c)

---

## 3. Credit-based TDM scheduling — turning ratios into slot ownership

**What it is.** Time-division: slices take turns, and the slice whose turn it is gets the **entire** radio bandwidth for that slot. Over time the turns add up to the policy ratios.

**What we changed.** Each slot, a weighted round-robin picks exactly one owning slice, in proportion to the configured weights.

| File | Look at | What it does |
|---|---|---|
| [`gNB_scheduler_dlsch.c`](../../../openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c) | **L1620-1626** | the design comment + `TDM_ROUND_ROBIN` switch |
| same | **L1660-1695** | the weighted round-robin → `slice_for_this_sched` |
| same | L1227 | PRB capping is *skipped* under TDM — the owner gets the **full bandwidth** |
| [`nr_mac_common.c`](../../../openair2/LAYER2/NR_MAC_COMMON/nr_mac_common.c) | **L4984, L5014** | GCD reduction: 60/30/10 → 6/3/1, so the cycle is 10 slots not 100 |

Annotated: [`gNB_scheduler_dlsch.annotated.c`](./annotated/gNB_scheduler_dlsch.annotated.c)

> The GCD trick matters: it cuts the smallest slice's worst-case wait from ~45 ms to ~4.5 ms
> for identical ratios.

---

## 4. Hard isolation — a guarantee, not an average

**What it is.** Most quality-of-service systems shape *averages*, so a greedy neighbour can still steal capacity moment to moment. Ours does not: **every transport block carries exactly one slice's data.** If slot 7 belongs to telemetry, video bytes cannot enter it — even if telemetry has 10 bytes to send and video has a megabyte queued.

**What we changed.** A filter at the point where the MAC assembles a transmission, on both ends of the link.

| File | Look at | What it does |
|---|---|---|
| [`gNB_scheduler_dlsch.c`](../../../openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c) | **L2202** | downlink filter: skip any channel not owned by this slot |
| [`nr_ue_scheduler.c`](../../../openair2/LAYER2/NR_MAC_UE/nr_ue_scheduler.c) | **L2466-2476** | uplink filter in the UE, with work-conserving fallback |

Annotated: [`ue_side.annotated.c`](./annotated/ue_side.annotated.c)

---

## 5. Zero-signalling uplink coordination — both ends agree without talking

**What it is.** On the uplink the **UE** decides what to transmit, so it must agree with the base station about who owns each slot — every slot, indefinitely. The obvious fix is for the gNB to signal the owner each slot, which costs airtime and adds delay.

**What we changed.** One deterministic function, compiled into **both** the gNB and the UE. Given the same inputs, both sides compute the same owner independently. No per-slot messages exist because none are needed.

| File | Look at | What it does |
|---|---|---|
| [`nr_mac_common.c`](../../../openair2/LAYER2/NR_MAC_COMMON/nr_mac_common.c) | **L4994** | `nr_ul_slice_index_for_slot()` — the shared function |
| [`gNB_scheduler_ulsch.c`](../../../openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_ulsch.c) | **L136, L175** | the gNB calls it |
| [`nr_ue_scheduler.c`](../../../openair2/LAYER2/NR_MAC_UE/nr_ue_scheduler.c) | **L2473** | the UE calls **the same function** |
| [`nr_mac.h`](../../../openair2/LAYER2/NR_MAC_COMMON/nr_mac.h) | L158-164, L383 | `NR_MAC_CE_SLICE_HINT` on reserved LCID `0x2E` — a custom air-interface message that seeds the UE with the weights |

Annotated: [`nr_mac_common.annotated.c`](./annotated/nr_mac_common.annotated.c) · [`gNB_scheduler_ulsch.annotated.c`](./annotated/gNB_scheduler_ulsch.annotated.c)

> **The one slide to show:** gNB `gNB_scheduler_ulsch.c:175` and UE `nr_ue_scheduler.c:2473`
> calling the identical function at `nr_mac_common.c:4994`. Same inputs, same answer, no
> signalling. It also handles TDD correctly — it ranks only uplink-capable slots, because a
> naive `slot % N` skews when uplink slots sit at fixed positions in the frame.

---

# How did the agent change the scheduler, and how did it test it?

Two different questions. Here is what to open for each.

## "How did it change the scheduler?"

**Open one file:** [`annotated/nr_mac_common.annotated.c`](./annotated/nr_mac_common.annotated.c)

It is 537 lines with four annotated additions — short enough to read on screen. Every block says what the code does, what upstream OAI did there before, and why it exists. It contains the single best idea in the project: one function compiled into both the base station and the handset so they agree, every slot, without exchanging a single message.

**Then point at one line:** `gNB_scheduler_dlsch.c:2202`. It is a single `if` that skips any data not belonging to the slice that owns the current slot. That one line is the difference between "everyone gets roughly their share on average" and "your share is guaranteed" — a greedy neighbour physically cannot borrow capacity, even when the owner has almost nothing to send.

For the whole picture, the *five capabilities* section above lists every file and line.

## "How did it test it?"

This is the stronger answer, because the agent did not merely run tests — **it built the test harness, including a correctness gate it added after being caught out by a real bug.**

| What to open | Size | What it does |
|---|---|---|
| [`scripts/test-ratios.sh`](../../scripts/test-ratios.sh) | 112 lines | Brings the whole stack up, waits for all three tunnels, runs **iperf3 across every slice at the same time**, then **compares the measured shares against the live [`slice_policy.json`](../../configs/config4-n46-5500/slice_policy.json)**. The test scores itself against the policy — nobody does arithmetic by hand, and changing the policy automatically changes what the test expects. |
| [`scripts/wait-tunnels.sh`](../../scripts/wait-tunnels.sh) | 91 lines | **The self-validating gate.** Before any measurement is allowed to start, every tunnel must *prove* it can carry traffic by pinging the core through itself. If one cannot, the UE is re-attached and it tries again. |

The debugging record of the data-plane failure described below (localised with interface packet counters and per-UE scheduler statistics) is not included in this repository.

**The detail worth telling.** [`wait-tunnels.sh`](../../scripts/wait-tunnels.sh) exists because of a genuine failure. There is a rare fault in upstream OAI — a "crossed attach" — where a slice's traffic silently leaves through the wrong bearer. Everything *looks* healthy: the device is connected, the tunnels are up, the radio link is clean. But the numbers you measure are meaningless.

The response was not to remember to check by hand. It was to make the harness **refuse to measure until every tunnel has proved its own data path works**, and re-attach automatically when it has not.

That is the answer to "did the AI just write code, or did it engineer?" — it built a test that can detect its own invalid runs.

## How the mechanism works, in four steps

1. **Policy in** ([`gnb_config.c`](../../../openair2/GNB_APP/gnb_config.c)) — [`slice_policy.json`](../../configs/config4-n46-5500/slice_policy.json) gives each slice a weight.
2. **Who owns this slot** ([`gNB_scheduler_dlsch.c`](../../../openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c), [`gNB_scheduler_ulsch.c`](../../../openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_ulsch.c)) — a weighted round-robin picks one slice per slot. The slice gets the **full bandwidth** for that slot (`TDM_ROUND_ROBIN`): pure time-domain slicing.
3. **Both ends agree without signalling** ([`nr_mac_common.c`](../../../openair2/LAYER2/NR_MAC_COMMON/nr_mac_common.c)) — the shared function means the UE computes the same owner the gNB did, so no per-slot control messages are needed.
4. **Enforcement** ([`gNB_scheduler_dlsch.c`](../../../openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c) PDU assembly, [`nr_ue_scheduler.c`](../../../openair2/LAYER2/NR_MAC_UE/nr_ue_scheduler.c) LCP filter) — data from any other slice is skipped for that slot. That is what makes the isolation *hard* rather than a statistical average.

