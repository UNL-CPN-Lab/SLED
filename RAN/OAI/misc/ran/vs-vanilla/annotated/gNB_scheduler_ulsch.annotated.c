/* ============================================================================
 * ANNOTATED FORK DIFF  --  openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_ulsch.c
 * ============================================================================
 *
 * WHAT THIS FILE IS IN OAI
 * ------------------------
 * This is the gNB (base-station) UPLINK MAC scheduler. "Uplink" (UL) = traffic
 * from the handset/modem ("UE", User Equipment) up to the base station.
 *
 * Unlike a wired NIC, a 5G UE may not transmit whenever it likes. Every uplink
 * transmission must be explicitly *granted* by the base station: the gNB decides,
 * for each future radio slot, which UE transmits, on which slice of spectrum, at
 * what modulation, and sends that decision down as a "grant". This file contains
 * that decision logic. Two functions matter for this diff:
 *
 *   nr_ulsch_preprocessor()  - runs once per downlink slot. Picks the next
 *                              uplink slot to fill, picks the time-domain
 *                              parameters, then calls pf_ul().
 *   pf_ul()                  - "proportional fair uplink". Scores every UE
 *                              (bytes it could send / throughput it already got),
 *                              sorts them, and hands out the spectrum of one
 *                              uplink slot in that order until it runs out.
 *   nr_process_mac_pdu()     - the receive side: parses an uplink MAC packet
 *                              that arrived and hands each piece to the layer
 *                              above.
 *
 * 5G VOCABULARY USED BELOW (no 5G knowledge assumed)
 * --------------------------------------------------
 *   slot        - the scheduling quantum in time. At the 30 kHz spacing used
 *                 here, 1 slot = 0.5 ms; a "frame" is 10 ms = 20 slots.
 *   PRB         - Physical Resource Block: the quantum in *frequency*
 *                 (12 subcarriers). "273 PRBs" is roughly "100 MHz of channel".
 *                 A grant is therefore a rectangle: N PRBs wide, one slot long.
 *   BWP         - BandWidth Part: the contiguous PRB window a UE is told to use.
 *                 Here it is effectively the whole carrier.
 *   PUSCH       - Physical Uplink Shared CHannel: the actual uplink data burst.
 *   TDD         - Time Division Duplex: uplink and downlink share one frequency
 *                 and take turns by slot. So only *some* slots are uplink-capable;
 *                 which ones is fixed by the TDD pattern (e.g. DDDDDDDSUU).
 *   LCID        - Logical Channel ID, a small integer naming one traffic stream
 *                 inside one UE. LCIDs 0-3 are control/signalling (SRB, Signalling
 *                 Radio Bearer). LCID >= 4 are user data (DRB, Data Radio Bearer).
 *                 In this fork, ONE DRB == ONE SLICE, so "LCID 4/5/6" is in
 *                 practice "slice 1/2/3" for that UE.
 *   S-NSSAI     - the 5G standard's slice identifier (SST + SD). The fork maps
 *                 S-NSSAI -> internal small integer "sid".
 *   MAC CE      - MAC Control Element: a tiny in-band control message the gNB can
 *                 staple onto a downlink packet. The fork invents a custom one
 *                 (DL_SCH_LCID_SLICE_HINT) to tell the UE about slices.
 *   RNTI        - the 16-bit id of a connected UE. Appears in every log line.
 *   HARQ        - hardware retransmission. Irrelevant to slicing here.
 *   TDA / k2    - "which symbols of which future slot"; k2 is how many slots
 *                 ahead of the grant the actual uplink burst happens.
 *
 * WHAT THE FORK CHANGED IN THIS FILE, OVERALL
 * -------------------------------------------
 * Upstream OAI 2.4.0 has NO concept of a network slice anywhere in the uplink
 * scheduler. pf_ul() gives the whole uplink slot to whoever the proportional-fair
 * score ranks highest, and the UE drains whichever of its own bearers has the
 * most credit. Traffic classes cannot be isolated from each other.
 *
 * The fork adds uplink slicing by TWO independent mechanisms, one of which
 * effectively disables the other in the shipped configuration:
 *
 *   (1) HARD ISOLATION / TDM (the mechanism actually in use).
 *       nr_ul_hard_slice_select() assigns each uplink slot to exactly one slice,
 *       using a deterministic weighted rotation derived from the policy ratios
 *       (60/30/10 -> a 6:3:1 slot rotation). The owning slice gets the WHOLE
 *       bandwidth for that slot. Crucially the identical mapping function,
 *       nr_ul_slice_index_for_slot(), is compiled into the UE as well, so the UE
 *       independently computes the same answer and only offers data from the
 *       owning slice. No per-slot signalling is needed; the two sides agree
 *       because they run the same arithmetic on the same (frame, slot, weights).
 *
 *   (2) PER-SLICE PRB CAPS / FDM (present, but dormant under (1)).
 *       Inside pf_ul(), each slice gets a budget of max_ratio% of the slot's PRBs
 *       and grants are clipped against it. This branch is explicitly skipped for
 *       any UE where (1) is engaged, to avoid taxing a slice twice. Since (1)
 *       engages for every UE with >= 2 established data bearers - i.e. every UE
 *       in the 3-slice test setup - the cap path is dead in practice for those UEs
 *       and only ever fires for single-slice UEs (see the honesty notes below).
 *
 *   (3) SLICE-HINT SIGNALLING with a post-attach cooldown, so the UE learns the
 *       sid -> LCID -> weight mapping it needs to run (1).
 *
 * DIFF SHAPE / BLOCK COUNT
 * ------------------------
 * Every hunk in this file is a PURE INSERTION. `diff` produces no `-` lines at
 * all: not one upstream line was deleted or rewritten. The [ADDED] / [MODIFIED]
 * labels below therefore mean:
 *   [ADDED]    - entirely new file-scope code (new functions, new declarations).
 *   [MODIFIED] - new code inserted INTO an existing upstream function, changing
 *                that function's behaviour. The "vanilla:" / "ours:" pairs show
 *                the upstream statement sequence versus the fork's, since no
 *                individual upstream line was altered.
 *
 *   [ADDED]    regions: 3
 *   [MODIFIED] regions: 6
 *   Total inserted: ~210 lines (fork 2971 lines vs vanilla 2735).
 *
 * FORK:    ran/as-built/openairinterface5g/openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_ulsch.c
 * VANILLA: vanilla-oai-baseline/openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_ulsch.c (OAI 2.4.0, 5a339d66)
 * Scheduler version string in the sibling DL file: SLICING_VERSION "v8.5.0".
 * ========================================================================= */


/* ---- file preamble: unchanged upstream includes ---- */

#include "LAYER2/NR_MAC_gNB/mac_proto.h"
#include "executables/softmodem-common.h"
#include "common/utils/nr/nr_common.h"
#include "utils.h"
#include <openair2/UTIL/OPT/opt.h>
#include "LAYER2/nr_rlc/nr_rlc_oai_api.h"


