/* ############################################################################
 *
 *  ANNOTATED FORK DIFF —  openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c
 *
 *  FORK      : oai-slicing / ran/as-built/openairinterface5g   (gNB scheduler v8.5.0)
 *  VANILLA   : upstream OpenAirInterface 2.4.0, commit 5a339d66
 *  FILE SIZE : vanilla 1444 lines  ->  fork 2532 lines   (~1105 changed lines)
 *
 * ----------------------------------------------------------------------------
 * WHAT THIS FILE IS IN OAI
 * ----------------------------------------------------------------------------
 * This is the downlink (base-station -> phone) transmit scheduler of the 5G MAC
 * layer. Once every "slot" (a 0.5 ms transmission opportunity at the 30 kHz
 * numerology used here) the radio asks the MAC: "what do I send next?" This
 * file answers that question. Its job, in order:
 *
 *   1. nr_dlsch_preprocessor()  — entry point once per DL slot. Decides which
 *                                 users are candidates.
 *   2. pf_dl()                  — "proportional fair" allocator. Ranks users by
 *                                 (achievable rate / recent throughput), then
 *                                 for each winner picks a contiguous block of
 *                                 PRBs. A PRB ("physical resource block") is the
 *                                 atomic unit of radio spectrum: 12 subcarriers
 *                                 for one slot. A 40 MHz cell has ~106 PRBs.
 *                                 The set of PRBs a user may use is the "BWP"
 *                                 (bandwidth part).
 *   3. post_process_dlsch()     — for the chosen user, works out the TBS
 *                                 ("transport block size" = how many bytes fit
 *                                 in those PRBs at the chosen modulation), then
 *                                 physically ASSEMBLES the MAC PDU: it walks the
 *                                 user's logical channels and pulls bytes out of
 *                                 each one's RLC transmit queue until the block
 *                                 is full. A "logical channel" (LCID) is one
 *                                 data stream; LCIDs 1-3 are control/signalling
 *                                 (SRBs), LCID >= 4 are user data bearers (DRBs).
 *                                 One DRB == one PDU session == in our setup,
 *                                 one slice.
 *   4. nr_write_ce_dlsch_pdu()  — prepends "MAC Control Elements" (small inline
 *                                 command messages from base station to phone,
 *                                 e.g. timing advance) to that PDU.
 *
 * ----------------------------------------------------------------------------
 * WHAT THE FORK CHANGED HERE, OVERALL
 * ----------------------------------------------------------------------------
 * The fork turns this single-queue scheduler into a SLICE-AWARE scheduler. A
 * "slice" is a virtual network sharing the same radio; each is identified by an
 * S-NSSAI (SST = service type byte, SD = 24-bit differentiator) and is given a
 * capacity share by policy — in our experiments 60% / 30% / 10%.
 *
 * Five things were bolted on:
 *
 *   (a) POLICY INGEST.        nr_update_slice_policy() reads a JSON file
 *                             (SliceConfigFile) at start-up and stamps
 *                             min/max/dedicated ratios onto each slice.
 *
 *   (b) CLASSIFICATION.       nr_store_dl_slice_info() maps every logical
 *                             channel to a slice id by matching its S-NSSAI.
 *                             nr_get_ue_active_slice_list() then computes, each
 *                             slot, which slices actually have queued bytes and
 *                             how many.
 *
 *   (c) SLOT OWNERSHIP (TDM). In nr_dlsch_preprocessor(), a credit-based
 *                             weighted round robin picks ONE slice to own the
 *                             slot: every active slice earns credit equal to its
 *                             policy weight each slot, the highest-credit slice
 *                             wins and pays 100. Over time slice i gets
 *                             weight_i / sum(weights) of the slots. Enabled with
 *                             env TDM_ROUND_ROBIN=1. This is the mode all the
 *                             published 60/30/10 results were taken in.
 *
 *   (d) FREQUENCY SPLITTING   Two alternatives also live here: FDM_ROUND_ROBIN
 *       AND BYTE BUDGETS.     pins each slice to its own PRB sub-range, and the
 *                             default (no env var) "byte-budget" mode packs all
 *                             slices into one transport block but caps each
 *                             slice's byte count proportionally.
 *
 *   (e) HARD ENFORCEMENT.     The isolation is only real because of one filter
 *                             deep inside post_process_dlsch_into(): when a slot
 *                             has an owner slice, logical channels belonging to
 *                             ANY other slice are skipped outright — their bytes
 *                             cannot leak into this slot's transport block even
 *                             if there is room. See block [25], the single most
 *                             important change in this file.
 *
 * Plus a sixth, uplink-related: the gNB emits a custom MAC Control Element
 * ("slice hint") telling the phone which slice to drain on the uplink, so the
 * same policy can be applied in the reverse direction.
 *
 * ----------------------------------------------------------------------------
 * SUMMARY OF ANNOTATED REGIONS   (32 total, in file order)
 * ----------------------------------------------------------------------------
 *   [ADDED]     20
 *   [MODIFIED]  10
 *   [DISABLED]   2   (multi-PDSCH FDM worker — a failed experiment, off by
 *                     default, shown only because live code branches around it)
 *
 * Honesty notes carried in the annotations below: two added regions are DEAD
 * CODE (blocks [6] and [10]); one added comment CONTRADICTS the code it labels
 * (block [11]); one MAC CE field is used for something other than its name
 * (block [4]); and the multi-PDSCH machinery threaded through
 * post_process_dlsch_into() (blocks [20]-[23], [31]) exists only to serve the
 * disabled experiment.
 *
 * ######################################################################### */


/* ============================================================================
 * [1] [ADDED] New includes: JSON policy parser, multi-PDSCH worker header
 * ----------------------------------------------------------------------------
 * WHAT:    Pulls in json-c (used to parse the slice policy file) and the
 *          fork-only header multi_pdsch_worker.h (declares the staging types
 *          post_process_target_t / multi_pdsch_job_t used further down).
 * VANILLA: Neither include existed; upstream OAI has no JSON dependency in MAC
 *          and no such header.
 * WHY:     Slice ratios are supplied out-of-band in a JSON file rather than the
 *          main .conf, so the RAN Intelligent Controller could rewrite them
 *          without touching the gNB config. Note: adding json-c means the build
 *          now needs libjson-c-dev, which the repo's stock Dockerfile.gnb does
 *          not install.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c:36, :45
 * ========================================================================= */
#include "common/utils/nr/nr_common.h"
/*MAC*/
#include "NR_MAC_COMMON/nr_mac.h"
#include "NR_MAC_gNB/nr_mac_gNB.h"
#include "multi_pdsch_worker.h"
#include "LAYER2/NR_MAC_gNB/mac_proto.h"
#include "openair2/LAYER2/nr_rlc/nr_rlc_oai_api.h"

/*TAG*/
#include "NR_TAG-Id.h"

/*Softmodem params*/
#include "executables/softmodem-common.h"
#include <json-c/json.h>
#include "../../../nfapi/oai_integration/vendor_ext.h"


/* ============================================================================
 * [2] [ADDED] SLICING_VERSION build stamp
 * ----------------------------------------------------------------------------
 * WHAT:    A version string for the slicing scheduler itself, printed once per
 *          run (see block [32]).
 * VANILLA: Did not exist.
 * WHY:     During the experiment campaign several scheduling algorithms lived
 *          in this file simultaneously behind env vars. Stamping the version
 *          into the log makes each captured run self-identifying, so a result
 *          CSV can be traced back to the exact scheduler that produced it.
 *          "v8.5.0" is the version that produced the OTA 60/30/10 results.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c:51-52
 * ========================================================================= */
////////////////////////////////////////////////////////
/////* DLSCH MAC PDU generation (6.1.2 TS 38.321) */////
////////////////////////////////////////////////////////
/* Slicing scheduler version - bump on every code change */
#define SLICING_VERSION "v8.5.0"

#define OCTET 8
#define WORD 32
//#define SIZE_OF_POINTER sizeof (void *)


/* ============================================================================
 * [3] [ADDED] Forward declarations for the split post_process_dlsch
 * ----------------------------------------------------------------------------
 * WHAT:    Declares post_process_dlsch_into() — the renamed body of upstream's
 *          post_process_dlsch(), now taking two extra arguments: an output
 *          "target" and a slice_id_override. Also declares two helpers that
 *          belong to the disabled multi-PDSCH experiment.
 * VANILLA: Did not exist; post_process_dlsch() was a single function with no
 *          forward declaration needed.
 * WHY:     slice_id_override is the parameter that carries "this slot belongs
 *          to slice N" all the way down to the byte-pulling loop, where the
 *          hard filter lives (block [25]). That parameter is the backbone of
 *          the whole isolation mechanism.
 * NOTE:    The comments here still describe an in-progress refactor ("Tasks
 *          B2/B3/C1", "Callers will be added in Task C3"). Those statements are
 *          stale — the callers DO exist now (blocks [16], [17], [31]). The
 *          commit_staged_pdsch / rollback_multi_pdsch pair belongs to the
 *          disabled experiment.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c:58-81
 * ========================================================================= */
/* Forward decl: renamed body of post_process_dlsch (see definition below).
 * Introduced in Phase B (Task B1) of the multi-PDSCH refactor; the legacy
 * post_process_dlsch() now wraps this with a TARGET_LIVE target and the
 * UE's currently selected slice. target/slot-index/slice-override params
 * are wired up in Tasks B2/B3/C1. */
void post_process_dlsch_into(gNB_MAC_INST *nr_mac,
                             NR_UE_info_t *UE,
                             NR_sched_pdsch_t *sched_pdsch,
                             post_process_pdsch_t *pdsch,
                             post_process_target_t *target,
                             int slice_id_override);

/* Forward decls for multi-PDSCH post-join helpers (Task C2).
 * Implementations live just above nr_schedule_ue_spec.
 * Callers will be added in Task C3 (gate logic in pf_dl). */
static void commit_staged_pdsch(post_process_pdsch_t *pp,
                                multi_pdsch_job_t    *job,
                                NR_UE_sched_ctrl_t   *sched_ctrl,
                                gNB_MAC_INST         *mac);
static void rollback_multi_pdsch(post_process_pdsch_t *pp,
                                 multi_pdsch_job_t    *job,
                                 NR_UE_sched_ctrl_t   *sched_ctrl,
                                 gNB_MAC_INST         *mac,
                                 int                   CC_id);


/* ============================================================================
 * [4] [ADDED] UL slice-hint MAC Control Element builder
 * ----------------------------------------------------------------------------
 * WHAT:    Inside the routine that prepends inline control messages to a
 *          downlink MAC PDU, a new custom message is emitted: "slice hint".
 *          It tells the phone which slice — concretely, which logical channel
 *          id — it should drain when it next gets an uplink grant, and with
 *          what policy weight.
 * VANILLA: Did not exist. Upstream emits only standard 3GPP control elements
 *          (DRX command, timing advance, contention resolution, TCI state,
 *          CSI activation...). There is no standard "slice" control element;
 *          LCID 0x2E (46) is a reserved codepoint the fork appropriated.
 * WHY:     Downlink slicing can be enforced unilaterally at the base station,
 *          because the base station owns the transmit buffers. Uplink cannot:
 *          the phone decides which of its own queues to empty into a grant
 *          (a procedure called "logical channel prioritisation"). So the gNB
 *          has to TELL the phone which slice this grant is for. This CE is that
 *          channel. It only works against the matching patched UE in this fork;
 *          a stock phone would ignore the unknown LCID.
 * HOW IT PICKS THE LCID:
 *          It builds the list of data logical channels that carry a slice, sorts
 *          it by slice id, and looks up the LCID for the wanted slice. The sort
 *          matters: data bearers are created in whatever order the core network
 *          set them up, so a plain linear scan returned different LCIDs on
 *          different gNB restarts and made runs non-reproducible.
 * HONESTY NOTE:
 *          The third field is named TARGET_SLOT and its declaration comment in
 *          nr_mac.h still says it carries "(sched_frame * slots_per_frame +
 *          sched_slot) % 256". As of v8.5.0 that is false — it carries the
 *          slice's policy weight (max_ratio), so the UE can run the same
 *          weighted slot->slice mapping as the gNB. Field name and header
 *          comment were never updated.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c:155-208
 *          (enclosing function begins at :104)
 * ========================================================================= */