/* ============================================================================
 * [ADDED] Cross-file declarations + the UL "recently active bearer" window
 * ----------------------------------------------------------------------------
 * WHAT:    Three forward declarations of slice helpers that physically live in
 *          the downlink scheduler (gNB_scheduler_dlsch.c), plus a constant that
 *          defines how long an uplink bearer counts as "recently active".
 * VANILLA: Did not exist. Upstream's uplink scheduler has no notion of a slice,
 *          so it never needed to reach into the downlink scheduler.
 * WHY:     The slice tables are built once, on the downlink side. In particular
 *          nr_store_dl_slice_info() walks every UE's configured logical channels
 *          and resolves each one's S-NSSAI (the 5G slice identifier) into the
 *          fork's small integer slice id, filling sched_ctrl->dl_sl_info[lcid].sid.
 *          The uplink path needs that same lcid -> sid table, so it calls the
 *          downlink builder rather than duplicating it. The name "dl_" is now a
 *          misnomer: it is direction-agnostic bearer->slice bookkeeping.
 * HONESTY: Only nr_store_dl_slice_info() is ever called from this file (line 2905).
 *          The declarations of nr_get_ue_active_slice_list() and
 *          nr_slice_preprocess() are DEAD - nothing in this translation unit
 *          references either symbol. They are leftovers from an earlier design in
 *          which the uplink reused the downlink's per-slot slice selection
 *          wholesale; that was replaced by nr_ul_hard_slice_select() below.
 *          Also note these are hand-written `extern` declarations rather than
 *          prototypes in a shared header, so nothing checks them against the
 *          real definitions.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_ulsch.c:38-43
 * ========================================================================= */
// === UL SLICING: extern declarations for DL slice functions reused by UL ===
extern void nr_store_dl_slice_info(gNB_MAC_INST *mac);
extern void nr_get_ue_active_slice_list(gNB_MAC_INST *mac, frame_t frame, slot_t slot);
extern void nr_slice_preprocess(gNB_MAC_INST *mac, frame_t frame, slot_t slot);

#define UL_LCID_ACTIVE_WINDOW 200  // ~100ms at 0.5ms/slot - how long an LCID stays "active"


/* ============================================================================
 * [ADDED] nr_get_ue_active_slice_list_ul() -- DEAD CODE, never called
 * ----------------------------------------------------------------------------
 * WHAT:    Would build, per UE, the list of slices that currently have uplink
 *          data worth scheduling, by looking at which logical channels sent
 *          something in the last UL_LCID_ACTIVE_WINDOW slots.
 * VANILLA: Did not exist.
 * WHY:     The problem it was written for is real and worth stating, because it
 *          shapes everything else in this file. On the DOWNLINK the gNB owns the
 *          queues, so it knows exactly how many bytes are waiting per slice. On
 *          the UPLINK it does not: the data sits in the UE. All the gNB gets is a
 *          "Buffer Status Report" - a single coarse number for a whole *group* of
 *          bearers, with no per-slice breakdown. So the gNB cannot ask "how many
 *          uplink bytes does slice 2 have pending?". This function tried to
 *          approximate the answer from history: whenever a MAC packet arrives on
 *          LCID x, stamp ul_lcid_active[x] = 200; decay it by one each slot;
 *          treat any slice whose LCID is still non-zero as "active", and
 *          attribute the whole reported uplink buffer to it.
 * HONESTY: THIS FUNCTION IS DEAD. A repository-wide grep finds exactly one
 *          occurrence of the name - this definition. It is `static` and never
 *          invoked, so the compiler will emit a -Wunused-function warning for it
 *          (the build does not use -Werror, so it still links). Two consequences
 *          worth flagging to a reviewer:
 *            * Because nothing calls it, the decay loop never runs, so the
 *              ul_lcid_active[] counters stamped in nr_process_mac_pdu() (the two
 *              [MODIFIED] blocks below) are written and never read, and never
 *              decay. The whole per-LCID activity-tracking mechanism is inert.
 *            * The heuristic double-counts by construction: `slice_bytes[sid] +=
 *              ul_buffer` inside the loop adds the SAME total uplink buffer once
 *              per active LCID, so with three active slices it would claim 3x the
 *              real pending bytes. That bug is latent, not live.
 *          It is kept here verbatim because it documents the design dead-end that
 *          led to the slot-rotation approach actually used: since the gNB cannot
 *          see per-slice uplink demand, the fork stopped trying to measure it and
 *          instead imposes a fixed, agreed-in-advance slot rotation.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_ulsch.c:45-123
 * ========================================================================= */
// UL variant: uses per-LCID activity tracking to determine which slices are active.
// When UL MAC PDUs are received, ul_lcid_active[lcid] is set to UL_LCID_ACTIVE_WINDOW.
// Each slot, counters decay. Only slices with recently-active LCIDs are marked.
static void nr_get_ue_active_slice_list_ul(gNB_MAC_INST *mac, frame_t frame, slot_t slot) {
  NR_UEs_t *UE_info = &mac->UE_info;

  UE_iterator(UE_info->connected_ue_list, UE) {
    NR_UE_sched_ctrl_t *sched_ctrl = &UE->UE_sched_ctrl;

    // Reset avail_slice_list
    for (int l = 0; l <= MAX_NUM_SLICE; l++) {
      sched_ctrl->avail_slice_list[l].sid = -1;
      sched_ctrl->avail_slice_list[l].bytes = 0;
    }

    // Check if UE has any UL data pending
    int ul_buffer = sched_ctrl->estimated_ul_buffer - sched_ctrl->sched_ul_bytes;
    if (ul_buffer <= 0) {
      sched_ctrl->avail_slice_list[0].sid = 0;
      sched_ctrl->num_slice_d = 1;
      continue;
    }

    // Decay per-LCID activity counters and detect active LCIDs
    uint16_t slice_mapped[MAX_NUM_SLICE + 1] = {0};
    uint32_t slice_bytes[MAX_NUM_SLICE + 1] = {0};
    bool has_active_lcid = false;
    int num_lc = seq_arr_size(&sched_ctrl->lc_config);

    for (int i = 0; i < num_lc; ++i) {
      const nr_lc_config_t *lc = seq_arr_at(&sched_ctrl->lc_config, i);
      const int lcid = lc->lcid;

      // Decay countdown
      if (sched_ctrl->ul_lcid_active[lcid] > 0)
        sched_ctrl->ul_lcid_active[lcid]--;

      int16_t sid = sched_ctrl->dl_sl_info[lcid].sid;
      if (sid > 0 && sid <= MAX_NUM_SLICE && sched_ctrl->ul_lcid_active[lcid] > 0) {
        slice_mapped[sid] = 1;
        slice_bytes[sid] += ul_buffer;  // Attribute UL buffer to active slice
        has_active_lcid = true;
      }
    }

    // Fallback: if no LCID has recent UL activity, mark all configured slices
    if (!has_active_lcid) {
      for (int i = 0; i < num_lc; ++i) {
        const nr_lc_config_t *lc = seq_arr_at(&sched_ctrl->lc_config, i);
        const int lcid = lc->lcid;
        int16_t sid = sched_ctrl->dl_sl_info[lcid].sid;
        if (sid > 0 && sid <= MAX_NUM_SLICE) {
          slice_mapped[sid] = 1;
          slice_bytes[sid] = ul_buffer;
        }
      }
    }

    // Build avail_slice_list from mapped slices
    sched_ctrl->num_slice_d = 0;
    int k = 0;
    for (int i = 1; i <= MAX_NUM_SLICE; ++i) {
      if (slice_mapped[i]) {
        sched_ctrl->avail_slice_list[k].sid = i;
        sched_ctrl->avail_slice_list[k].bytes = slice_bytes[i] > 0 ? slice_bytes[i] : ul_buffer;
        sched_ctrl->num_slice_d++;
        k++;
      }
    }

    if (sched_ctrl->num_slice_d == 0) {
      sched_ctrl->avail_slice_list[0].sid = 0;
      sched_ctrl->num_slice_d = 1;
    }

    LOG_D(NR_MAC, "[UE %04x] UL slicing: num_lc=%d num_slice_d=%d ul_buffer=%d active_lcid=%d\n",
          UE->rnti, num_lc, sched_ctrl->num_slice_d, ul_buffer, has_active_lcid);
  }
}


/* ============================================================================
 * [ADDED] nr_ul_hard_slice_select() -- which slice owns this uplink slot
 * ----------------------------------------------------------------------------
 * WHAT:    For each connected UE, decides which single slice owns the upcoming
 *          uplink slot, and records it in sched_ctrl->slice_for_this_sched.
 *          The rotation is weighted by the slices' configured policy ratios, so
 *          a 60/30/10 policy yields a 6:3:1 slot rotation. This is the core of
 *          uplink slicing in the fork.
 * VANILLA: Did not exist. Upstream has no slice concept in the uplink at all;
 *          every uplink slot is open to every bearer of every UE, arbitrated
 *          purely by proportional-fair score at the gNB and by "logical channel
 *          prioritisation" credits inside the UE.
 * WHY:     Because the gNB cannot see per-slice uplink demand (see the dead
 *          function above), byte-based or PRB-based arbitration is not reliable
 *          in the uplink. So the fork switches to TIME-division: give each slot
 *          entirely to one slice, and rotate slot ownership in proportion to the
 *          policy. The essential trick is that the mapping is *deterministic*.
 *          nr_ul_slice_index_for_slot() (openair2/LAYER2/NR_MAC_COMMON/nr_mac_common.c:4994)
 *          is compiled into BOTH the gNB and the UE and given the same inputs, so
 *          the UE independently derives the same owner for the same slot and
 *          offers only that slice's data. No per-slot signalling, no round trip,
 *          no risk of the two sides disagreeing.
 *
 *          What that shared function does, in one paragraph: it ranks the
 *          uplink-capable slots inside the radio frame (in TDD only some slot
 *          indices carry uplink at all, so ranking by position among UL slots
 *          rather than by raw slot number is what makes the rotation fair for any
 *          TDD pattern); it divides the weights by their GCD so 60/30/10 becomes
 *          6/3/1 and bursts stay short; then it picks the owner by walking the
 *          cumulative weights at position (frame * numULslots + rank) mod sum.
 *
 *          The v8.5.0 rework noted in the code comment fixed a genuine
 *          gNB/UE disagreement: the old code rotated over ALL CONFIGURED slices
 *          while the UE rotated over the slices it had actually REGISTERED, and
 *          those two sets differ whenever a data bearer failed to come up. Both
 *          sides now enumerate only ESTABLISHED data bearers, sorted by slice id,
 *          so the two lists are identical by construction.
 *
 *          Note also `if (num < 2) continue;` - a UE with fewer than two
 *          established data slices has nothing to isolate, so hard isolation stays
 *          off for it and ul_hard_iso_active remains false. That is precisely the
 *          case in which the PRB-cap path further down is allowed to run.
 * HONESTY: - `sched_ctrl->alreadySched = false;` is a downlink flag (it guards
 *            against scheduling the same UE twice in one downlink slot). Clearing
 *            it from the uplink path has no uplink meaning; it is at best
 *            harmless, at worst a cross-direction side effect.
 *          - The comment claims "No fallback - if the owning slice has no data,
 *            the UE sends nothing on data LCIDs that slot (true hard isolation)".
 *            That is NOT what ships. The UE-side counterpart
 *            (openair2/LAYER2/NR_MAC_UE/nr_ue_scheduler.c:2458+) is deliberately
 *            work-conserving by default: if the owning bearer has no data, other
 *            data bearers may use the slot, because a strict owner-or-nothing
 *            filter deadlocked the reliable-mode retransmission windows after
 *            saturating runs. Strict behaviour is opt-in via the environment
 *            variable UL_STRICT_ISOLATION=1. The comment in this file was not
 *            updated and now contradicts the shipped behaviour.
 *          - The arrays are fixed at 8 entries and the loop is bounded by
 *            `num < 8`, while MAX_NUM_SLICE is 8; a 9th slice would be silently
 *            dropped rather than diagnosed.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_ulsch.c:124-186
 * ========================================================================= */
/* UL hard isolation: deterministic weighted slot-to-slice assignment.
 *
 * v8.5.0 rework. The old code cycled slot % <all CONFIGURED slices>, while
 * the UE cycles over its REGISTERED (established-DRB) slices — the two
 * disagree whenever a PDU session is missing, and raw slot%N is unfair for
 * TDD patterns whose UL slots sit at fixed indices. Both sides now use
 * nr_ul_slice_index_for_slot() over the UE's ESTABLISHED data-DRB slices
 * (sorted by sid) with policy max_ratio weights, so the mapping is
 * per-UE-consistent, ratio-aware and fair for any TDD pattern.
 *
 * No fallback — if the owning slice has no data, the UE sends nothing on
 * data LCIDs that slot (true hard isolation). */