// Compute and write all MAC CEs and subheaders, and return number of written bytes
int nr_write_ce_dlsch_pdu(module_id_t module_idP,
                          const NR_UE_sched_ctrl_t *ue_sched_ctl,
                          unsigned char *mac_pdu,
                          unsigned char drx_cmd,
                          unsigned char *ue_cont_res_id)
{
  gNB_MAC_INST *gNB = RC.nrmac[module_idP];
  /* already mutex protected: called below and in _RA.c */
  NR_SCHED_ENSURE_LOCKED(&gNB->sched_lock);

  NR_MAC_SUBHEADER_FIXED *mac_pdu_ptr = (NR_MAC_SUBHEADER_FIXED *) mac_pdu;
  uint8_t last_size = 0;
  int offset = 0, mac_ce_size, i, timing_advance_cmd, tag_id = 0;
  // MAC CEs
  uint8_t mac_header_control_elements[16], *ce_ptr;
  ce_ptr = &mac_header_control_elements[0];

  /* ... unchanged: DRX command subheader, then timing-advance CE ... */

  // UL Slice Hint MAC CE (custom: tells UE which slice to drain for UL)
  if (ue_sched_ctl->ul_slice_hint_pending >= 0) {
    // Build deterministic sorted SID->LCID mapping
    // (DRB setup order is non-deterministic, so linear scan can return different LCIDs across restarts)
    uint8_t target_lcid = 0xFF;
    int data_lcids[8];
    int data_sids[8];
    int n = 0;
    for (int lci = 4; lci < NR_MAX_NUM_LCID && n < 8; lci++) {
      if (ue_sched_ctl->dl_sl_info[lci].sid > 0) {
        data_lcids[n] = lci;
        data_sids[n] = ue_sched_ctl->dl_sl_info[lci].sid;
        n++;
      }
    }
    // Sort by SID (bubble sort, small array)
    for (int i = 0; i < n - 1; i++)
      for (int j = i + 1; j < n; j++)
        if (data_sids[i] > data_sids[j]) {
          int tmp = data_sids[i]; data_sids[i] = data_sids[j]; data_sids[j] = tmp;
          int tmp2 = data_lcids[i]; data_lcids[i] = data_lcids[j]; data_lcids[j] = tmp2;
        }
    // Find LCID for the target SID
    for (int i = 0; i < n; i++) {
      if (data_sids[i] == ue_sched_ctl->ul_slice_hint_pending) {
        target_lcid = (uint8_t)data_lcids[i];
        break;
      }
    }
    /* v8.5.0: TARGET_SLOT now carries the slice's policy weight (max_ratio)
     * so the UE can run the same weighted slot->slice mapping as the gNB
     * (see nr_ul_slice_index_for_slot). */
    uint8_t slice_weight = 1;
    {
      int sid = ue_sched_ctl->ul_slice_hint_pending;
      if (sid > 0 && sid <= MAX_NUM_SLICE && gNB->SL_info.list[sid]) {
        int r = gNB->SL_info.list[sid]->spolicy.max_ratio;
        if (r > 0 && r <= 255)
          slice_weight = (uint8_t)r;
      }
    }
    mac_pdu_ptr->R = 0;
    mac_pdu_ptr->LCID = DL_SCH_LCID_SLICE_HINT;
    mac_pdu_ptr++;
    ((NR_MAC_CE_SLICE_HINT *)ce_ptr)->SLICE_ID = (uint8_t)ue_sched_ctl->ul_slice_hint_pending;
    ((NR_MAC_CE_SLICE_HINT *)ce_ptr)->TARGET_LCID = target_lcid;
    ((NR_MAC_CE_SLICE_HINT *)ce_ptr)->TARGET_SLOT = slice_weight;
    mac_ce_size = sizeof(NR_MAC_CE_SLICE_HINT);
    memcpy((void *)mac_pdu_ptr, (void *)ce_ptr, mac_ce_size);
    ce_ptr += mac_ce_size;
    mac_pdu_ptr += (unsigned char)mac_ce_size;
    LOG_D(NR_MAC, "[SLICING] Sent UL slice hint CE: slice_id=%d target_lcid=%d weight=%d\n",
          ue_sched_ctl->ul_slice_hint_pending, target_lcid, slice_weight);
  }

  // Contention resolution fixed subheader and MAC CE
  if (ue_cont_res_id) {
  /* ... unchanged: all remaining standard MAC CEs; function ends with
   *     offset = ((unsigned char *) mac_pdu_ptr - mac_pdu);  return offset;
   *     so the 4 bytes written above (1 subheader + 3 CE bytes) are correctly
   *     accounted for in the caller's buffer bookkeeping.                  ... */


/* ============================================================================
 * [5] [MODIFIED] A pending slice hint is now a reason to schedule downlink
 * ----------------------------------------------------------------------------
 * WHAT:    dlsch_to_schedule() answers "does this user need a downlink
 *          transmission at all?". A queued slice hint now counts as a yes.
 * VANILLA: The function checked only: pending data bytes, pending timing
 *          advance, pending beam-switch indication.
 *   vanilla:  (line absent)
 *   ours:     if (sched_ctrl->ul_slice_hint_pending >= 0)
 *               return true;
 * WHY:     The slice hint travels inside a downlink MAC PDU. If the user has no
 *          downlink data pending, no PDU would ever be built and the hint would
 *          never leave the base station — uplink slicing would silently never
 *          engage. This forces a (tiny, control-only) downlink transmission so
 *          the hint can ride out.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c:696-709
 * ========================================================================= */
static bool dlsch_to_schedule(const NR_UE_sched_ctrl_t *sched_ctrl, int frame)
{
  /* Check DL buffer, TA to be sent and  beam switch needed*/
  if (sched_ctrl->num_total_bytes > 0)
    return true;
  if (sched_ctrl->ta_apply == true)
    return true;
  if (sched_ctrl->ul_slice_hint_pending >= 0)
    return true;
  if (sched_ctrl->UE_mac_ce_ctrl.tci_state_ind.is_scheduled)
    return true;
  // if none of the condition for dlsch to be scheduled are met
  return false;
}


/* ============================================================================
 * [6] [ADDED] SLsched_t / compare_s   *** DEAD CODE ***
 * ----------------------------------------------------------------------------
 * WHAT:    A per-slice PRB-accounting struct and a qsort comparator that would
 *          order slices by estimated PRB demand.
 * VANILLA: Did not exist.
 * WHY:     Intended for an earlier design in which slices were sorted by demand
 *          and served smallest-first so that small slices always fit inside
 *          their guarantee.
 * HONESTY NOTE:
 *          Neither symbol is referenced anywhere in the fork. `compare_s` is
 *          static and never passed to qsort; `SLsched_t` is never instantiated.
 *          This is leftover scaffolding and can be deleted. It compiles only
 *          because the build does not treat -Wunused-function as an error.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c:716-732
 * ========================================================================= */
typedef struct UEsched_s {
  float coef;
  NR_UE_info_t * UE;
  int selected_mcs;
} UEsched_t;
// ============================================
// SLICE SCHEDULER STRUCTURES AND FUNCTIONS
// ============================================

// Slice scheduling structure
typedef struct SLsched_s {
  int prb_est;      // Estimated PRBs needed by this slice
  int dedi_prbs;    // Dedicated PRBs (reserved)
  int min_prbs;     // Minimum guaranteed PRBs
  int max_prbs;     // Maximum allowed PRBs
  NR_slice_info_t *SL;
} SLsched_t;

// Comparator for sorting slices by estimated PRBs (ascending)
static int compare_s(const void *a, const void *b) {
  return ((SLsched_t*)a)->prb_est - ((SLsched_t*)b)->prb_est;
}


/* ============================================================================
 * [7] [ADDED] nr_update_slice_policy() — parse slice_policy.json
 * ----------------------------------------------------------------------------
 * WHAT:    Reads the JSON file named by mac->SliceConfigFile and copies each
 *          entry's ratios onto the matching in-memory slice. The file looks
 *          like:
 *            { "rrmPolicyRatio": [
 *                { "sst":1, "sd":1, "min_ratio":60, "max_ratio":60,
 *                  "dedicated_ratio":0 }, ... ] }
 *          "sst"/"sd" identify the slice (see header note on S-NSSAI);
 *          max_ratio is the capacity share this fork actually schedules on —
 *          it is the 60 / 30 / 10 in "policy 60/30/10".
 * VANILLA: Did not exist. Upstream OAI 2.4.0 has no notion of a slice policy
 *          in the MAC at all.
 * WHY:     Keeps the policy in a separate, machine-writable file so an external
 *          controller (or a test harness sweeping ratios) can change the split
 *          without editing the gNB .conf. The naming ("rrmPolicyRatio",
 *          min/max/dedicated) follows the O-RAN RRM policy information model.
 * CALLED FROM:
 *          openair2/GNB_APP/gnb_config.c:1706, once at start-up, right after
 *          the slice list has been built from the .conf S-NSSAI list. It is NOT
 *          re-read at runtime, so editing the JSON mid-run has no effect.
 * SEMANTICS OF THE THREE RATIOS (as used by this fork):
 *          max_ratio       — the scheduling weight. Everything downstream uses
 *                            only this one.
 *          min_ratio       — parsed, sanity-checked, stored, and then never
 *                            consulted by the DL scheduler.
 *          dedicated_ratio — likewise parsed and stored but unused in DL.
 * SANITY RULES: dedicated is clamped up into min, min is clamped up into max;
 *          if the min or dedicated columns sum to more than 100% across slices
 *          both columns are wiped to 0 (max_ratio is deliberately NOT reset,
 *          because ratios like 60/30/10 are normalised by their own sum later,
 *          not required to total 100).
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c:734-831
 * ========================================================================= */
// Update slice policies from JSON config file
void nr_update_slice_policy(module_id_t module_id)
{
  gNB_MAC_INST *mac = RC.nrmac[module_id];
  NR_Slices_t *SL_info = &mac->SL_info;
  struct json_object *s_obj, *s_array, *s_array_obj;
  uint8_t sst;
  uint32_t sd;
  uint8_t min_ratio, max_ratio, dedicated_ratio;
  const char *file = mac->SliceConfigFile;

  if (!file || strlen(file) == 0) {
    LOG_D(NR_MAC, "No SliceConfigFile specified, using default policies\n");
    return;
  }

  s_obj = json_object_from_file(file);
  if (s_obj == NULL) {
    LOG_W(NR_MAC, "Cannot open slice policy file: %s\n", file);
    return;
  }

  if (!json_object_object_get_ex(s_obj, "rrmPolicyRatio", &s_array)) {
    LOG_W(NR_MAC, "Key rrmPolicyRatio not found in policy file\n");
    json_object_put(s_obj);
    return;
  }

  if (json_object_get_type(s_array) != json_type_array) {
    LOG_W(NR_MAC, "rrmPolicyRatio is not an array\n");
    json_object_put(s_obj);
    return;
  }

  LOG_I(NR_MAC, "Loading slice policies from %s\n", file);

  for (int i = 0; i < json_object_array_length(s_array); i++) {
    s_array_obj = json_object_array_get_idx(s_array, i);

    struct json_object *sst_obj, *sd_obj, *min_obj, *max_obj, *dedi_obj;
    
    if (!json_object_object_get_ex(s_array_obj, "sst", &sst_obj)) continue;
    sst = json_object_get_int(sst_obj);
    
    if (json_object_object_get_ex(s_array_obj, "sd", &sd_obj)) {
      sd = json_object_get_int(sd_obj);
    } else {
      sd = 0xffffff;  // No SD
    }
    
    min_ratio = json_object_object_get_ex(s_array_obj, "min_ratio", &min_obj) 
                ? json_object_get_int(min_obj) : 0;
    max_ratio = json_object_object_get_ex(s_array_obj, "max_ratio", &max_obj)
                ? json_object_get_int(max_obj) : 100;
    dedicated_ratio = json_object_object_get_ex(s_array_obj, "dedicated_ratio", &dedi_obj)
                      ? json_object_get_int(dedi_obj) : 0;

    // Sanity checks
    if (dedicated_ratio > min_ratio) {
      LOG_W(NR_MAC, "min_ratio %d < dedicated_ratio %d, adjusting\n", min_ratio, dedicated_ratio);
      min_ratio = dedicated_ratio;
    }
    if (min_ratio > max_ratio) {
      LOG_W(NR_MAC, "max_ratio %d < min_ratio %d, adjusting\n", max_ratio, min_ratio);
      max_ratio = min_ratio;
    }

    // Find matching slice and update policy
    SL_iterator(SL_info->list, SL) {
      if (SL->nssai.sst == sst && SL->nssai.sd == sd) {
        SL->spolicy.min_ratio = min_ratio;
        SL->spolicy.max_ratio = max_ratio;
        SL->spolicy.dedicated_ratio = dedicated_ratio;
        LOG_I(NR_MAC, "Updated slice (SST=%d SD=0x%x): min=%d%% max=%d%% dedicated=%d%%\n",
              sst, sd, min_ratio, max_ratio, dedicated_ratio);
      }
    }
  }

  // Validate total ratios
  int sum_min = 0, sum_dedi = 0;
  SL_iterator(SL_info->list, SL) {
    sum_min += SL->spolicy.min_ratio;
    sum_dedi += SL->spolicy.dedicated_ratio;
  }

  if (sum_min > 100 || sum_dedi > 100) {
    LOG_W(NR_MAC, "Sum of min_ratio (%d) or dedicated_ratio (%d) exceeds 100%%, resetting to defaults\n", 
          sum_min, sum_dedi);
    SL_iterator(SL_info->list, SL) {
      SL->spolicy.min_ratio = 0;
      SL->spolicy.dedicated_ratio = 0;
    }
  }

  json_object_put(s_obj);  // Free JSON object
  LOG_I(NR_MAC, "Slice policy update complete\n");
}


/* ============================================================================
 * [8] [ADDED] nr_store_dl_slice_info() — map logical channel -> slice id
 * ----------------------------------------------------------------------------
 * WHAT:    For every connected user and every one of its logical channels,
 *          records which slice that channel belongs to, in
 *          sched_ctrl->dl_sl_info[lcid].sid. The match is by S-NSSAI: the
 *          channel's (sst, sd) pair is compared against each configured slice.
 * VANILLA: Did not exist. Upstream tracks logical channels but attaches no
 *          slice identity to them; nr_lc_config_t.nssai is carried around and
 *          simply never used for scheduling.
 * WHY:     This is the classification step. Everything else in the fork keys
 *          off "which slice does this LCID belong to". Without it there is no
 *          way to tell a 60%-slice byte from a 10%-slice byte, because by the
 *          time the scheduler sees them they are just RLC queue depths.
 *          Slice id 0 is the fallback "default slice" used for signalling
 *          radio bearers and for any data bearer whose S-NSSAI matches nothing.
 * COST:    Runs every DL slot over every UE x every logical channel. Cheap at
 *          our scale (<=3 UEs, <=4 channels each) but it is an O(UE*LC*slices)
 *          rescan of information that only changes at bearer setup.
 * HONESTY NOTES:
 *          - The `transm_interrupt` early-continue skips remapping the default
 *            data channel while a transmission interruption timer is running,
 *            which leaves a stale mapping in place rather than clearing it.
 *          - A data bearer whose S-NSSAI matches no configured slice keeps
 *            sid = 0 and, as a consequence, is exempt from all slice
 *            enforcement later (see block [25]).
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c:834-862
 * ========================================================================= */
// Map each logical channel to its corresponding slice ID
void nr_store_dl_slice_info(gNB_MAC_INST *mac) {
  NR_UEs_t *UE_info = &mac->UE_info;
  NR_Slices_t *SL_info = &mac->SL_info;

  UE_iterator(UE_info->connected_ue_list, UE) {
    NR_UE_sched_ctrl_t *sched_ctrl = &UE->UE_sched_ctrl;

    for (int i = 0; i < seq_arr_size(&sched_ctrl->lc_config); ++i) {
      const nr_lc_config_t *lc = seq_arr_at(&sched_ctrl->lc_config, i);
      const int lcid = lc->lcid;

      if (lcid == DL_SCH_LCID_DTCH && nr_timer_is_active(&sched_ctrl->transm_interrupt))
        continue;

      sched_ctrl->dl_sl_info[lcid].nssai = lc->nssai;
      sched_ctrl->dl_sl_info[lcid].sid = 0;

      SL_iterator(SL_info->list, SL) {
        if (SL->nssai.sst == lc->nssai.sst && SL->nssai.sd == lc->nssai.sd) {
          sched_ctrl->dl_sl_info[lcid].sid = SL->sid;
          LOG_D(NR_MAC, "[UE %04x] LCID %d mapped to Slice %d (SST=%d SD=0x%x)\n",
                UE->rnti, lcid, SL->sid, lc->nssai.sst, lc->nssai.sd);
          break;
        }
      }
    }
  }
}


/* ============================================================================
 * [9] [ADDED] nr_get_ue_active_slice_list() — which slices have data right now
 * ----------------------------------------------------------------------------
 * WHAT:    Once per DL slot, per user: sums the pending transmit-queue depth
 *          (bytes_in_buffer, reported by the RLC layer) of all logical channels
 *          belonging to each slice, and builds a compact array
 *          avail_slice_list[] holding only the slices that have at least one
 *          byte waiting. num_slice_d is how many made the cut.
 * VANILLA: Did not exist.
 * WHY:     The weighted round robin must only rotate among slices that
 *          actually have something to send. If an idle slice were kept in the
 *          rotation it would win slots and transmit nothing, wasting airtime
 *          proportional to its weight — a 60%-weight idle slice would idle 60%
 *          of the cell. "Only slices with real bytes are candidates" is what
 *          makes the scheme work-conserving.
 * ORDERING:
 *          Entries are filled by ascending slice id, so avail_slice_list is
 *          sorted; the credit selector in block [18] does not depend on order,
 *          but the older selector in block [10] did.
 * FALLBACK:
 *          If no slice has data, the list is stuffed with a single entry for
 *          slice 0 (the default/signalling slice) and num_slice_d = 1, so the
 *          caller always sees a non-empty list.
 * HONESTY NOTE:
 *          The `frame` and `slot` parameters are accepted but never used.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c:864-913
 * ========================================================================= */
// Build list of active slices for each UE (only slices with actual RLC data)
void nr_get_ue_active_slice_list(gNB_MAC_INST *mac, frame_t frame, slot_t slot) {
  NR_UEs_t *UE_info = &mac->UE_info;

  UE_iterator(UE_info->connected_ue_list, UE) {
    NR_UE_sched_ctrl_t *sched_ctrl = &UE->UE_sched_ctrl;

    for (int l = 0; l <= MAX_NUM_SLICE; l++) {
      sched_ctrl->avail_slice_list[l].sid = -1;
      sched_ctrl->avail_slice_list[l].bytes = 0;
    }

    // Track which slices are configured and sum actual RLC buffer bytes per slice
    uint16_t slice_mapped[MAX_NUM_SLICE + 1] = {0};
    uint32_t slice_bytes[MAX_NUM_SLICE + 1] = {0};
    int num_lc = seq_arr_size(&sched_ctrl->lc_config);

    for (int i = 0; i < num_lc; ++i) {
      const nr_lc_config_t *lc = seq_arr_at(&sched_ctrl->lc_config, i);
      const int lcid = lc->lcid;
      int16_t sid = sched_ctrl->dl_sl_info[lcid].sid;

      if (sid > 0 && sid <= MAX_NUM_SLICE) {
        slice_mapped[sid] = 1;
        slice_bytes[sid] += sched_ctrl->rlc_status[lcid].bytes_in_buffer;
      }
    }

    // Only add slices that have actual buffered data
    sched_ctrl->num_slice_d = 0;
    int k = 0;
    for (int i = 1; i <= MAX_NUM_SLICE; ++i) {
      if (slice_mapped[i] && slice_bytes[i] > 0) {
        sched_ctrl->avail_slice_list[k].sid = i;
        sched_ctrl->avail_slice_list[k].bytes = slice_bytes[i];
        sched_ctrl->num_slice_d++;
        k++;
      }
    }

    // Fallback: if no data slices have data, use default slice 0
    if (sched_ctrl->num_slice_d == 0) {
      sched_ctrl->avail_slice_list[0].sid = 0;
      sched_ctrl->num_slice_d = 1;
    }

    LOG_D(NR_MAC, "[UE %04x] Active slices: num_slice_d=%d\n",
          UE->rnti, sched_ctrl->num_slice_d);
  }
}


/* ============================================================================
 * [10] [ADDED] nr_slice_preprocess()   *** DEAD CODE ***
 * ----------------------------------------------------------------------------
 * WHAT:    An earlier, UNWEIGHTED slot-owner selector: with 2 active slices it
 *          alternates on slot parity; with 3+ it picks slot index modulo the
 *          number of active slices, with a linear fallback scan if the chosen
 *          slice turns out to be empty.
 * VANILLA: Did not exist.
 * WHY IT MATTERS THAT IT IS DEAD:
 *          This function ignores the policy weights entirely — three slices
 *          would get 33/33/33, not 60/30/10. It is superseded by the
 *          credit-based selector in block [18]. It is defined here and declared
 *          `extern` at gNB_scheduler_ulsch.c:41, but there is NO call site
 *          anywhere in the fork. Reviewers reading top-to-bottom will hit this
 *          before the real selector; do not mistake it for the live algorithm.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c:914-969
 * ========================================================================= */
// Select which slice each UE will be scheduled for in this slot
void nr_slice_preprocess(gNB_MAC_INST *mac, frame_t frame, slot_t slot) {
  LOG_D(NR_MAC, "nr_slice_preprocess called frame=%d slot=%d\n", frame, slot);
  NR_UEs_t *UE_info = &mac->UE_info;
  int ue_ind = 0;

  UE_iterator(UE_info->connected_ue_list, UE) {
    NR_UE_sched_ctrl_t *sched_ctrl = &UE->UE_sched_ctrl;

    if (sched_ctrl->ul_failure)
      continue;

    sched_ctrl->alreadySched = false;

    LOG_D(NR_MAC, "[UE %04x] num_slice_d=%d, selecting slice...\n", UE->rnti, sched_ctrl->num_slice_d);
    switch (sched_ctrl->num_slice_d) {
      case 0:
        sched_ctrl->slice_for_this_sched = 0;
        LOG_D(NR_MAC, "[UE %04x] Selected Slice 0 (no data slices)\n", UE->rnti);
        break;
      case 1:
        sched_ctrl->slice_for_this_sched = sched_ctrl->avail_slice_list[0].sid;
        LOG_D(NR_MAC, "[UE %04x] Selected Slice %d (only 1 slice)\n", UE->rnti, sched_ctrl->slice_for_this_sched);
        break;
      case 2:
        {
          int idx = slot % 2;
          sched_ctrl->slice_for_this_sched = sched_ctrl->avail_slice_list[idx].sid;
          LOG_D(NR_MAC, "[UE %04x] Selected Slice %d (2 slices, slot=%d, idx=%d)\n", UE->rnti, sched_ctrl->slice_for_this_sched, slot, idx);
        }
        break;
      default:
        {
          int slice_idx = (slot + ue_ind) % sched_ctrl->num_slice_d;
          LOG_D(NR_MAC, "[UE %04x] %d slices, slot=%d, ue_ind=%d, trying slice_idx=%d\n", 
                UE->rnti, sched_ctrl->num_slice_d, slot, ue_ind, slice_idx);
          if (sched_ctrl->avail_slice_list[slice_idx].bytes > 0) {
            sched_ctrl->slice_for_this_sched = sched_ctrl->avail_slice_list[slice_idx].sid;
            LOG_D(NR_MAC, "[UE %04x] Selected Slice %d (round-robin, has %d bytes)\n", 
                  UE->rnti, sched_ctrl->slice_for_this_sched, sched_ctrl->avail_slice_list[slice_idx].bytes);
          } else {
            for (int kk = 1; kk < sched_ctrl->num_slice_d; kk++) {
              if (sched_ctrl->avail_slice_list[kk].bytes > 0) {
                sched_ctrl->slice_for_this_sched = sched_ctrl->avail_slice_list[kk].sid;
                LOG_D(NR_MAC, "[UE %04x] Selected Slice %d (fallback, has %d bytes)\n", 
                      UE->rnti, sched_ctrl->slice_for_this_sched, sched_ctrl->avail_slice_list[kk].bytes);
                break;
              }
            }
          }
        }
        break;
    }
    ue_ind++;
  }
}


/* ============================================================================
 * [11] [ADDED] Banner comment at the top of pf_dl()  *** MISLEADING ***
 * ----------------------------------------------------------------------------
 * WHAT:    Two comment lines claiming that slicing imposes no PRB limits and
 *          that the full bandwidth part is always used.
 * VANILLA: Did not exist (the surrounding declarations are unchanged).
 * WHY:     It describes the DEFAULT byte-budget mode, in which the transport
 *          block does span the whole bandwidth and slices are separated only by
 *          byte counts.
 * HONESTY NOTE:
 *          As written the comment is wrong for two of the three modes. Blocks
 *          [12] and [13], less than 200 lines below, do exactly what it says
 *          does not happen: they pin rbStart/rbStop to a slice sub-range
 *          (FDM_ROUND_ROBIN / MULTI_UE_FDM) and cap max_rbSize to a slice's
 *          proportional share. Read the code, not this comment.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c:1001-1002
 * ========================================================================= */
static void pf_dl(gNB_MAC_INST *mac,
                  post_process_pdsch_t *pp_pdsch,
                  NR_UE_info_t **UE_list,
                  int max_num_ue,
                  int num_beams,
                  int n_rb_sched[num_beams])
{
  frame_t frame = pp_pdsch->frame;
  slot_t slot = pp_pdsch->slot;

  NR_ServingCellConfigCommon_t *scc=mac->common_channels[0].ServingCellConfigCommon;
  // UEs that could be scheduled
  UEsched_t UE_sched[MAX_MOBILES_PER_GNB + 1] = {0};
  int remainUEs[num_beams];
  for (int i = 0; i < num_beams; i++)
    remainUEs[i] = max_num_ue;
  int numUE = 0;

  // Frequency-domain slicing: no per-slice PRB limits (full BWP always used)
  // Byte budgets are computed after TBS is known and enforced at MAC PDU assembly
  int CC_id = 0;
  int slots_per_frame = mac->frame_structure.numb_slots_frame;

  /* ... unchanged: retransmission loop, then per-UE proportional-fair scoring
   *     and qsort of the candidate list ...                                 */


/* ============================================================================
 * [12] [ADDED] FDM mode: pin this slot's slice to its own PRB sub-range
 * ----------------------------------------------------------------------------
 * WHAT:    Before the normal "find a free run of PRBs" scan, if FDM mode is on
 *          and this user has a slice selected for this slot, the search window
 *          [rbStart, rbStop] is narrowed to that slice's fixed slice of the
 *          spectrum. Slice sizes are the bandwidth part split proportionally to
 *          the policy weights, laid out back to back in slice-id order — e.g.
 *          with 106 PRBs and 60/30/10: slice 1 -> PRBs 0..62, slice 2 ->
 *          63..93, slice 3 -> 94..104.
 * VANILLA: rbStart/rbStop were simply 0 and bwpSize-1: every user could be
 *          placed anywhere in the bandwidth part.
 *   vanilla:  int rbStart = 0; // WRT BWP start
 *             int rbStop = bwp_info.bwpSize - 1;
 *             // Freq-demain allocation
 *   ours:     (same two lines, then the pinning block below, then a reworded
 *             comment "Freq-domain allocation: scan past taken PRBs WITHIN the
 *             (possibly slice-pinned) [rbStart, rbStop] range.")
 * WHY:     This is frequency-domain slicing: each slice always transmits in the
 *          same part of the band, so an observer with a spectrum analyser sees
 *          the split directly, and two slices can in principle be served in the
 *          SAME slot on different frequencies. In practice this mode was not
 *          the one used for the published results — TDM (block [18]) was —
 *          because a single transport block per user per slot means the
 *          frequency split only ever applies to whichever slice owns the slot.
 * ENV GATES (read once, cached in function-static ints):
 *          MULTI_UE_FDM      — FDM across users
 *          FDM_ROUND_ROBIN   — FDM with round-robin slot ownership (one user)
 *          TDM_ROUND_ROBIN   — read here only so block [13] can exempt itself
 *          All default to 0, i.e. all three blocks are inert unless the
 *          operator exports the variable before launching the gNB.
 * NOTE:    The `LOG_D(... slice_for_this_sched=%d before alloc ...)` trace two
 *          screens above is also fork-added.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c:1117, 1167-1217
 * ========================================================================= */
    NR_UE_sched_ctrl_t *sched_ctrl = &iterator->UE->UE_sched_ctrl;
    const uint16_t rnti = iterator->UE->rnti;
    LOG_D(NR_MAC, "[UE %04x] slice_for_this_sched=%d before alloc\n", rnti, sched_ctrl->slice_for_this_sched);

    /* ... unchanged: HARQ-process availability check, beam allocation,
     *     time-domain allocation (TDA) lookup, symbol bitmap ...            */

    uint16_t *rballoc_mask = mac->common_channels[CC_id].vrb_map[beam.idx];
    bwp_info_t bwp_info = get_pdsch_bwp_start_size(mac, iterator->UE);
    int rbStart = 0; // WRT BWP start
    int rbStop = bwp_info.bwpSize - 1;
    int bwp_start = bwp_info.bwpStart;

    /* v8.0.0/v8.2.0 FDM PRB-pinning: when this UE has a specific slice
     * selected for this slot (slice_for_this_sched > 0) AND either MULTI_UE_FDM
     * (multi-UE) or FDM_ROUND_ROBIN (single-UE round-robin) is on, pin
     * rbStart/rbStop to that slice's stable PRB range computed from the
     * policy max_ratio. Each slice consistently uses its dedicated frequency
     * region — TRUE FDM in the resource grid view. */
    static int multi_ue_fdm = -1;
    static int fdm_rr = -1;
    static int tdm_rr = -1;
    if (multi_ue_fdm < 0) {
      const char *e = getenv("MULTI_UE_FDM");
      multi_ue_fdm = (e && atoi(e) > 0) ? 1 : 0;
    }
    if (fdm_rr < 0) {
      const char *e = getenv("FDM_ROUND_ROBIN");
      fdm_rr = (e && atoi(e) > 0) ? 1 : 0;
    }
    if (tdm_rr < 0) {
      const char *e = getenv("TDM_ROUND_ROBIN");
      tdm_rr = (e && atoi(e) > 0) ? 1 : 0;
    }
    int fdm_active = 0;
    if ((multi_ue_fdm || fdm_rr) && mac->dl_num_slice > 1 && sched_ctrl->slice_for_this_sched > 0) {
      int sum_r = 0;
      for (int i = 1; i <= mac->dl_num_slice && mac->SL_info.list[i]; i++)
        sum_r += mac->SL_info.list[i]->spolicy.max_ratio;
      if (sum_r > 0) {
        int prb_cursor = 0;
        for (int i = 1; i <= mac->dl_num_slice && mac->SL_info.list[i]; i++) {
          int slice_size = (bwp_info.bwpSize * mac->SL_info.list[i]->spolicy.max_ratio) / sum_r;
          if (i == sched_ctrl->slice_for_this_sched) {
            rbStart = prb_cursor;
            int new_stop = prb_cursor + slice_size - 1;
            if (new_stop >= (int)bwp_info.bwpSize) new_stop = bwp_info.bwpSize - 1;
            if (new_stop < rbStart) new_stop = rbStart;
            rbStop = new_stop;
            fdm_active = 1;
            LOG_W(NR_MAC, "[FDM] rnti=0x%04x slice=%d rb=%d-%d (slice_size=%d bwp=%d)\n",
                  rnti, sched_ctrl->slice_for_this_sched, rbStart, rbStop,
                  slice_size, bwp_info.bwpSize);
            break;
          }
          prb_cursor += slice_size;
        }
      }
    }

    // Freq-domain allocation: scan past taken PRBs WITHIN the (possibly
    // slice-pinned) [rbStart, rbStop] range.
    while (rbStart < rbStop && (rballoc_mask[rbStart + bwp_start] & slbitmap))
      rbStart++;

    uint16_t max_rbSize = 1;

    while (rbStart + max_rbSize <= rbStop && !(rballoc_mask[rbStart + max_rbSize + bwp_start] & slbitmap))
      max_rbSize++;


/* ============================================================================
 * [13] [ADDED] Cap this user's PRB count to the slice's proportional share
 * ----------------------------------------------------------------------------
 * WHAT:    After the free-PRB scan has produced max_rbSize (the largest
 *          contiguous run available), clamp it to bwpSize * my_weight /
 *          sum_of_weights — i.e. a 30%-slice may never be granted more than
 *          ~30% of the band in one shot, even if the band is idle.
 * VANILLA: Did not exist; max_rbSize was used as found.
 * WHY:     In the byte-budget/FDM family of modes this is the frequency-domain
 *          guarantee: it bounds a slice's instantaneous footprint so a bursty
 *          slice cannot momentarily monopolise the carrier.
 * DELIBERATELY SKIPPED IN TWO CASES:
 *          - fdm_active: rbStop was already pinned in block [12], so capping
 *            again would shrink the slice below its own region.
 *          - tdm_rr: in time-domain mode the whole point is that the owning
 *            slice gets the ENTIRE bandwidth for its slot; the ratio is paid
 *            in slots, not in PRBs. Capping here would double-charge the
 *            policy and a 10% slice would end up with 1% of capacity.
 *            This exemption is why TDM mode reaches the target 60/30/10.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c:1224-1240
 * ========================================================================= */
    // Multi-PDSCH: cap first PDSCH to its slice's proportional share of PRBs
    // (skipped when fdm_active, since rbStop is already pinned to the slice range)
    // (skipped when tdm_rr, since TDM gives each slice the FULL BWP for its slot)
    if (!fdm_active && !tdm_rr && mac->dl_num_slice > 1 && sched_ctrl->slice_for_this_sched > 0) {
      int sum_r = 0;
      int my_r = mac->SL_info.list[sched_ctrl->slice_for_this_sched]
                   ? mac->SL_info.list[sched_ctrl->slice_for_this_sched]->spolicy.max_ratio : 0;
      for (int i = 1; i <= mac->dl_num_slice && mac->SL_info.list[i]; i++)
        sum_r += mac->SL_info.list[i]->spolicy.max_ratio;
      if (sum_r > 0 && my_r > 0) {
        int slice_max_rb = (bwp_info.bwpSize * my_r) / sum_r;
        if (slice_max_rb < min_rbSize) slice_max_rb = min_rbSize;
        if ((int)max_rbSize > slice_max_rb) {
          max_rbSize = slice_max_rb;
        }
      }
    }

    /* ... unchanged: min_rbSize check, PDCCH control-channel candidate (CCE)
     *     allocation, HARQ-ack (PUCCH) scheduling, sched_pdsch initialisation
     *     ...                                                               */


/* ============================================================================
 * [14] [MODIFIED] Reserve 4 extra bytes of MAC overhead for the slice hint
 * ----------------------------------------------------------------------------
 * WHAT:    `oh` is the header overhead the scheduler budgets for when deciding
 *          how many PRBs are needed to carry N payload bytes. It now includes
 *          4 bytes when a slice hint is queued.
 * VANILLA:
 *   vanilla:  const int oh = 3 * 4 + (sched_ctrl->ta_apply ? 2 : 0);
 *   ours:     const int oh = 3 * 4 + (sched_ctrl->ta_apply ? 2 : 0) + (sched_ctrl->ul_slice_hint_pending >= 0 ? 4 : 0);
 * WHY:     The slice-hint control element from block [4] costs 1 subheader byte
 *          + 3 payload bytes. Without reserving them the transport block would
 *          be sized exactly for the data, the control element would consume 4
 *          bytes of it, and the last RLC segment would be truncated — showing up
 *          as sporadic retransmissions whenever uplink slicing was active.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c:1320
 * ========================================================================= */
    // Fix me: currently, the RLC does not give us the total number of PDUs
    // awaiting. Therefore, for the time being, we put a fixed overhead of 12
    // (for 4 PDUs) and optionally + 2 for TA. Once RLC gives the number of
    // PDUs, we replace with 3 * numPDUs
    const int oh = 3 * 4 + (sched_ctrl->ta_apply ? 2 : 0) + (sched_ctrl->ul_slice_hint_pending >= 0 ? 4 : 0);
    //const int oh = 3 * sched_ctrl->dl_pdus_total + (sched_ctrl->ta_apply ? 2 : 0);
    nr_find_nb_rb(sched_pdsch.Qm,
                  sched_pdsch.R,
                  1, // no transform precoding for DL
                  sched_pdsch.nrOfLayers,
                  tda_info.nrOfSymbols,
                  sched_pdsch.dmrs_parms.N_PRB_DMRS * sched_pdsch.dmrs_parms.N_DMRS_SLOT,
                  sched_ctrl->num_total_bytes + oh,
                  min_rbSize,
                  max_rbSize,
                  &sched_pdsch.tb_size,
                  &sched_pdsch.rbSize);


/* ============================================================================
 * [15] [ADDED] Byte-budget computation (the DEFAULT slicing mode)
 * ----------------------------------------------------------------------------
 * WHAT:    Once the transport block size for this slot is known, split it among
 *          the slices that have data, proportionally to their policy weights,
 *          and store the result in sched_ctrl->slice_byte_budget[sid]. With a
 *          6000-byte block and slices 1/2/3 active at 60/30/10, the budgets are
 *          3600 / 1800 / 600 bytes.
 * VANILLA: Did not exist.
 * WHY:     This is the alternative to time-slicing: instead of giving whole
 *          slots to one slice, ONE transport block carries all slices, and each
 *          slice's contribution is capped. It is finer-grained (the ratio is
 *          honoured every single slot rather than on average) and it is the
 *          mode that runs when neither TDM_ROUND_ROBIN nor FDM_ROUND_ROBIN is
 *          set, signalled by the sentinel value slice_for_this_sched == -2.
 * NORMALISATION:
 *          sum_ratios is summed over ACTIVE slices only, so if the 30% slice is
 *          idle the remaining two share the block 60:10 -> 85.7%:14.3%. The
 *          scheme is therefore work-conserving: unused share is redistributed
 *          in proportion, never wasted.
 * HONESTY NOTE:
 *          The last line sets the budget for slice 0 (signalling) to the whole
 *          block "SRBs: unlimited", but it is never read: the enforcement code
 *          in block [25] only consults budgets for logical channels with
 *          lcid >= 4 and slice id > 0. It is harmless but dead.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c:1334-1354
 * ========================================================================= */
    // Frequency-domain slicing: compute per-slice byte budgets from TBS (BEFORE post_process_dlsch)
    if (mac->dl_num_slice > 1 && sched_ctrl->slice_for_this_sched == -2) {
      int sum_ratios = 0;
      for (int k = 0; k < sched_ctrl->num_slice_d; k++) {
        int sid = sched_ctrl->avail_slice_list[k].sid;
        if (sid > 0 && sid <= MAX_NUM_SLICE)
          sum_ratios += mac->SL_info.list[sid]->spolicy.max_ratio;
      }
      if (sum_ratios == 0) sum_ratios = 1;
      for (int k = 0; k < sched_ctrl->num_slice_d; k++) {
        int sid = sched_ctrl->avail_slice_list[k].sid;
        if (sid > 0 && sid <= MAX_NUM_SLICE) {
          sched_ctrl->slice_byte_budget[sid] =
            (sched_pdsch.tb_size * mac->SL_info.list[sid]->spolicy.max_ratio) / sum_ratios;
          LOG_D(NR_MAC, "[UE %04x] Slice %d byte_budget=%u (ratio=%d/%d, TBS=%d)\n",
                rnti, sid, sched_ctrl->slice_byte_budget[sid],
                mac->SL_info.list[sid]->spolicy.max_ratio, sum_ratios, sched_pdsch.tb_size);
        }
      }
      sched_ctrl->slice_byte_budget[0] = sched_pdsch.tb_size; // SRBs: unlimited
    }


/* ============================================================================
 * [16] [DISABLED - failed experiment] Multi-PDSCH FDM worker gate
 * ----------------------------------------------------------------------------
 * WHAT:    ~200 lines that attempt to transmit TWO independent data blocks to
 *          the same user in one slot — one per slice, on disjoint PRBs — by
 *          handing the second one to a background thread while the main thread
 *          builds the first, then joining with a 200 us deadline and either
 *          committing or rolling back.
 * VANILLA: Did not exist.
 * WHY IT IS HERE AT ALL:
 *          It is shown only because live code branches around it: the `mp_done`
 *          flag it sets is what block [17] tests, and the helper functions in
 *          block [31] exist solely for it.
 * STATUS:  Dead by default. The whole block is behind `mac->multi_pdsch_enable`,
 *          which is set from env MULTI_PDSCH_ENABLE (main.c:346) and is false in
 *          every configuration used for results. The experiment failed: sending
 *          two blocks meant two control-channel messages and two HARQ processes
 *          per slot, and the phone mis-decoded them, so it was abandoned in
 *          favour of the time-domain scheme. Body elided here.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c:1356-1561
 * ========================================================================= */
    /* === v7.0.0: worker-driven multi-PDSCH gate (replaces if(0) block) ===
     * When the gate fires:
     *   - main thread pre-reserves shared counters and snapshots P2 inputs
     *   - worker computes P2 PDCCH/PDSCH/TX into staging buffers
     *   - main thread runs P1 normally (post_process_dlsch)
     *   - main thread joins worker (200µs); on success commits, on timeout rolls back
     * If the gate is closed (or any sub-condition fails), the legacy single-PDSCH
     * path runs in the !mp_done branch below.
     */
    bool mp_done = false;

    if (mac->multi_pdsch_enable
        && mac->dl_num_slice > 1
        && sched_ctrl->num_slice_d > 1
        && sched_ctrl->available_dl_harq.head >= 0
        && n_rb_sched[beam.idx] >= min_rbSize
        && !multi_pdsch_worker_busy(mac)) {

      /* ... ~180 lines elided: second-slice selection, second control-channel
       *     candidate + HARQ-ack allocation, HARQ id juggling, FAPI slot
       *     pre-reservation, worker submit, join-with-timeout, commit or
       *     rollback. Sets mp_done = true on success.                       */
    }


/* ============================================================================
 * [17] [MODIFIED] The normal single-block path, plus a genuine upstream bugfix
 * ----------------------------------------------------------------------------
 * WHAT:    Wraps the ordinary "build the PDU and mark the PRBs as used" tail of
 *          the loop in `if (!mp_done)`, and fixes the loop that marks PRBs.
 * VANILLA:
 *   vanilla:  post_process_dlsch(mac, pp_pdsch, iterator->UE, &sched_pdsch);
 *             n_rb_sched[beam.idx] -= sched_pdsch.rbSize;
 *             for (int rb = bwp_start; rb < sched_pdsch.rbSize; rb++)
 *               rballoc_mask[rb + sched_pdsch.rbStart] |= slbitmap;
 *   ours:     for (int rb = 0; rb < sched_pdsch.rbSize; rb++)
 *               rballoc_mask[rb + sched_pdsch.rbStart + bwp_start] |= slbitmap;
 * WHY:     rballoc_mask records which PRBs of the carrier are already taken this
 *          slot, so the next user is not placed on top of the previous one.
 *          Upstream's loop STARTS the counter at bwp_start instead of adding
 *          bwp_start to the index. When the bandwidth part starts at PRB 0
 *          (the usual single-BWP case) the two agree by accident. When it does
 *          not, upstream marks the wrong PRBs and marks too few of them
 *          (it iterates bwp_start..rbSize instead of 0..rbSize), i.e. it can
 *          both under-reserve and mis-locate. The fork's form is the correct
 *          one. This is an upstream bug the fork had to fix because slice
 *          pinning (block [12]) makes multiple non-overlapping allocations in a
 *          single slot the normal case rather than a corner case.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c:1563-1576
 * ========================================================================= */
    if (!mp_done) {
      post_process_dlsch(mac, pp_pdsch, iterator->UE, &sched_pdsch);

      /* transmissions: directly allocate */
      n_rb_sched[beam.idx] -= sched_pdsch.rbSize;

      for (int rb = 0; rb < sched_pdsch.rbSize; rb++)
        rballoc_mask[rb + sched_pdsch.rbStart + bwp_start] |= slbitmap;
    }

    remainUEs[beam.idx]--;
    iterator++;
  }
}


/* ============================================================================
 * [18] [ADDED] Per-slot slice selection in nr_dlsch_preprocessor()
 *              *** THE SCHEDULING POLICY — this is where 60/30/10 is decided ***
 * ----------------------------------------------------------------------------
 * WHAT:    Before the proportional-fair allocator runs, and only when more than
 *          one slice is configured, this block:
 *            1. refreshes every user's transmit-queue depths,
 *            2. re-derives the logical-channel -> slice map (block [8]),
 *            3. computes the active-slice list (block [9]),
 *            4. reads the mode env vars, and
 *            5. for each user, decides what slice_for_this_sched holds for this
 *               slot — which is the value that ends up as slice_id_override in
 *               the enforcement filter of block [25].
 * VANILLA: Did not exist at all. Upstream's nr_dlsch_preprocessor() computes a
 *          few bandwidth numbers and immediately calls pf_dl().
 *
 * THE TWO POSSIBLE OUTCOMES OF STEP 5
 * -----------------------------------
 *   TDM / FDM round robin (env TDM_ROUND_ROBIN=1 or FDM_ROUND_ROBIN=1):
 *       slice_for_this_sched = a positive slice id — that slice OWNS the slot
 *       and, per block [25], is the only slice whose bytes may be transmitted.
 *
 *   default (no env var):
 *       slice_for_this_sched = -2, the sentinel meaning "byte-budget mode":
 *       all slices may transmit in this slot, each capped by the budget
 *       computed in block [15].
 *
 * THE CREDIT ALGORITHM (v8.4.0), in plain terms
 * ---------------------------------------------
 *   Each slice has a running credit counter. Every slot, every slice that has
 *   data adds its policy weight to its counter (60, 30 or 10). The slice with
 *   the highest counter wins the slot and pays 100. Over N slots slice i wins
 *   about N * weight_i / sum(weights) slots — 60/30/10 of the airtime.
 *
 *   Why credits rather than a fixed repeating pattern: a slice that is idle for
 *   a while keeps accumulating credit while others are picked, so when its
 *   traffic resumes it wins immediately and its long-run share is preserved.
 *   A fixed pattern would simply forfeit the idle slice's turns. The comment
 *   notes this restores the behaviour of an earlier v2.0.0 implementation that
 *   an intermediate "bin-based" round robin had regressed.
 *
 *   `picked = 0` when nothing qualifies (no active slice with bytes). Slice id 0
 *   means "no owner", and block [25] then applies no filtering at all, so
 *   signalling traffic is never blocked by slicing.
 *
 * IMPORTANT SCOPE LIMIT (honest statement of what this does NOT do):
 *   dl_slice_credits[] lives in the per-USER structure (NR_UE_sched_ctrl_t), so
 *   the weighted rotation is per user. With several users each carrying several
 *   slices, this enforces the ratio WITHIN each user's traffic, not across
 *   users. Cross-user slice enforcement is a separate, later change (and on the
 *   uplink side it required its own patch).
 *
 * The two memsets each slot are what make the byte budgets of block [15] a
 * per-slot quantity rather than a running total.
 *
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c:1598-1721
 *          (enclosing function begins at :1578)
 * ========================================================================= */
static void nr_dlsch_preprocessor(gNB_MAC_INST *mac, post_process_pdsch_t *pp_pdsch)
{
  NR_UEs_t *UE_info = &mac->UE_info;

  /* ... unchanged: early return if no UE, bandwidth and max-UE computation ... */

  // Slice-aware scheduling
  if (mac->dl_num_slice > 1) {
    LOG_D(NR_MAC, "=== FREQ-DOMAIN SLICE SCHEDULING: dl_num_slice=%d ===\n", mac->dl_num_slice);
    UE_iterator(UE_info->connected_ue_list, UE) {
      update_dlsch_buffer(pp_pdsch->frame, pp_pdsch->slot, UE);
    }
    nr_store_dl_slice_info(mac);
    nr_get_ue_active_slice_list(mac, pp_pdsch->frame, pp_pdsch->slot);

    /* v8.2.0 TRUE FDM mode (env FDM_ROUND_ROBIN=1):
     * - Round-robin which slice owns this slot per UE
     * - That slice's PDSCH ALWAYS uses its slice-specific PRB range
     *   (computed from policy max_ratio in pf_dl with MULTI_UE_FDM=1 path)
     * - Each slice consistently transmits on its dedicated frequency region
     *
     * Time-averaged frequency-time grid:
     *   Slice 1 (60%): always uses PRBs 0..63
     *   Slice 2 (30%): always uses PRBs 64..95
     *   Slice 3 (10%): always uses PRBs 96..105
     *
     * Default mode (FDM_ROUND_ROBIN=0): byte-budget (v5.0.0).
     *
     * v8.3.0 TDM_ROUND_ROBIN: weighted round-robin picks one slice per slot,
     * but the slice uses the FULL BWP for its slot (no PRB pinning, no cap).
     * Pure time-domain slicing. */
    static int fdm_rr = -1;
    static int tdm_rr = -1;
    if (fdm_rr < 0) {
      const char *e = getenv("FDM_ROUND_ROBIN");
      fdm_rr = (e && atoi(e) > 0) ? 1 : 0;
    }
    if (tdm_rr < 0) {
      const char *e = getenv("TDM_ROUND_ROBIN");
      tdm_rr = (e && atoi(e) > 0) ? 1 : 0;
    }

    /* Diagnostic: LCID-to-slice mapping dump (gated by TDM_DBG=1). */
    static int tdm_dbg = -1;
    if (tdm_dbg < 0) {
      const char *e = getenv("TDM_DBG");
      tdm_dbg = (e && atoi(e) > 0) ? 1 : 0;
    }
    if (tdm_dbg) {
      static uint64_t map_log_ctr = 0;
      if ((map_log_ctr++ % 4000) == 0) {
        UE_iterator(UE_info->connected_ue_list, UEmap) {
          NR_UE_sched_ctrl_t *scm = &UEmap->UE_sched_ctrl;
          int n_lc = seq_arr_size(&scm->lc_config);
          char buf[512]; int off = 0;
          for (int i = 0; i < n_lc && off < 480; i++) {
            const nr_lc_config_t *lc = seq_arr_at(&scm->lc_config, i);
            off += snprintf(buf+off, sizeof(buf)-off,
                            " lcid=%d sid=%d bytes=%u sd=0x%x",
                            lc->lcid, scm->dl_sl_info[lc->lcid].sid,
                            scm->rlc_status[lc->lcid].bytes_in_buffer,
                            lc->nssai.sd);
          }
          LOG_W(NR_MAC, "[TDM-MAP] rnti=0x%04x n_lc=%d:%s\n",
                UEmap->rnti, n_lc, buf);
        }
      }
    }

    UE_iterator(UE_info->connected_ue_list, UE2) {
      NR_UE_sched_ctrl_t *sc = &UE2->UE_sched_ctrl;

      if (fdm_rr || tdm_rr) {
        /* v8.4.0 credit-based weighted selection (restores v2.0.0 algorithm):
         * every active slice accumulates credit = max_ratio each slot;
         * highest-credit slice wins and is debited 100. Unlike bin-based
         * RR, a slice that's occasionally idle still accumulates credit
         * while other slices are picked, so its next active slot wins. */
        int n_active = sc->num_slice_d;
        int picked = 0;
        if (n_active == 1) {
          int sid = sc->avail_slice_list[0].sid;
          if (sid > 0 && sc->avail_slice_list[0].bytes > 0) picked = sid;
        } else if (n_active > 1) {
          int best_sid = -1;
          int32_t best_credit = INT32_MIN;
          for (int k = 0; k < n_active; k++) {
            int sid = sc->avail_slice_list[k].sid;
            if (sid <= 0 || sid > MAX_NUM_SLICE) continue;
            if (sc->avail_slice_list[k].bytes == 0) continue;
            int ratio = 100;
            if (mac->SL_info.list[sid]) ratio = mac->SL_info.list[sid]->spolicy.max_ratio;
            sc->dl_slice_credits[sid] += ratio;
            if (sc->dl_slice_credits[sid] > best_credit) {
              best_credit = sc->dl_slice_credits[sid];
              best_sid = sid;
            }
          }
          if (best_sid > 0) {
            picked = best_sid;
            sc->dl_slice_credits[best_sid] -= 100;
          }
        }
        sc->slice_for_this_sched = picked;
        memset(sc->slice_byte_budget, 0, sizeof(sc->slice_byte_budget));
        memset(sc->slice_bytes_used, 0, sizeof(sc->slice_bytes_used));
        if (tdm_rr && tdm_dbg) {
          static uint64_t tdm_log_ctr = 0;
          if ((tdm_log_ctr++ % 500) == 0 && n_active > 1) {
            LOG_W(NR_MAC, "[TDM] rnti=0x%04x fr=%d sl=%d n_active=%d picked=%d | sids=%d,%d,%d bytes=%u,%u,%u cred=%d,%d,%d\n",
                  UE2->rnti, pp_pdsch->frame, pp_pdsch->slot, n_active, picked,
                  n_active > 0 ? sc->avail_slice_list[0].sid : -1,
                  n_active > 1 ? sc->avail_slice_list[1].sid : -1,
                  n_active > 2 ? sc->avail_slice_list[2].sid : -1,
                  n_active > 0 ? sc->avail_slice_list[0].bytes : 0,
                  n_active > 1 ? sc->avail_slice_list[1].bytes : 0,
                  n_active > 2 ? sc->avail_slice_list[2].bytes : 0,
                  n_active > 0 && sc->avail_slice_list[0].sid > 0 ? sc->dl_slice_credits[sc->avail_slice_list[0].sid] : 0,
                  n_active > 1 && sc->avail_slice_list[1].sid > 0 ? sc->dl_slice_credits[sc->avail_slice_list[1].sid] : 0,
                  n_active > 2 && sc->avail_slice_list[2].sid > 0 ? sc->dl_slice_credits[sc->avail_slice_list[2].sid] : 0);
          }
        }
      } else {
        /* v5.0.0 byte-budget mode (default). */
        sc->slice_for_this_sched = -2;
        memset(sc->slice_byte_budget, 0, sizeof(sc->slice_byte_budget));
        memset(sc->slice_bytes_used, 0, sizeof(sc->slice_bytes_used));
      }
    }
  }

  /* proportional fair scheduling algorithm */
  pf_dl(mac, pp_pdsch, UE_info->connected_ue_list, max_sched_ues, num_beams, n_rb_sched);
}


/* ============================================================================
 * [19] [ADDED] [TYPE0-RANGE] diagnostic in prepare_pdsch_pdu()
 * ----------------------------------------------------------------------------
 * WHAT:    An env-gated log line (TYPE0_DBG=1) printing, for each transmission,
 *          which PRB sub-range each slice would be expected to occupy given the
 *          policy weights.
 * VANILLA: Did not exist; the surrounding frequency-allocation assignment is
 *          upstream code and unchanged (resourceAlloc stays 1 = "type 1", the
 *          contiguous start+length encoding).
 * WHY:     Evidence collection. The wire format never changed, so a slice's
 *          location cannot be read off the control message; it has to be
 *          inferred. Because the MAC PDU is assembled in ascending logical
 *          channel order and the physical layer maps bytes onto subcarriers in
 *          ascending PRB order, slice 1's bytes land on the lowest PRBs of the
 *          allocation. This log prints the EXPECTED split; block [28] prints
 *          the actual byte counts. Together they were used to argue the
 *          frequency-domain placement claim.
 * HONESTY NOTE: the label "TYPE0" is a misnomer — the allocation really is
 *          Type 1 and this line only reports an inference, it does not change
 *          any behaviour. It is off unless the env var is exported.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c:1779-1814
 * ========================================================================= */
  // Pdsch Allocation in frequency domain
  pdsch_pdu->resourceAlloc = 1;
  pdsch_pdu->rbStart = sched_pdsch->rbStart;
  pdsch_pdu->rbSize = sched_pdsch->rbSize;
  pdsch_pdu->VRBtoPRBMapping = 0; // non-interleaved

  /* v8.1.0 — Per-slice PRB region log (env TYPE0_DBG=1).
   * Wire format remains Type 1 (rbStart+rbSize → RIV). With MAC PDU assembled
   * in LCID-ascending order (post_process_dlsch_into() at ~line 2117) and
   * sequential RE mapping (PRB-ascending), slice 1's bytes physically land
   * on the lowest PRBs of [rbStart, rbStart+rbSize-1]. The actual bytes-per-
   * slice log is at the MAC-PDU assembly site as [TYPE0-PLACE]. This log
   * here ([TYPE0-RANGE]) shows the EXPECTED proportional split based on
   * policy ratios. */
  static int type0_dbg_range = -1;
  if (type0_dbg_range < 0) {
    const char *e = getenv("TYPE0_DBG");
    type0_dbg_range = (e && atoi(e) > 0) ? 1 : 0;
  }
  if (type0_dbg_range && mac->dl_num_slice > 1 && pdsch_pdu->rbSize > 0) {
    int sum_r = 0;
    for (int i = 1; i <= mac->dl_num_slice && mac->SL_info.list[i]; i++)
      sum_r += mac->SL_info.list[i]->spolicy.max_ratio;
    int prb_cursor = pdsch_pdu->rbStart;
    char buf[256];
    int off = snprintf(buf, sizeof(buf),
                       "[TYPE0-RANGE] rnti=0x%04x rbStart=%d rbSize=%d expected={",
                       pdsch_pdu->rnti, pdsch_pdu->rbStart, pdsch_pdu->rbSize);
    for (int i = 1; i <= mac->dl_num_slice && mac->SL_info.list[i]; i++) {
      int slice_rbs = sum_r > 0
                        ? (pdsch_pdu->rbSize * mac->SL_info.list[i]->spolicy.max_ratio) / sum_r
                        : 0;
      if (slice_rbs == 0) continue;
      int slice_end = prb_cursor + slice_rbs - 1;
      if (slice_end >= pdsch_pdu->rbStart + pdsch_pdu->rbSize)
        slice_end = pdsch_pdu->rbStart + pdsch_pdu->rbSize - 1;
      off += snprintf(buf + off, sizeof(buf) - off, " s%d=PRB%d-%d", i, prb_cursor, slice_end);
      prb_cursor = slice_end + 1;
    }
    snprintf(buf + off, sizeof(buf) - off, " }");
    LOG_W(NR_MAC, "%s\n", buf);
  }
  // Resource Allocation in time domain


/* ============================================================================
 * [20] [MODIFIED] post_process_dlsch() split into wrapper + _into()
 * ----------------------------------------------------------------------------
 * WHAT:    The old function keeps its name and signature but becomes a two-line
 *          wrapper. Its body moves to post_process_dlsch_into(), which takes
 *          two extra arguments: a `target` describing WHERE the output message
 *          buffers live, and `slice_id_override` describing WHICH slice this
 *          transmission is for.
 * VANILLA:
 *   vanilla:  void post_process_dlsch(gNB_MAC_INST *nr_mac, post_process_pdsch_t *pdsch, NR_UE_info_t *UE, NR_sched_pdsch_t *sched_pdsch)
 *             { int CC_id = 0; ... ~400 lines of body ... }
 *   ours:     the same signature, now forwarding to post_process_dlsch_into()
 *             with a TARGET_LIVE target and
 *             UE->UE_sched_ctrl.slice_for_this_sched as the override.
 * WHY:     Two independent reasons, only one of which still matters:
 *          (a) STILL MATTERS — it is how the slot's owning slice reaches the
 *              byte-pulling loop. Everything else in this file decides the
 *              slice; this argument delivers the decision.
 *          (b) DISABLED — the `target` indirection exists so the multi-PDSCH
 *              worker thread could run the same body writing into scratch
 *              buffers (TARGET_STAGED) rather than the live message
 *              (TARGET_LIVE). With the experiment off, only TARGET_LIVE with
 *              all-negative slot indices is ever used, which is byte-for-byte
 *              the original upstream behaviour.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c:1846-1877
 * ========================================================================= */
/* Thin wrapper preserving the legacy signature.
 * The renamed body is post_process_dlsch_into; LIVE target with
 * negative slot indices reproduces the original append-in-place behavior. */
void post_process_dlsch(gNB_MAC_INST *nr_mac, post_process_pdsch_t *pdsch, NR_UE_info_t *UE, NR_sched_pdsch_t *sched_pdsch)
{
  post_process_target_t target = {
    .kind        = TARGET_LIVE,
    .dl_req      = pdsch->dl_req,
    .tx_req      = pdsch->TX_req,
    .pdcch_slot  = -1,
    .pdsch_slot  = -1,
    .tx_slot     = -1,
    .pdu_index   = -1,
    .override_coreset      = NULL,
    .override_search_space = NULL,
    .override_sched_pdcch  = NULL,
    .override_cce_index    = -1,
  };
  post_process_dlsch_into(nr_mac, UE, sched_pdsch, pdsch, &target,
                          UE->UE_sched_ctrl.slice_for_this_sched);
}

/* Renamed body of the original post_process_dlsch.
 * Behavior identical when target->kind == TARGET_LIVE and slot indices
 * are negative (legacy append-in-place mode). The TARGET_STAGED branch
 * and slot-index overrides are introduced in Tasks B3, C1. */
void post_process_dlsch_into(gNB_MAC_INST *nr_mac,
                             NR_UE_info_t *UE,
                             NR_sched_pdsch_t *sched_pdsch,
                             post_process_pdsch_t *pdsch,
                             post_process_target_t *target,
                             int slice_id_override)
{
  int CC_id = 0;
  int module_id = nr_mac->Mod_id;
  frame_t frame = pdsch->frame;
  slot_t slot = pdsch->slot;
  /* ... unchanged: local aliases for scc / sched_ctrl / current_BWP / rnti ... */


/* ============================================================================
 * [21] [MODIFIED] HARQ bookkeeping guarded against the worker thread
 * ----------------------------------------------------------------------------
 * WHAT:    The retransmission ("HARQ") bookkeeping — moving a process id
 *          between the free / awaiting-feedback lists and bumping counters —
 *          is now skipped when the caller is the staged (worker-thread) path.
 * VANILLA: Both regions ran unconditionally:
 *   vanilla:  } else {
 *               if (sched_ctrl->harq_processes[current_harq_pid].round == 0)
 *                 remove_nr_list(&sched_ctrl->available_dl_harq, current_harq_pid);
 *               else
 *                 remove_nr_list(&sched_ctrl->retrans_dl_harq, current_harq_pid);
 *             }
 *             ...
 *             DevAssert(!harq->is_waiting);
 *             if (sched_pdsch->pucch_allocation < 0) { ... } else { ... }
 *             UE->mac_stats.dl.rounds[harq->round]++;
 *   ours:     the same code wrapped in `if (target->kind != TARGET_STAGED)`
 *             plus an empty TARGET_STAGED arm.
 * WHY:     ("HARQ" = the automatic-repeat protocol; the base station keeps a
 *          small pool of numbered processes, each holding one outstanding block
 *          until the phone acknowledges it.) Those lists are plain linked lists
 *          with no locking, so a second thread touching them concurrently would
 *          corrupt them. Relevant ONLY to the disabled multi-PDSCH experiment;
 *          with it off, target->kind is always TARGET_LIVE and this is exactly
 *          upstream's behaviour.
 * HONESTY NOTE: the chain reads
 *          `else if (kind == TARGET_STAGED) {} else if (kind != TARGET_STAGED)`
 *          — the second condition is necessarily true and is redundant.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c:1903-1941
 * ========================================================================= */
  } else if (target->kind == TARGET_STAGED) {
    /* TARGET_STAGED (worker thread): HARQ list manipulation is the main
     * thread's responsibility. The PID was pre-popped at submit time and
     * will be re-added to feedback_dl_harq in commit_staged_pdsch.  Do not
     * touch the lists here — the lists are not thread-safe. */
  } else if (target->kind != TARGET_STAGED) {
    /* PP selected a specific HARQ process. Check whether it will be a new
     * transmission or a retransmission, and remove from the corresponding
     * list. TARGET_STAGED (worker) skips this entirely — main pre-popped
     * the PID at submit time; touching the list here would race with main's
     * own list ops on P1's call. */
    if (sched_ctrl->harq_processes[current_harq_pid].round == 0)
      remove_nr_list(&sched_ctrl->available_dl_harq, current_harq_pid);
    else
      remove_nr_list(&sched_ctrl->retrans_dl_harq, current_harq_pid);
  }

  NR_tda_info_t *tda_info = &sched_pdsch->tda_info;
  NR_pdsch_dmrs_t *dmrs_parms = &sched_pdsch->dmrs_parms;
  NR_UE_harq_t *harq = &sched_ctrl->harq_processes[current_harq_pid];
  NR_sched_pucch_t *pucch = NULL;
  /* TARGET_STAGED skips HARQ list / harq->is_waiting / stats writes —
   * commit_staged_pdsch handles them on the main thread after join. */
  if (target->kind != TARGET_STAGED) {
    DevAssert(!harq->is_waiting);
    if (sched_pdsch->pucch_allocation < 0) {
      finish_nr_dl_harq(sched_ctrl, current_harq_pid);
    } else {
      pucch = &sched_ctrl->sched_pucch[sched_pdsch->pucch_allocation];
      add_tail_nr_list(&sched_ctrl->feedback_dl_harq, current_harq_pid);
      harq->feedback_frame = pucch->frame;
      harq->feedback_slot = pucch->ul_slot;
      harq->is_waiting = true;
    }
    UE->mac_stats.dl.rounds[harq->round]++;
  } else if (sched_pdsch->pucch_allocation >= 0) {
    /* Worker still needs the pucch pointer for downstream code. */
    pucch = &sched_ctrl->sched_pucch[sched_pdsch->pucch_allocation];
  }


/* ============================================================================
 * [22] [MODIFIED] "Effective" control-channel pointers
 * ----------------------------------------------------------------------------
 * WHAT:    Four locals (eff_coreset, eff_ss, eff_sched_pdcch, eff_cce_index)
 *          replace direct reads of sched_ctrl throughout the rest of the
 *          function. For the live path they are literally the sched_ctrl
 *          fields; for the staged path they come from a snapshot.
 * VANILLA:
 *   vanilla:  const int coresetid = sched_ctrl->coreset->controlResourceSetId;
 *             ... prepare_dci_pdu(pdcch_pdu, scc, sched_ctrl->search_space,
 *                                 sched_ctrl->coreset, ..., sched_ctrl->cce_index, ...)
 *   ours:     const int coresetid = eff_coreset->controlResourceSetId;
 *             ... prepare_dci_pdu(pdcch_pdu, scc, eff_ss, eff_coreset,
 *                                 ..., eff_cce_index, ...)
 * WHY:     Purely infrastructure for the disabled experiment: a worker thread
 *          may not read sched_ctrl while the main thread mutates it, so its
 *          control-channel parameters are copied up front. With the experiment
 *          off the ternaries always take the sched_ctrl branch — no behavioural
 *          change from upstream. Downstream of this point roughly a dozen
 *          call sites mechanically substitute eff_* for sched_ctrl->*; they are
 *          not listed individually.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c:1967-1984
 * ========================================================================= */
  /* TARGET_STAGED uses snapshot pointers from the job (override_*).
   * TARGET_LIVE reads sched_ctrl directly. Capture into local pointers so
   * the rest of the function uses the right source consistently. */
  NR_ControlResourceSet_t *eff_coreset =
      (target->kind == TARGET_STAGED && target->override_coreset)
          ? target->override_coreset : sched_ctrl->coreset;
  NR_SearchSpace_t        *eff_ss =
      (target->kind == TARGET_STAGED && target->override_search_space)
          ? target->override_search_space : sched_ctrl->search_space;
  NR_sched_pdcch_t        *eff_sched_pdcch =
      (target->kind == TARGET_STAGED && target->override_sched_pdcch)
          ? (NR_sched_pdcch_t *)target->override_sched_pdcch : &sched_ctrl->sched_pdcch;
  int                      eff_cce_index =
      (target->kind == TARGET_STAGED && target->override_cce_index >= 0)
          ? target->override_cce_index : sched_ctrl->cce_index;

  const int bwp_id = current_BWP->bwp_id;
  const int coresetid = eff_coreset->controlResourceSetId;

  /* ... unchanged in substance: PDCCH and PDSCH message-slot acquisition, now
   *     wrapped in staged / pre-reserved / append branches (multi-PDSCH
   *     scaffolding; the append branch is upstream's original code) ...     */


/* ============================================================================
 * [23] [MODIFIED] PDU index may come from a pre-reservation
 * ----------------------------------------------------------------------------
 * WHAT:    The per-slot sequence number that ties a control message to its data
 *          block can now be supplied by the caller instead of drawn from the
 *          shared counter.
 * VANILLA:
 *   vanilla:  const int pduindex = nr_mac->pdu_index[CC_id]++;
 *   ours:     const int pduindex = (target->pdu_index >= 0)
 *                                    ? target->pdu_index
 *                                    : nr_mac->pdu_index[CC_id]++;
 * WHY:     Again multi-PDSCH-only: the worker thread must not increment a
 *          counter the main thread also increments, so the main thread reserves
 *          an index up front and passes it in. target->pdu_index is -1 on every
 *          live call, so upstream behaviour is preserved.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c:2035-2040
 * ========================================================================= */
  /* SCF222: PDU index incremented for each PDSCH PDU sent in TX control
   * message. This is used to associate control information to data and is
   * reset every slot. */
  const int pduindex = (target->pdu_index >= 0)
                         ? target->pdu_index
                         : nr_mac->pdu_index[CC_id]++;


/* ============================================================================
 * [24] [MODIFIED] Frequency-allocation type assertion relaxed
 * ----------------------------------------------------------------------------
 * WHAT:    The hard assertion that the cell must use "resource allocation
 *          type 1" now also accepts type 0 and dynamicSwitch.
 * VANILLA:
 *   vanilla:  AssertFatal(pdsch_Config == NULL
 *                         || pdsch_Config->resourceAllocation == NR_PDSCH_Config__resourceAllocation_resourceAllocationType1,
 *                         "Only frequency resource allocation type 1 is currently supported\n");
 *   ours:     the three-way test below.
 * WHY:     Type 1 describes an allocation as one contiguous run of PRBs
 *          (start + length). Type 0 describes it as a BITMAP of PRB groups, so
 *          it can express "this user gets these scattered chunks" — which is
 *          what a per-slice frequency split would want. The assertion was
 *          loosened to allow experimenting with type 0.
 * HONESTY NOTE: nothing in the fork ever emits type 0 — prepare_pdsch_pdu()
 *          still hard-codes `pdsch_pdu->resourceAlloc = 1` (see block [19]).
 *          So this relaxation is currently only a permission, not a feature;
 *          it lets a type-0-configured cell start rather than abort, and the
 *          transmission would still be built as type 1.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c:2095-2102
 * ========================================================================= */
  NR_PDSCH_Config_t *pdsch_Config = current_BWP->pdsch_Config;
  /* v8.1.0: accept Type 1, Type 0, OR dynamicSwitch. The actual allocation
   * type emitted per-PDSCH is in pdsch_pdu->resourceAlloc (0=Type0, 1=Type1).
   * The DCI freq_domain_assignment encoding branches on that field. */
  AssertFatal(pdsch_Config == NULL
              || pdsch_Config->resourceAllocation == NR_PDSCH_Config__resourceAllocation_resourceAllocationType1
              || pdsch_Config->resourceAllocation == NR_PDSCH_Config__resourceAllocation_resourceAllocationType0
              || pdsch_Config->resourceAllocation == NR_PDSCH_Config__resourceAllocation_dynamicSwitch,
              "Unknown resourceAllocation type %ld\n", pdsch_Config ? pdsch_Config->resourceAllocation : -1);


/* ============================================================================
 * [25] [ADDED] *** HARD SLICE ENFORCEMENT — THE HEART OF THE FORK ***
 * ----------------------------------------------------------------------------
 * WHAT:    Inside the loop that walks the user's logical channels pulling bytes
 *          out of their transmit queues to fill the transport block, a filter
 *          decides whether this channel may contribute at all:
 *
 *            Mode 1 (slice_id_override > 0 — a slice OWNS this slot):
 *                if the channel belongs to a different slice, `continue` —
 *                skip it entirely. Its bytes are NOT transmitted this slot even
 *                if the block ends up half empty and padded.
 *
 *            Mode 2 (slice_id_override == -2 — byte-budget mode):
 *                if this slice has already used up its byte budget for this
 *                block, `continue`. Otherwise it may contribute, up to the
 *                remaining budget (see block [26]).
 *
 * VANILLA: No filter of any kind. Upstream's loop is:
 *            for each logical channel:
 *              if (rlc_status[lcid].bytes_in_buffer == 0) continue;
 *              while (room left) { pull bytes; append subheader; }
 *          i.e. every channel with data contributes, greedily, in LCID order,
 *          until the block is full. The first channel in the list can consume
 *          the entire block.
 *
 * WHY THIS IS THE CRITICAL CHANGE:
 *          Everything upstream of here — the credit round robin, the PRB
 *          pinning, the byte budgets — only computes an INTENTION. This loop is
 *          where bytes actually leave the base station. Without this filter a
 *          slot "owned" by slice 3 would still be filled by whichever slice
 *          happened to have the lowest logical channel id, and the measured
 *          split would be whatever the RLC queues dictated, not 60/30/10.
 *
 *          It is also what makes the isolation "hard" rather than "soft": a
 *          soft scheme lets a starved slice borrow idle capacity within the
 *          same slot; here the block is padded with zeroes instead. That costs
 *          some efficiency in exchange for a guarantee that a misbehaving or
 *          bursty slice provably cannot steal another slice's airtime. The
 *          work-conserving part happens one level up, in the choice of slot
 *          owner: an idle slice is never selected, so its share is redistributed
 *          in whole slots rather than in leftover bytes.
 *
 * WHO IS EXEMPT (deliberately):
 *          - lcid < 4 (signalling: RRC messages, bearer setup) — the whole
 *            filter is inside `if (... && lcid >= 4 && lcid_sid > 0)`.
 *            Blocking signalling would break connection setup.
 *          - Any data channel whose S-NSSAI matched no configured slice, since
 *            it carries lcid_sid == 0. Such a bearer bypasses slicing entirely.
 *          - Everything, when only one slice is configured (dl_num_slice <= 1).
 *
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c:2186-2214
 *          (inside the "initial transmission" arm of post_process_dlsch_into)
 * ========================================================================= */
    /* v8.1.0: per-slice byte tally for this PDSCH (used for [TYPE0] log
     * showing actual slice→PRB placement after MAC PDU is assembled). */
    int slot_slice_bytes[MAX_NUM_SLICE + 1] = {0};
    if (sched_ctrl->num_total_bytes > 0) {
      /* loop over all activated logical channels */
      for (int i = 0; i < seq_arr_size(&sched_ctrl->lc_config); ++i) {
        const nr_lc_config_t *c = seq_arr_at(&sched_ctrl->lc_config, i);
        const int lcid = c->lcid;

        if (sched_ctrl->rlc_status[lcid].bytes_in_buffer == 0)
          continue; // no data for this LC

        // === SLICE ENFORCEMENT (supports both byte-budget and per-slice modes) ===
        int16_t lcid_sid = (lcid >= 4) ? sched_ctrl->dl_sl_info[lcid].sid : 0;
        if (nr_mac->dl_num_slice > 1 && lcid >= 4 && lcid_sid > 0) {
          // Mode 1: Per-slice filter (multi-PDSCH: each PDSCH carries one slice)
          if (slice_id_override > 0 && lcid_sid != slice_id_override)
            continue;
          // Mode 2: Byte-budget (single-PDSCH: all slices, proportional caps)
          if (slice_id_override == -2 && lcid_sid <= MAX_NUM_SLICE) {
            if (sched_ctrl->slice_bytes_used[lcid_sid] >= sched_ctrl->slice_byte_budget[lcid_sid]) {
              LOG_D(NR_MAC, "[UE %04x] Slice %d budget exhausted (%u/%u), skipping LCID %d\n",
                    rnti, lcid_sid, sched_ctrl->slice_bytes_used[lcid_sid],
                    sched_ctrl->slice_byte_budget[lcid_sid], lcid);
              continue;
            }
          }
        }
        // === END SLICE ENFORCEMENT ===


/* ============================================================================
 * [26] [MODIFIED] Clamp the RLC request to the slice's remaining budget
 * ----------------------------------------------------------------------------
 * WHAT:    `ndata` is how many bytes the MAC asks the RLC layer for on this
 *          iteration. It is now additionally clamped to the slice's unused byte
 *          budget, and the loop breaks when nothing is left.
 * VANILLA:
 *   vanilla:  const rlc_buffer_occupancy_t ndata = min(sched_ctrl->rlc_status[lcid].bytes_in_buffer,
 *                                                      bufEnd-buf-sizeof(NR_MAC_SUBHEADER_LONG));
 *   ours:     rlc_buffer_occupancy_t ndata = min(...);   -- const dropped
 *             + the clamp block below
 * WHY:     Block [25]'s check happens once per logical channel, before any
 *          bytes are fetched; this clamp enforces the budget WITHIN the fetch
 *          loop, so a single large RLC segment cannot overshoot the budget by
 *          up to one segment. `const` had to be dropped so the variable could
 *          be reduced. Byte-budget mode only (`slice_id_override == -2`);
 *          in slot-owner mode the owner is entitled to the whole block.
 *          The subtraction cannot underflow: block [25] guarantees
 *          used < budget on entry, and the tally in block [27] breaks out as
 *          soon as used >= budget.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c:2222-2234
 * ========================================================================= */
          /* limit requested number of bytes to what preprocessor specified, or
           * such that TBS is full */
          rlc_buffer_occupancy_t ndata = min(sched_ctrl->rlc_status[lcid].bytes_in_buffer,
                                                   bufEnd-buf-sizeof(NR_MAC_SUBHEADER_LONG));
          // Cap ndata to remaining slice byte budget
          if (nr_mac->dl_num_slice > 1 && slice_id_override == -2
              && lcid >= 4 && lcid_sid > 0 && lcid_sid <= MAX_NUM_SLICE) {
            uint32_t remaining = sched_ctrl->slice_byte_budget[lcid_sid] - sched_ctrl->slice_bytes_used[lcid_sid];
            if ((uint32_t)ndata > remaining)
              ndata = remaining;
            if (ndata == 0)
              break;
          }
          tbs_size_t len = nr_mac_rlc_data_req(module_id,
                                               rnti,
                                               true,
                                               lcid,
                                               ndata,
                                               (char *)buf+sizeof(NR_MAC_SUBHEADER_LONG));


/* ============================================================================
 * [27] [ADDED] Per-slice byte accounting after each successful fetch
 * ----------------------------------------------------------------------------
 * WHAT:    Adds the bytes just written to two counters: the persistent
 *          slice_bytes_used[] (the budget ledger, reset each slot by block
 *          [18]) and the local slot_slice_bytes[] (used only by the diagnostic
 *          in block [28]); then breaks out of the fetch loop when this slice's
 *          budget is spent.
 * VANILLA: Did not exist — upstream only accumulates dlsch_total_bytes and a
 *          per-logical-channel counter, with no slice dimension.
 * WHY:     Closes the feedback loop that makes block [25]'s Mode 2 test and
 *          block [26]'s clamp meaningful. Without it the budget would never be
 *          consumed and every slice would appear to have unlimited allowance.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c:2264-2271
 * ========================================================================= */
          buf += len+sizeof(NR_MAC_SUBHEADER_LONG);
          dlsch_total_bytes += len;
          lcid_bytes += len;
          sdus += 1;
          // Track per-slice bytes used for budget enforcement
          if (nr_mac->dl_num_slice > 1 && slice_id_override == -2
              && lcid >= 4 && lcid_sid > 0 && lcid_sid <= MAX_NUM_SLICE) {
            sched_ctrl->slice_bytes_used[lcid_sid] += len;
            slot_slice_bytes[lcid_sid] += len;
            if (sched_ctrl->slice_bytes_used[lcid_sid] >= sched_ctrl->slice_byte_budget[lcid_sid])
              break;  // budget exhausted for this slice's LCID
          }
        }

        UE->mac_stats.dl.lc_bytes[lcid] += lcid_bytes;
      }


/* ============================================================================
 * [28] [ADDED] [TYPE0-PLACE] diagnostic — measured bytes per slice
 * ----------------------------------------------------------------------------
 * WHAT:    Env-gated (TYPE0_DBG=1) log printing, for the block just assembled,
 *          how many bytes each slice actually contributed and — by pro-rating
 *          those byte counts over the allocation — which PRBs they land on.
 * VANILLA: Did not exist.
 * WHY:     The measurement counterpart of block [19]: [TYPE0-RANGE] prints what
 *          the policy predicts, [TYPE0-PLACE] prints what was really packed.
 *          Comparing the two in the gNB log is how the frequency-placement
 *          claim was checked without a spectrum analyser.
 * HONESTY NOTE: the PRB ranges printed are INFERRED, not read back from the
 *          physical layer. The inference relies on the MAC PDU being built in
 *          ascending logical channel order and the physical layer mapping bytes
 *          to PRBs in ascending order — both true here, but neither guaranteed
 *          by the standard. slot_slice_bytes[] is only populated in byte-budget
 *          mode (block [27] is gated on slice_id_override == -2), so in TDM
 *          mode this log prints nothing.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c:2277-2310
 * ========================================================================= */
      /* v8.1.0 [TYPE0-PLACE] log: shows per-slice bytes-in-this-slot and the
       * PRB region those bytes physically occupy. With MAC PDU built in LCID
       * order (above) and sequential RE mapping (PRB-ascending), slice X's
       * bytes land on the X-th PRB region of [rbStart, rbStart+rbSize-1].
       * Gated by env TYPE0_DBG=1. */
      static int type0_dbg_place = -1;
      if (type0_dbg_place < 0) {
        const char *e = getenv("TYPE0_DBG");
        type0_dbg_place = (e && atoi(e) > 0) ? 1 : 0;
      }
      if (type0_dbg_place && nr_mac->dl_num_slice > 1) {
        int total_slice_bytes = 0;
        for (int s = 1; s <= nr_mac->dl_num_slice && s <= MAX_NUM_SLICE; s++)
          total_slice_bytes += slot_slice_bytes[s];
        if (total_slice_bytes > 0) {
          char pbuf[256];
          int poff = snprintf(pbuf, sizeof(pbuf), "[TYPE0-PLACE] rnti=0x%04x rbStart=%d rbSize=%d total=%d {",
                              rnti, sched_pdsch->rbStart, sched_pdsch->rbSize, total_slice_bytes);
          int prb_cur = sched_pdsch->rbStart;
          for (int s = 1; s <= nr_mac->dl_num_slice && s <= MAX_NUM_SLICE; s++) {
            if (slot_slice_bytes[s] == 0) continue;
            int slice_rbs = (sched_pdsch->rbSize * slot_slice_bytes[s]) / total_slice_bytes;
            if (slice_rbs == 0) slice_rbs = 1;
            int prb_end = prb_cur + slice_rbs - 1;
            if (prb_end >= sched_pdsch->rbStart + sched_pdsch->rbSize)
              prb_end = sched_pdsch->rbStart + sched_pdsch->rbSize - 1;
            poff += snprintf(pbuf + poff, sizeof(pbuf) - poff, " s%d=%dB→PRB%d-%d",
                             s, slot_slice_bytes[s], prb_cur, prb_end);
            prb_cur = prb_end + 1;
          }
          snprintf(pbuf + poff, sizeof(pbuf) - poff, " }");
          LOG_W(NR_MAC, "%s\n", pbuf);
        }
      }
    } else if (get_softmodem_params()->phy_test || get_softmodem_params()->do_ra) {
      /* ... unchanged: phy-test random-fill path ... */


/* ============================================================================
 * [29] [ADDED] Clear the pending slice hint once it has been transmitted
 * ----------------------------------------------------------------------------
 * WHAT:    After the block has been assembled, the "slice hint queued" flag is
 *          reset to -1, mirroring how the timing-advance flag is cleared a few
 *          lines above.
 * VANILLA: Did not exist (the surrounding timing-advance reset is upstream).
 * WHY:     Without this the hint would be re-sent in every single downlink
 *          block forever: block [5] would keep forcing transmissions, block [4]
 *          would keep writing the control element, and block [14] would keep
 *          reserving 4 bytes. Clearing it here makes the hint one-shot, emitted
 *          when the uplink scheduler asks for it and not again.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c:2376-2380
 * ========================================================================= */
    // UL slice hint CE sent, clear pending flag
    if (sched_ctrl->ul_slice_hint_pending >= 0) {
      LOG_D(NR_MAC, "%d.%2d UE %04x slice hint CE sent (slice=%d)\n", frame, slot, UE->rnti, sched_ctrl->ul_slice_hint_pending);
      sched_ctrl->ul_slice_hint_pending = -1;
    }


/* ============================================================================
 * [30] [MODIFIED] Transmit-request slot selection
 * ----------------------------------------------------------------------------
 * WHAT:    Where the finished block is handed to the physical layer, the output
 *          slot can now be a staging buffer or a pre-reserved index instead of
 *          "append to the end".
 * VANILLA:
 *   vanilla:  const int ntx_req = pdsch->TX_req->Number_of_PDUs;
 *             nfapi_nr_pdu_t *tx_req = &pdsch->TX_req->pdu_list[ntx_req];
 *             ... fill ...
 *             pdsch->TX_req->Number_of_PDUs++;
 *             pdsch->TX_req->SFN = frame;
 *             pdsch->TX_req->Slot = slot;
 *   ours:     three-way selection below; the counter increment moved next to
 *             the append case, and the frame/slot stamp is now guarded by
 *             `if (target->kind == TARGET_LIVE)`.
 * WHY:     Multi-PDSCH scaffolding again (a worker thread must not append to a
 *          shared list). On the live path with tx_slot == -1 this is the same
 *          sequence of operations as upstream.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c:2387-2405
 * ========================================================================= */
  nfapi_nr_pdu_t *tx_req;
  if (target->kind == TARGET_STAGED) {
    tx_req = target->out_tx;
  } else if (target->tx_slot >= 0) {
    tx_req = &target->tx_req->pdu_list[target->tx_slot];
  } else {
    tx_req = &pdsch->TX_req->pdu_list[pdsch->TX_req->Number_of_PDUs];
    pdsch->TX_req->Number_of_PDUs++;
  }
  tx_req->PDU_index  = pduindex;
  tx_req->num_TLV = 1;
  tx_req->TLVs[0].length = TBS;
  tx_req->PDU_length = compute_PDU_length(tx_req->num_TLV, tx_req->TLVs[0].length);
  memcpy(tx_req->TLVs[0].value.direct, harq->transportBlock.buf, TBS);
  if (target->kind == TARGET_LIVE) {
    pdsch->TX_req->SFN = frame;
    pdsch->TX_req->Slot = slot;
  }
}