static void nr_ul_hard_slice_select(gNB_MAC_INST *mac, frame_t frame, slot_t slot) {
  UE_iterator(mac->UE_info.connected_ue_list, UE) {
    NR_UE_sched_ctrl_t *sched_ctrl = &UE->UE_sched_ctrl;
    sched_ctrl->ul_hard_iso_active = false;

    /* Collect this UE's established data-DRB slices (sorted by sid) —
     * exactly the set the UE registers from the slice-hint MAC CEs. */
    int sids[8];
    uint8_t weights[8];
    int num = 0;
    for (int lcid = 4; lcid < NR_MAX_NUM_LCID && num < 8; lcid++) {
      int16_t sid = sched_ctrl->dl_sl_info[lcid].sid;
      if (sid <= 0 || sid > MAX_NUM_SLICE || !mac->SL_info.list[sid])
        continue;
      bool dup = false;
      for (int i = 0; i < num; i++)
        if (sids[i] == sid)
          dup = true;
      if (dup)
        continue;
      int r = mac->SL_info.list[sid]->spolicy.max_ratio;
      sids[num] = sid;
      weights[num] = (uint8_t)(r > 0 && r <= 255 ? r : 1);
      num++;
    }

    if (num < 2) {
      /* fewer than 2 established data slices: no hard isolation for this UE */
      continue;
    }

    /* sort by sid (weights follow) to match the UE's registration order */
    for (int i = 0; i < num - 1; i++)
      for (int j = i + 1; j < num; j++)
        if (sids[i] > sids[j]) {
          int t = sids[i]; sids[i] = sids[j]; sids[j] = t;
          uint8_t tw = weights[i]; weights[i] = weights[j]; weights[j] = tw;
        }

    int idx = nr_ul_slice_index_for_slot(frame, slot, &mac->frame_structure, weights, num);
    if (idx < 0)
      continue;

    sched_ctrl->slice_for_this_sched = sids[idx];
    sched_ctrl->ul_hard_iso_active = true;
    sched_ctrl->alreadySched = false;
    LOG_D(NR_MAC, "[UE %04x] UL hard isolation: %d.%d -> sid %d (idx=%d/%d)\n",
          UE->rnti, frame, slot, sids[idx], idx, num);
  }
}
// === END UL SLICING FUNCTIONS ===


/* ... unchanged ... (~330 lines of upstream uplink helpers: TDA selection,
 * buffer-status-report decoding, retransmission allocation, etc.) */


/* ============================================================================
 * [MODIFIED] nr_process_mac_pdu(): stamp bearer activity -- signalling bearers
 * ----------------------------------------------------------------------------
 * WHAT:    When an uplink packet arrives on a signalling bearer (LCID 1 or 2),
 *          reset that bearer's activity countdown to UL_LCID_ACTIVE_WINDOW (200).
 * VANILLA: Same function, same else-branch, without the stamping line:
 *   vanilla:  UE->mac_stats.ul.total_sdu_bytes += mac_len;
 *             UE->mac_stats.ul.lc_bytes[lcid] += mac_len;
 *   ours:     UE->mac_stats.ul.total_sdu_bytes += mac_len;
 *             UE->mac_stats.ul.lc_bytes[lcid] += mac_len;
 *             sched_ctrl->ul_lcid_active[lcid] = UL_LCID_ACTIVE_WINDOW;
 * WHY:     Intended to feed the "which slices are actively sending uplink"
 *          heuristic - the gNB cannot query per-slice uplink demand, so it infers
 *          it from which bearers recently delivered data.
 * HONESTY: DEAD in effect. The only reader of ul_lcid_active[] is
 *          nr_get_ue_active_slice_list_ul(), which is never called, so this
 *          counter is written, never read, and never decayed - it simply pins at
 *          200 forever once any packet arrives. Costs one byte store per received
 *          packet and nothing else. Also, signalling bearers are not part of any
 *          slice (they map to the default slice 0), so stamping them would not
 *          have influenced slice selection even if the reader existed.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_ulsch.c:632
 * ========================================================================= */