/* ============================================================================
 * [31] [DISABLED - failed experiment] commit_staged_pdsch / rollback_multi_pdsch
 * ----------------------------------------------------------------------------
 * WHAT:    Two helpers that finish or undo a second, worker-computed data block:
 *          commit copies the staged control/data/transmit messages into the
 *          pre-reserved live slots and registers its retransmission process;
 *          rollback gives back the reserved slots and the unused process id.
 * VANILLA: Did not exist.
 * STATUS:  Reachable only from the gate in block [16], which is disabled by
 *          default. Bodies elided; they are shown in full in
 *          ran/vs-vanilla/gNB_scheduler_dlsch.c.patch. Note the in-code comment
 *          "Neither function has a caller yet" is stale — block [16] does call
 *          them.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c:2407-2481
 * ========================================================================= */
static void commit_staged_pdsch(post_process_pdsch_t *pp,
                                multi_pdsch_job_t    *job,
                                NR_UE_sched_ctrl_t   *sched_ctrl,
                                gNB_MAC_INST         *mac)
{
  /* ... elided: copy staged PDCCH/PDSCH/TX PDUs into reserved slots, install
   *     the second CORESET's PDCCH pointer, register HARQ feedback, stats ... */
}

static void rollback_multi_pdsch(post_process_pdsch_t *pp,
                                 multi_pdsch_job_t    *job,
                                 NR_UE_sched_ctrl_t   *sched_ctrl,
                                 gNB_MAC_INST         *mac,
                                 int                   CC_id)
{
  /* ... elided: decrement the reserved FAPI counters, push the unused HARQ
   *     PID back to the available list, clear the PDCCH cache slot ...      */
}


/* ============================================================================
 * [32] [ADDED] Version banner and multi-PDSCH statistics in nr_schedule_ue_spec
 * ----------------------------------------------------------------------------
 * WHAT:    On the first downlink slot after start-up, log the slicing scheduler
 *          version and whether the multi-PDSCH experiment is enabled; and, if
 *          it is enabled, print its counters roughly once a second.
 * VANILLA: Did not exist; upstream goes straight from the "is this a downlink
 *          slot?" test to the bandwidth statistics.
 * WHY:     The banner makes every captured gNB log self-identifying — the
 *          scheduler version that produced a result set can be read off the log
 *          rather than inferred from a build date. Deliberately logged at
 *          warning level so it survives the default log filter. The statistics
 *          block is inert in every non-experimental configuration.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c:2499-2521
 * ========================================================================= */
void nr_schedule_ue_spec(module_id_t module_id,
                         frame_t frame,
                         slot_t slot,
                         nfapi_nr_dl_tti_request_t *DL_req,
                         nfapi_nr_tx_data_request_t *TX_req)
{
  gNB_MAC_INST *gNB_mac = RC.nrmac[module_id];
  int CC_id = 0;

  /* already mutex protected: held in gNB_dlsch_ulsch_scheduler() */
  AssertFatal(pthread_mutex_trylock(&gNB_mac->sched_lock) == EBUSY,
              "this function should be called with the scheduler mutex locked\n");

  if (!is_dl_slot(slot, &gNB_mac->frame_structure))
    return;


  /* Log slicing version once on first DL slot */
  static int slicing_version_logged = 0;
  if (!slicing_version_logged) {
    LOG_W(NR_MAC, "[SLICING] Scheduler version: %s (multi_pdsch=%s)\n",
          SLICING_VERSION,
          gNB_mac->multi_pdsch_enable ? "ENABLED" : "disabled (byte-budget)");
    slicing_version_logged = 1;
  }

  /* Periodic multi-PDSCH stats summary (every 100 frames ~ 1s). */
  if (gNB_mac->multi_pdsch_enable && (frame % 100 == 0)) {
    static frame_t last_stats_frame = (frame_t)-1;
    if (frame != last_stats_frame) {
      last_stats_frame = frame;
      LOG_I(NR_MAC, "[Multi-PDSCH stats] submitted=%lu committed=%lu timeout=%lu rlc_empty=%lu busy_skip=%lu\n",
            (unsigned long)gNB_mac->multi_pdsch_stats.submitted,
            (unsigned long)gNB_mac->multi_pdsch_stats.committed,
            (unsigned long)gNB_mac->multi_pdsch_stats.timeout,
            (unsigned long)gNB_mac->multi_pdsch_stats.rlc_empty,
            (unsigned long)gNB_mac->multi_pdsch_stats.busy_skip);
    }
  }

  /* ... unchanged: bandwidth statistics, then call the preprocessor ... */
}