static int nr_process_mac_pdu(instance_t module_idP,
                              NR_UE_info_t *UE,
                              uint8_t CC_id,
                              frame_t frameP,
                              slot_t slot,
                              uint8_t *pduP,
                              uint32_t pdu_len,
                              const int8_t harq_pid)
{
  int sdus = 0;
  NR_UE_UL_BWP_t *ul_bwp = &UE->current_UL_BWP;
  NR_UE_sched_ctrl_t *sched_ctrl = &UE->UE_sched_ctrl;

  /* ... unchanged ... (packet-capture trace, then a loop that walks the MAC PDU
   * sub-header by sub-header and switches on the LCID of each piece) */

      case UL_SCH_LCID_SRB1:
      case UL_SCH_LCID_SRB2:
        AssertFatal(UE->CellGroup,
                    "UE %04x %d.%d: Received LCID %d which is not configured (UE has no CellGroup)\n",
                    UE->rnti,
                    frameP,
                    slot,
                    lcid);

        const nr_lc_config_t *srbc = nr_mac_get_lc_config(sched_ctrl, lcid);
        if (!srbc || srbc->suspended) {
          LOG_I(NR_MAC, "RNTI %04x LCID %d: ignoring %d bytes\n", UE->rnti, lcid, mac_len);
        } else {
          nr_mac_rlc_data_ind(module_idP, UE->rnti, true, lcid, (char *)(pduP + mac_subheader_len), mac_len);

          UE->mac_stats.ul.total_sdu_bytes += mac_len;
          UE->mac_stats.ul.lc_bytes[lcid] += mac_len;
          sched_ctrl->ul_lcid_active[lcid] = UL_LCID_ACTIVE_WINDOW;
        }
        T(T_GNB_MAC_LCID_UL, T_INT(UE->rnti), T_INT(frameP), T_INT(slot), T_INT(lcid), T_INT(mac_len * 8));
        break;


/* ============================================================================
 * [MODIFIED] nr_process_mac_pdu(): stamp bearer activity -- data bearers
 * ----------------------------------------------------------------------------
 * WHAT:    Same one-line stamp, on the user-data path (LCID 4..32). This is the
 *          case that would actually have mattered, since data bearers are the
 *          ones mapped to slices.
 * VANILLA: Same function, same else-branch, without the stamping line:
 *   vanilla:  UE->mac_stats.ul.lc_bytes[lcid] += mac_len;
 *
 *             nr_mac_rlc_data_ind(module_idP, UE->rnti, true, lcid, ...);
 *   ours:     UE->mac_stats.ul.lc_bytes[lcid] += mac_len;
 *             sched_ctrl->ul_lcid_active[lcid] = UL_LCID_ACTIVE_WINDOW;
 *
 *             nr_mac_rlc_data_ind(module_idP, UE->rnti, true, lcid, ...);
 * WHY:     Same intent as the previous block: record that slice N (via its LCID)
 *          is currently sending uplink, so a demand-aware uplink slice selector
 *          could favour it.
 * HONESTY: Also dead - same reason. The fork's shipped uplink slicing is purely
 *          the deterministic slot rotation, which never consults this array.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_ulsch.c:652
 * ========================================================================= */
      case UL_SCH_LCID_DTCH ...(UL_SCH_LCID_DTCH + 28):
        LOG_D(NR_MAC,
              "[UE %04x] %d.%d : ULSCH -> UL-%s %d (gNB %ld, %d bytes)\n",
              UE->rnti,
              frameP,
              slot,
              lcid < 4 ? "DCCH" : "DTCH",
              lcid,
              module_idP,
              mac_len);
        const nr_lc_config_t *c = nr_mac_get_lc_config(sched_ctrl, lcid);
        if (!c || c->suspended) {
          LOG_I(NR_MAC, "RNTI %04x LCID %d: ignoring %d bytes\n", UE->rnti, lcid, mac_len);
        } else {
          UE->mac_stats.ul.lc_bytes[lcid] += mac_len;
          sched_ctrl->ul_lcid_active[lcid] = UL_LCID_ACTIVE_WINDOW;

          nr_mac_rlc_data_ind(module_idP, UE->rnti, true, lcid, (char *)(pduP + mac_subheader_len), mac_len);

          sdus += 1;
          /* Updated estimated buffer when receiving data */
          if (sched_ctrl->estimated_ul_buffer >= mac_len)
            sched_ctrl->estimated_ul_buffer -= mac_len;
          else
            sched_ctrl->estimated_ul_buffer = 0;
        }
        T(T_GNB_MAC_LCID_UL, T_INT(UE->rnti), T_INT(frameP), T_INT(slot), T_INT(lcid), T_INT(mac_len * 8));
        break;

/* ... unchanged ... (~1450 lines: the rest of the PDU parser, buffer-status-report
 * handling, SRS/CSI handling, retransmission allocation, MCS selection helpers) */


/* ============================================================================
 * [MODIFIED] pf_ul(): per-slice PRB budget, initialisation
 * ----------------------------------------------------------------------------
 * WHAT:    At the top of the uplink proportional-fair scheduler, compute a
 *          per-slice ceiling on how much of this slot's spectrum each slice may
 *          consume (max_ratio percent of the free PRBs), and zero the per-slice
 *          usage counters.
 * VANILLA: Did not exist. Upstream's pf_ul() begins its per-UE loop immediately
 *          after `bool scheduled_something = false;`. There is no slice budget of
 *          any kind: whoever the proportional-fair sort ranks first takes as much
 *          bandwidth as its buffer and channel quality justify, and the next UE
 *          gets whatever is left.
 *   vanilla:  bool scheduled_something = false;
 *
 *             /  * Loop UE_list to calculate throughput and coeff * /
 *   ours:     bool scheduled_something = false;
 *             <the ~15-line slice budget block below>
 *             /  * Loop UE_list to calculate throughput and coeff * /
 * WHY:     This is the frequency-division ("FDM") half of uplink slicing: instead
 *          of giving a slice whole slots, give it a fixed fraction of every slot's
 *          bandwidth. `total_prbs = n_rb_sched[0]` is how many resource blocks are
 *          still free in the target uplink slot on beam 0; each slice's ceiling is
 *          that times its policy percentage. `dl_num_slice > 1` is the fork's
 *          global "slicing is configured" switch (it counts the configured slices
 *          plus one for the built-in default slice 0, so >1 means at least one
 *          real slice exists).
 * HONESTY: - Largely dormant. The enforcement site (next block) is skipped for any
 *            UE running hard isolation, which is every UE with two or more
 *            established data bearers - i.e. all UEs in the 3-slice test setup. So
 *            these budgets are computed every slot and, in the shipped
 *            configuration, almost never consulted.
 *          - The ceilings are percentages of the FREE PRBs at function entry, not
 *            of the carrier, so they shrink as the slot fills - a slice's
 *            effective share depends on how much of the slot earlier callers left.
 *          - Slice 0 (the built-in default that carries signalling) is configured
 *            with max_ratio = 100, so its "cap" is the whole slot: no restriction.
 *          - Latent out-of-bounds: the loop condition is `i <= nrmac->dl_num_slice`
 *            and dl_num_slice = configured_slices + 1. Both slice_max_prbs[] and
 *            SL_info.list[] have MAX_NUM_SLICE+1 = 9 entries (indices 0..8). With
 *            the maximum 8 configured slices, dl_num_slice becomes 9 and the loop
 *            would index [9] on both arrays. In practice the `&& SL_info.list[i]`
 *            NULL-terminator check short-circuits first for any smaller count, and
 *            the deployment uses 3 slices, so this never fires - but it is a real
 *            off-by-one at the boundary.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_ulsch.c:2121-2136
 * ========================================================================= */
static int  pf_ul(gNB_MAC_INST *nrmac,
                  post_process_pusch_t *pp_pusch,
                  int tda,
                  const NR_tda_info_t *tda_info,
                  NR_UE_info_t *UE_list[],
                  int max_num_ue,
                  int num_beams,
                  int n_rb_sched[num_beams])
{
  const int CC_id = 0;
  int frame = pp_pusch->frame;
  int slot = pp_pusch->slot;

  /* ... unchanged ... (serving-cell config, k2 -> the frame/slot the uplink burst
   * will actually land in, beam bookkeeping) */

  const int min_rb = nrmac->min_grant_prb;
  // UEs that could be scheduled
  UEsched_t UE_sched[MAX_MOBILES_PER_GNB + 1] = {0};
  int remainUEs[num_beams];
  for (int i = 0; i < num_beams; i++)
    remainUEs[i] = max_num_ue;
  int numUE = 0;
  bool scheduled_something = false;

  // === UL SLICE PRB ENFORCEMENT ===
  int slice_max_prbs[MAX_NUM_SLICE + 1];
  int slice_used_prbs[MAX_NUM_SLICE + 1];
  int total_prbs = n_rb_sched[0];

  for (int i = 0; i <= MAX_NUM_SLICE; i++) {
    slice_used_prbs[i] = 0;
    slice_max_prbs[i] = total_prbs;
  }
  if (nrmac->dl_num_slice > 1) {
    for (int i = 0; i <= nrmac->dl_num_slice && nrmac->SL_info.list[i]; i++) {
      slice_max_prbs[i] = (total_prbs * nrmac->SL_info.list[i]->spolicy.max_ratio) / 100;
      LOG_D(NR_MAC, "UL Slice %d max_prbs=%d (ratio=%d%%)\n", i, slice_max_prbs[i], nrmac->SL_info.list[i]->spolicy.max_ratio);
    }
  }
  // === END UL SLICE PRB INIT ===

  /* Loop UE_list to calculate throughput and coeff */
  UE_iterator(UE_list, UE) {

  /* ... unchanged ... (~140 lines: skip inactive UEs, update the exponentially
   * smoothed per-UE throughput used by the proportional-fair score, allocate
   * retransmissions, estimate the achievable transport block size, and push each
   * schedulable UE into UE_sched[] with its score) */

  }

  qsort(UE_sched, numUE, sizeof(UEsched_t), comparator);
  UEsched_t *iterator=UE_sched;


/* ============================================================================
 * [MODIFIED] pf_ul(): per-slice PRB budget, enforcement
 * ----------------------------------------------------------------------------
 * WHAT:    Just after the scheduler has measured how many contiguous free
 *          resource blocks (`available_rb`) it could give this UE, clip that
 *          number down to whatever the UE's current slice has left in its budget.
 * VANILLA: Did not exist. Upstream goes straight from the availability scan to
 *          the "is there enough room at all?" test:
 *   vanilla:  while (rbStart + available_rb < bi.bwpSize && ... ) available_rb++;
 *
 *             if (rbStart + min_rb > bi.bwpSize || available_rb < min_rb) {
 *   ours:     while (rbStart + available_rb < bi.bwpSize && ... ) available_rb++;
 *             <the ~15-line cap block below>
 *             if (rbStart + min_rb > bi.bwpSize || available_rb < min_rb) {
 * WHY:     This is where a slice's frequency share is actually imposed. Clipping
 *          `available_rb` before the "enough room?" test means a slice that has
 *          exhausted its budget is clipped to 0 and then fails `available_rb <
 *          min_rb`, so the UE is skipped for this slot entirely rather than
 *          silently overrunning the policy.
 *
 *          The `!sched_ctrl->ul_hard_iso_active` guard is the important part and
 *          the code comment explains the reasoning correctly: under hard isolation
 *          the slice already owns 100% of a proportional share of SLOTS. Also
 *          capping it to 30% of the BANDWIDTH inside its own slot would apply the
 *          policy twice (0.3 x 0.3 = 9% instead of 30%), and for a small slice
 *          such as the 10% one it can clip below min_grant_prb and kill even the
 *          tiny keep-alive grants that keep the bearer alive.
 * HONESTY: - This is the branch that makes the whole PRB-cap mechanism inert in
 *            the shipped 3-slice configuration: nr_ul_hard_slice_select() sets
 *            ul_hard_iso_active = true for every UE with >= 2 established data
 *            bearers, so the cap only ever runs for single-slice UEs - which, by
 *            definition, have nothing to be isolated from. Effectively dead code
 *            in the tested topology, retained as the FDM alternative.
 *          - `sched_ctrl->slice_for_this_sched` is a SHARED field also written by
 *            the downlink scheduler (gNB_scheduler_dlsch.c, several sites). For a
 *            UE where hard isolation is off, this uplink cap therefore charges the
 *            grant to whatever slice the DOWNLINK scheduler last selected for that
 *            UE - not to any uplink-derived slice. The `sid >= 0` test does at
 *            least reject the downlink's -1 ("none") and -2 ("byte-budget mode")
 *            sentinels, so no negative index is used, but the attribution is
 *            cross-direction and coincidental.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_ulsch.c:2346-2361
 * ========================================================================= */
  /* Loop UE_sched to find max coeff and allocate transmission */
  while (iterator->UE != NULL) {
    NR_UE_UL_BWP_t *current_BWP = &iterator->UE->current_UL_BWP;
    NR_UE_sched_ctrl_t *sched_ctrl = &iterator->UE->UE_sched_ctrl;

    /* ... unchanged ... (beam allocation, control-channel resource (CCE)
     * allocation for the grant message itself) */

    /* find maximum amount of RBs that we can schedule starting from first free RB */
    int rbStart = 0;
    const uint16_t slbitmap = SL_to_bitmap(tda_info->startSymbolIndex, tda_info->nrOfSymbols);
    bwp_info_t bi = get_pusch_bwp_start_size(iterator->UE);
    while (rbStart < bi.bwpSize && (rballoc_mask[rbStart + bi.bwpStart] & slbitmap))
      rbStart++;
    /* if it's for inactivity, min_grant_prb is enough, otherwise check what
     * would be the maximum */
    uint16_t max_rbSize = iterator->sched_inactive ? min_rb : bi.bwpSize;
    uint16_t available_rb = 1;
    while (rbStart + available_rb < bi.bwpSize && !(rballoc_mask[rbStart + bi.bwpStart + available_rb] & slbitmap) && available_rb < max_rbSize)
      available_rb++;

    // === UL SLICE PRB LIMIT ===
    /* Skipped under hard isolation: the slot ownership IS the policy there
     * (TDM-style full BWP per slot), and capping on top of slot weighting
     * would double-penalize and can starve keep-alive grants entirely. */
    if (nrmac->dl_num_slice > 1 && !sched_ctrl->ul_hard_iso_active) {
      int sid = sched_ctrl->slice_for_this_sched;
      if (sid >= 0 && sid <= MAX_NUM_SLICE) {
        int slice_remaining = slice_max_prbs[sid] - slice_used_prbs[sid];
        if (slice_remaining < (int)available_rb) {
          LOG_D(NR_MAC, "[UE %04x] UL Slice %d: capping available_rb %d -> %d\n",
                iterator->UE->rnti, sid, available_rb, (slice_remaining > 0) ? slice_remaining : 0);
          available_rb = (slice_remaining > 0) ? slice_remaining : 0;
        }
      }
    }
    // === END UL SLICE LIMIT ===

    if (rbStart + min_rb > bi.bwpSize || available_rb < min_rb) {

  /* ... unchanged ... (~100 lines: bail out if there is not enough room, then
   * build the grant - modulation, transport block size, power headroom - and
   * hand it to the FAPI layer for transmission) */


/* ============================================================================
 * [MODIFIED] pf_ul(): per-slice PRB usage accounting
 * ----------------------------------------------------------------------------
 * WHAT:    After a grant has been issued, add the resource blocks it consumed to
 *          the owning slice's running total, so later UEs in the same slot are
 *          measured against a correctly depleted budget.
 * VANILLA: Did not exist. Upstream decrements only the global free-RB counter:
 *   vanilla:  n_rb_sched[beam.idx] -= sched.rbSize;
 *
 *             for (int rb = bi.bwpStart; rb < sched.rbSize; rb++)
 *   ours:     n_rb_sched[beam.idx] -= sched.rbSize;
 *             <the ~10-line accounting block below>
 *             for (int rb = bi.bwpStart; rb < sched.rbSize; rb++)
 * WHY:     The cap in the previous block is only meaningful if consumption is
 *          tracked. Without this, every UE in the slot would see the slice's full
 *          budget as still available and the cap would never bind when two UEs
 *          share a slice.
 * HONESTY: - Note the asymmetry with the cap: the cap is skipped when
 *            ul_hard_iso_active is set, but this accounting block is NOT. So a
 *            hard-isolated UE's resource blocks are still charged to
 *            slice_used_prbs[]. In a mixed deployment (some UEs isolated, some
 *            not), a hard-isolated UE can therefore exhaust a slice budget and
 *            starve a non-isolated UE on the same slice, even though the isolated
 *            UE was never subject to that budget. Harmless in the tested setup
 *            (all UEs are isolated, so nothing reads the counters), but it is an
 *            inconsistency, not a design choice.
 *          - Same shared-field caveat as above: `slice_for_this_sched` may have
 *            been written by the downlink scheduler.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_ulsch.c:2475-2484
 * ========================================================================= */
    /* save allocation to FAPI structures */
    post_process_ulsch(nrmac, pp_pusch, iterator->UE, &sched);

    n_rb_sched[beam.idx] -= sched.rbSize;

    // === UL SLICE PRB TRACKING ===
    if (nrmac->dl_num_slice > 1) {
      int sid = sched_ctrl->slice_for_this_sched;
      if (sid >= 0 && sid <= MAX_NUM_SLICE) {
        slice_used_prbs[sid] += sched.rbSize;
        LOG_D(NR_MAC, "[UE %04x] UL Slice %d: allocated %d PRBs, used=%d/%d\n",
              iterator->UE->rnti, sid, sched.rbSize, slice_used_prbs[sid], slice_max_prbs[sid]);
      }
    }
    // === END UL SLICE TRACKING ===

    for (int rb = bi.bwpStart; rb < sched.rbSize; rb++)
      rballoc_mask[rb + sched.rbStart] |= slbitmap;

    /* reduce max_num_ue once we are sure UE can be allocated, i.e., has CCE */
    remainUEs[beam.idx]--;
    iterator++;
    scheduled_something = true;
  }
  int num_ue_sched = num_beams * max_num_ue;
  for (int i = 0; i < num_beams; i++)
    num_ue_sched -= remainUEs[i];
  DevAssert((num_ue_sched == 0 && !scheduled_something) || (num_ue_sched > 0 && scheduled_something));
  return num_ue_sched;
}

/* ... unchanged ... (~340 lines: grant message construction, uplink DCI encoding,
 * SR/BSR handling, TDA selection helpers) */


/* ============================================================================
 * [MODIFIED] nr_ulsch_preprocessor(): slice pre-pass + slice-hint + cooldown
 * ----------------------------------------------------------------------------
 * WHAT:    Immediately before calling the proportional-fair uplink scheduler for
 *          a given future uplink slot, run three slicing steps:
 *            (a) refresh the bearer -> slice lookup table;
 *            (b) decide which slice owns that uplink slot, per UE;
 *            (c) decide whether to piggyback a "slice hint" control message to
 *                each UE on the next downlink packet, subject to a post-attach
 *                cooldown.
 * VANILLA: Did not exist. Upstream goes straight from setting up the per-beam RB
 *          lengths to invoking the scheduler:
 *   vanilla:  for (int i = 0; i < num_beams; i++)
 *               len[i] = rb_len;
 *             /  * proportional fair scheduling algorithm * /
 *             int sched = pf_ul(nr_mac, pp_pusch, tda, tda_info, ...);
 *   ours:     for (int i = 0; i < num_beams; i++)
 *               len[i] = rb_len;
 *             <the ~37-line slice pre-pass below>
 *             /  * proportional fair scheduling algorithm * /
 *             int sched = pf_ul(nr_mac, pp_pusch, tda, tda_info, ...);
 * WHY:     Two distinct jobs.
 *
 *          (a)+(b): `next->f, next->s` is the frame and slot in which the uplink
 *          burst will physically occur - NOT the current slot in which the gNB is
 *          making the decision. Passing the future slot is essential: the UE will
 *          run nr_ul_slice_index_for_slot() at transmit time on that same future
 *          slot, so both sides must key the rotation off the same number. Getting
 *          this wrong (using the decision slot) would desynchronise the two sides
 *          by the k2 offset and destroy the isolation.
 *
 *          (c) The slice hint: for the UE to compute the same rotation, it must
 *          know (i) which of its bearers belongs to which slice, and (ii) each
 *          slice's policy weight. Those live only in the gNB configuration. The
 *          fork therefore invents a custom MAC control element
 *          (DL_SCH_LCID_SLICE_HINT, built in gNB_scheduler_dlsch.c:155-208)
 *          carrying {slice id, that slice's LCID on this UE, that slice's weight}.
 *          Setting ul_slice_hint_pending here is what makes the downlink builder
 *          attach one. The messages are idempotent registrations: the UE just
 *          records the mapping, so repeated hints are harmless and provide
 *          robustness against a lost one.
 *
 *          The cooldown: sched_ctrl->ul_hint_cooldown is initialised to 2000 when
 *          a UE object is created (gNB_scheduler_primitives.c:3010-3011). Until it
 *          drains, no hints are sent. This exists because a UE's data bearers do
 *          not all appear at once - they are established one at a time as the core
 *          network sets up each session. Sending hints during that window would
 *          register a partial slice set on the UE, and the UE would then rotate
 *          over 2 slices while the gNB rotates over 3 - exactly the gNB/UE
 *          disagreement that the v8.5.0 rework was written to eliminate. The
 *          cooldown simply waits for the bearer set to settle.
 *
 *          The `data_lcids > 1` test is the same "nothing to isolate" filter as in
 *          nr_ul_hard_slice_select(): a UE with one data bearer needs no mapping.
 *          Otherwise ul_slice_hint_pending is reset to -1, which suppresses the
 *          control element for that UE.
 * HONESTY: - `sc->ul_slice_hint_slot = 0;` is DEAD, and its own trailing comment
 *            says so ("Not used for slot matching anymore"). The field name is
 *            additionally misleading: on the wire, the corresponding MAC CE field
 *            is still called TARGET_SLOT but since v8.5.0 it carries the slice's
 *            policy WEIGHT, which the downlink builder recomputes from
 *            SL_info directly - it never reads this variable. So the assignment
 *            has no effect and the struct member (nr_mac_gNB.h:772) is unread
 *            anywhere in the tree.
 *          - The cooldown comment "~2 seconds at 1ms slot" is wrong twice over.
 *            First, the deployment runs 0.5 ms slots, not 1 ms. Second and more
 *            importantly, this decrement sits inside nr_ulsch_preprocessor()'s
 *            `while (max_dci > 0)` loop, which iterates once per FUTURE UPLINK
 *            SLOT being filled and only runs at all on downlink slots. The
 *            decrement rate is therefore neither one-per-slot nor constant - it
 *            depends on the TDD pattern and on how many uplink slots the
 *            preprocessor manages to fill each pass. The real cooldown duration is
 *            load- and configuration-dependent; 2000 is an empirical "long enough"
 *            number, not a calibrated 2 seconds.
 *          - `nr_store_dl_slice_info()` is re-run on every iteration of this loop,
 *            i.e. potentially several times per downlink slot, and it rescans every
 *            logical channel of every connected UE. It is idempotent, so this is
 *            wasted work rather than a bug, but it is not free.
 *          - The whole block is inside the loop rather than hoisted above it, so
 *            (a) and (c) are repeated per iteration; only (b) genuinely needs to
 *            be per-uplink-slot, since its answer depends on `next`.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_ulsch.c:2903-2939
 * ========================================================================= */
static void nr_ulsch_preprocessor(gNB_MAC_INST *nr_mac, post_process_pusch_t *pp_pusch)
{
  int frame = pp_pusch->frame;
  int slot = pp_pusch->slot;

  /* ... unchanged ... (serving-cell config, beam count, an estimate of how many
   * grant messages fit in the control channel -> max_dci) */

  fsn_t *next = &nr_mac->ul_next;
  while (max_dci > 0) {
    /* go to the next UL slot, skipping DL if necessary */
    *next = fs_get_max(fs, *next, min_next);
    while (!is_ul_slot(next->s, fs))
      *next = fs_add_delta(fs, 1, *next);
    if (!is_dl_slot(current.s, fs)) // if current slot is not DL, nothing to do
      break;

    /* ... unchanged ... (choose k2 and the time-domain allocation so that the
     * chosen uplink slot is reachable from the current downlink slot) */

    nr_mac->mac_stats.ul.total_prb_aggregate += bw;
    int len[num_beams];
    for (int i = 0; i < num_beams; i++)
      len[i] = rb_len;
    // === UL SLICE PREPROCESSING ===
    if (nr_mac->dl_num_slice > 1) {
      nr_store_dl_slice_info(nr_mac);
      // UL hard isolation: deterministic weighted slot-to-slice using the
      // PUSCH frame+slot over each UE's established data-DRB slices
      nr_ul_hard_slice_select(nr_mac, next->f, next->s);

      // Set UL slice hint for UEs with multiple active data LCIDs
      UE_iterator(nr_mac->UE_info.connected_ue_list, UE) {
        NR_UE_sched_ctrl_t *sc = &UE->UE_sched_ctrl;
        // Skip if UE just connected (wait for data plane to stabilize)
        sc->ul_hint_cooldown = sc->ul_hint_cooldown > 0 ? sc->ul_hint_cooldown - 1 : 0;
        if (sc->ul_hint_cooldown > 0) {
          sc->ul_slice_hint_pending = -1;
          continue;
        }
        // Count data LCIDs (>=4) configured for this UE
        int data_lcids = 0;
        int num_lc = seq_arr_size(&sc->lc_config);
        for (int i = 0; i < num_lc; ++i) {
          const nr_lc_config_t *lc = seq_arr_at(&sc->lc_config, i);
          if (lc->lcid >= 4)
            data_lcids++;
        }
        // Send hint whenever UE has multiple data LCIDs and a slice is selected
        // The UE uses these to register slice->LCID mapping (idempotent)
        if (data_lcids > 1 && sc->slice_for_this_sched > 0) {
          sc->ul_slice_hint_pending = sc->slice_for_this_sched;
          sc->ul_slice_hint_slot = 0;  // Not used for slot matching anymore
          LOG_D(NR_MAC, "[UE %04x] UL slice hint set to %d (data_lcids=%d)\n",
                UE->rnti, sc->ul_slice_hint_pending, data_lcids);
        } else {
          sc->ul_slice_hint_pending = -1;
        }
      }
    }
    // === END UL SLICE PREPROCESSING ===

    /* proportional fair scheduling algorithm */
    int sched = pf_ul(nr_mac, pp_pusch, tda, tda_info, nr_mac->UE_info.connected_ue_list, max_dci, num_beams, len);
    LOG_D(NR_MAC, "run pf_ul() at %4d.%2d with tda %d k2 %d (ULSCH at %4d.%2d) scheduled %d last_dl %d\n", frame, slot, tda, k2, next->f, next->s, sched, last_dl);

    /* ... unchanged ... (stop if nothing was scheduled and this is not the last
     * downlink slot; otherwise advance to the next uplink slot and loop) */
  }
}

/* ... unchanged ... (~20 lines: nr_init_ulsch_preprocessor() and
 * nr_schedule_ulsch(), which is the caller that invokes the preprocessor
 * through the nr_mac->pre_processor_ul function pointer) */


/* ============================================================================
 * SUMMARY FOR REVIEWERS
 * ----------------------------------------------------------------------------
 * WHAT IS LIVE
 *   nr_ul_hard_slice_select() is the entire working uplink slicing mechanism.
 *   It runs once per candidate uplink slot per UE, picks one owning slice by a
 *   weight-proportional deterministic rotation, and stores it in
 *   slice_for_this_sched / ul_hard_iso_active. The UE reaches the same conclusion
 *   independently by running the identical function on the identical inputs, and
 *   restricts what it transmits accordingly. The slice-hint control element and
 *   its cooldown exist solely to give the UE the inputs (bearer mapping and
 *   weights) it needs to do that.
 *
 * WHAT IS DORMANT
 *   The per-slice PRB cap in pf_ul() (three blocks: init / enforce / account).
 *   Complete and coherent, but its enforcement site is skipped for any
 *   hard-isolated UE, which in the tested 3-slice configuration is every UE that
 *   has more than one slice. It is the alternative frequency-division design,
 *   retained but not exercised.
 *
 * WHAT IS DEAD
 *   * nr_get_ue_active_slice_list_ul()          - defined, never called anywhere.
 *   * ul_lcid_active[] stamping (2 sites)       - written, never read (its only
 *                                                 reader is the dead function).
 *   * extern nr_get_ue_active_slice_list()      - declared, never called here.
 *   * extern nr_slice_preprocess()              - declared, never called here.
 *   * sc->ul_slice_hint_slot = 0                - assigned, never read; its own
 *                                                 comment admits it is unused.
 *
 * COMMENTS THAT CONTRADICT THE CODE
 *   * nr_ul_hard_slice_select()'s header claims "No fallback ... true hard
 *     isolation". The shipped UE is work-conserving by default; strict behaviour
 *     requires UL_STRICT_ISOLATION=1 in the UE's environment.
 *   * "~2 seconds at 1ms slot" on ul_hint_cooldown: slots are 0.5 ms here, and
 *     the counter is not decremented once per slot anyway.
 *   * "~100ms at 0.5ms/slot" on UL_LCID_ACTIVE_WINDOW: arithmetically right
 *     (200 x 0.5 ms), but moot, since nothing decays the counter.
 *
 * NOT PRESENT IN THIS FILE
 *   A separate, validated prototype that makes the uplink enforce policy ACROSS
 *   UEs rather than within one UE (nr_ul_cap_slice) exists in a sandbox worktree
 *   and is NOT merged into this tree. Nothing in this file implements cross-UE
 *   uplink policy: all isolation here is per-UE.
 * ========================================================================= */