/* ############################################################################
 * END OF ANNOTATED REGIONS
 *
 * READING PATH FOR A REVIEWER IN A HURRY
 * --------------------------------------
 *   [7]  where the 60/30/10 numbers enter the system   (JSON policy)
 *   [8]  how a byte is labelled with a slice           (LCID -> slice id)
 *   [9]  which slices are eligible this slot           (queue depths)
 *   [18] who wins the slot                             (credit round robin)
 *   [25] why the loser's bytes cannot sneak out        (hard filter)
 *
 * Those five blocks are the whole downlink mechanism. Blocks [12], [13], [15]
 * are the two alternative modes (frequency pinning, byte budgets); [4], [5],
 * [14], [29] are the uplink slice-hint side channel; [16], [20]-[23], [30],
 * [31] are scaffolding for the disabled multi-PDSCH experiment; [6], [10] are
 * dead code; [11] is a comment that contradicts its own function; [19], [28],
 * [32] are logging.
 *
 * NOT SHOWN HERE (lives in other files, same fork):
 *   - slice list construction and the SliceConf .conf option: openair2/GNB_APP/gnb_config.c
 *   - uplink counterpart, including where ul_slice_hint_pending is raised:
 *     openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_ulsch.c
 *   - slice data structures (NR_slice_info_t, avail_slice_list, dl_slice_credits,
 *     slice_byte_budget): openair2/LAYER2/NR_MAC_gNB/nr_mac_gNB.h
 *   - the custom MAC control element layout and LCID codepoint:
 *     openair2/LAYER2/NR_MAC_COMMON/nr_mac.h
 *   - UE-side handling of the slice hint: openair2/LAYER2/NR_MAC_UE/nr_ue_procedures.c
 * ######################################################################### */
