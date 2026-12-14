/* ============================================================================
 * ANNOTATED SOURCE:  openair2/LAYER2/NR_MAC_gNB/nr_mac_gNB.h
 * ----------------------------------------------------------------------------
 * This is a reading aid, not a compilable file. Every code fragment below is
 * copied verbatim from the fork; the surrounding /* ... *\/ commentary is new.
 *
 *   FORK    : /home/workstation/Documents/RAN_Research/oai-slicing/ran/as-built/
 *             openairinterface5g   (gNB scheduler v8.5.0)
 *   VANILLA : /home/workstation/Documents/RAN_Research/vanilla-oai-baseline
 *             (upstream OAI 2.4.0, commit 5a339d66)
 *
 * ----------------------------------------------------------------------------
 * WHAT THIS FILE IS IN OAI
 * ----------------------------------------------------------------------------
 * This is *the* header for the gNB MAC layer. In a 5G base station ("gNB") the
 * MAC layer is the scheduler: every 0.5 ms or 1 ms "slot" it decides which
 * connected handset ("UE") gets to transmit or receive, on which slice of radio
 * spectrum, and how much data it may move. nr_mac_gNB.h declares the state that
 * decision uses. Three structs matter for this document:
 *
 *   gNB_MAC_INST         - one per cell: global scheduler state and config.
 *   NR_UE_info_t         - one per connected handset.
 *   NR_UE_sched_ctrl_t   - the per-handset scheduling scratchpad, rebuilt or
 *                          updated every slot. It lives inside NR_UE_info_t.
 *
 * Vocabulary used throughout (no 5G background assumed):
 *
 *   UE      "User Equipment" - a handset/modem attached to this base station.
 *   DL / UL Downlink (gNB -> UE) and Uplink (UE -> gNB).
 *   PRB     "Physical Resource Block" - the unit of radio spectrum the
 *           scheduler hands out, 12 subcarriers wide. A 40 MHz cell has
 *           roughly 106 of them per slot. Think "a column of bandwidth".
 *   slot    the scheduling tick (0.5 ms at the numerology used here).
 *   TBS     "Transport Block Size" - how many bytes fit in one UE's
 *           transmission this slot, given its PRBs and radio quality.
 *   LCID    "Logical Channel ID" - a per-UE data stream ID (0..31). LCIDs 1-3
 *           carry signalling (SRB, control messages); LCID >= 4 carry user
 *           traffic (DRB). One LCID == one bearer == belongs to one slice.
 *   S-NSSAI the 3GPP name for a slice identity, a pair (SST, SD). SST is a
 *           1-byte "slice service type", SD a 3-byte "slice differentiator".
 *           This is what the core network stamps on a bearer; the gNB has to
 *           match it to a locally configured slice.
 *   MAC CE  "MAC Control Element" - a tiny control field the gNB can staple
 *           onto a downlink transmission to signal something to the UE.
 *
 * ----------------------------------------------------------------------------
 * WHAT THE FORK CHANGED IN THIS FILE, OVERALL
 * ----------------------------------------------------------------------------
 * Vanilla OAI has no concept of a network slice in the MAC scheduler at all.
 * Bearers are scheduled per-UE by a proportional-fair algorithm; two flows
 * belonging to two different "virtual networks" inside the same UE are
 * indistinguishable to it.
 *
 * The fork adds the DATA MODEL that makes slices visible to the scheduler:
 *
 *   1. A global, configured slice table (gNB_MAC_INST.SL_info) mapping each
 *      configured S-NSSAI to a slice ID and a capacity ratio (the 60/30/10
 *      policy).
 *   2. A per-UE map from LCID -> slice ID, so the scheduler can tell which
 *      slice each byte in the queue belongs to.
 *   3. Per-UE, per-slot working state for two different enforcement
 *      strategies that were both built and both kept:
 *        - TDM credit mode: pick ONE slice per slot per UE, weighted by the
 *          slice's ratio (dl_slice_credits, slice_for_this_sched).
 *        - byte-budget mode (the default): serve ALL slices in the same slot
 *          but cap each one's share of the transport block
 *          (slice_byte_budget / slice_bytes_used).
 *   4. Uplink slicing state, which is harder: the gNB grants airtime but the
 *      *UE* chooses what to put in it, so the gNB tracks which uplink LCIDs
 *      are alive and pushes a slice hint down to the UE via a custom MAC CE
 *      (ul_lcid_active, ul_slice_hint_pending, ul_hard_iso_active).
 *
 * ----------------------------------------------------------------------------
 * CHANGE SUMMARY
 * ----------------------------------------------------------------------------
 *   [ADDED]     18 annotated regions, 100 inserted lines
 *               (the compiler-visible diff is 8 contiguous hunks; the largest,
 *                the 26-line insertion into NR_UE_sched_ctrl_t, is annotated
 *                here as 5 separate blocks because it holds 5 unrelated
 *                mechanisms)
 *   [MODIFIED]   0 regions
 *
 * The fork does not alter a single existing line of this header. Every change
 * is an insertion: 5 new struct types, 1 new macro, 1 new #define, and new
 * fields appended to 3 existing structs. That is deliberate - it keeps the
 * vanilla ABI/field order intact for the untouched parts of the MAC.
 *
 * 3 of the 18 [ADDED] regions belong to an abandoned "multi-PDSCH" experiment
 * and are marked [DISABLED - failed experiment]. They are shown only because
 * they are physically interleaved with the slicing fields; they are off unless
 * an environment variable turns them on, and nothing in the slicing path needs
 * them.
 *
 * ----------------------------------------------------------------------------
 * DEAD / MISLEADING DECLARATIONS FOUND (detail in each block)
 * ----------------------------------------------------------------------------
 *   nr_slice_stats_t (whole type) and NR_mac_dir_stats_t.slice[] - never
 *     read or written anywhere in the tree.
 *   NR_mac_dir_stats_t.num_sched_slots  - never read or written.
 *   NR_UE_info_t.dl_thr_ue_slice[]      - never read or written.
 *   gNB_MAC_INST.max_prbs_allocable_dl  - never read or written; its comment
 *     claims O-RAN control that does not exist.
 *   NR_UE_sched_ctrl_t.alreadySched     - written (always false), never read.
 *   NR_UE_sched_ctrl_t.ul_slice_hint_slot - written once as 0, never read;
 *     its header comment contradicts the code comment at the write site.
 *   NR_Slices_t.mutex - initialised once, never locked. The slice list is in
 *     practice protected by the pre-existing gNB_MAC_INST.sched_lock.
 *   nr_macrlc_slice_info_t.nssai - written into dl_sl_info[] and never read;
 *     never touched at all in avail_slice_list[].
 *   NR_slice_prb_policy_t.dedicated_ratio and .min_ratio - parsed from the
 *     config file and sanity-checked, but no scheduling decision reads them.
 *     Only max_ratio is real.
 *   NR_Slices_t.list[] is one element too small for MAX_NUM_SLICE slices -
 *     see the NULL-termination note in that block.
 * ========================================================================= */


/* ============================================================================
 * [ADDED] MAX_NUM_SLICE - upper bound on configured slices
 * ----------------------------------------------------------------------------
 * WHAT:    A compile-time ceiling of 8 slices. Every slice-indexed array in the
 *          fork is sized MAX_NUM_SLICE + 1, because slice IDs are 1-based and
 *          index 0 is reserved for the implicit "default slice".
 * VANILLA: Did not exist - upstream has no slice concept in the MAC.
 * WHY:     The scheduler runs inside a hard real-time slot budget, so all
 *          slice state is fixed-size arrays indexed by slice ID rather than
 *          heap lists. This constant is that bound.
 *
 *          Slice ID 0 is special: it is the fallback slice used for signalling
 *          bearers (SRB, LCID 1-3) and for any UE/bearer whose S-NSSAI does not
 *          match a configured slice. Its policy is hard-coded to max_ratio=100,
 *          i.e. "unlimited", so control traffic is never starved by a slice cap.
 *
 *          CAVEAT: despite the name, only 7 *data* slices can safely be
 *          configured. The slice table is declared as list[MAX_NUM_SLICE + 1]
 *          (9 pointers, valid indices 0..8) but the initialisation code writes
 *          the NULL terminator at list[num_configured_slices + 1]. With 8
 *          configured slices that is list[9] - one past the end. The 60/30/10
 *          experiments use 3 slices, so this has never been hit.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/nr_mac_gNB.h:101
 * ========================================================================= */

/* Defs */
#define MAX_NUM_BWP 5
#define MAX_NUM_CORESET 12
/*!\brief Maximum number of random access process */
#define NR_NB_RA_PROC_MAX 4
#define MAX_NUM_OF_SSB 64
#define MAX_NUM_NR_PRACH_PREAMBLES 64
#define MAX_NUM_SLICE 8  // Maximum number of slices for network slicing

/* ... unchanged ... */


/* ============================================================================
 * [ADDED] NR_slice_prb_policy_t - the capacity policy of one slice
 * ----------------------------------------------------------------------------
 * WHAT:    Three percentages describing how much of the cell a slice may use.
 *          In practice only max_ratio is live: it is the slice's *weight*, and
 *          "60/30/10" means three slices with max_ratio 60, 30 and 10.
 * VANILLA: Did not exist.
 * WHY:     This is the knob a programme reviewer cares about: the contractual
 *          share of the radio each virtual network gets. The values are loaded
 *          at start-up from a JSON file named by the gNB config
 *          (gNB_MAC_INST.SliceConfigFile) and then read by the scheduler every
 *          slot to weight its choices. They are percentages of the cell, not
 *          absolute PRB counts, so the same policy works on any bandwidth.
 *
 *          HONESTY NOTE - two of these three fields are decoration:
 *            dedicated_ratio ("exclusive PRBs, never lent to anyone else") and
 *            min_ratio ("guaranteed floor") are parsed from JSON, clamped
 *            against each other, and checked so their sums do not exceed 100%
 *            (gNB_scheduler_dlsch.c:784-826, gnb_config.c:1686-1700). After
 *            that nothing ever reads them again. No allocation path in DL or
 *            UL consults dedicated_ratio or min_ratio. Only max_ratio is read,
 *            in every enforcement mode:
 *              - DL frequency-domain split      (gNB_scheduler_dlsch.c:1192-1196)
 *              - DL per-slot PRB cap            (gNB_scheduler_dlsch.c:1229-1232)
 *              - DL byte-budget share of TBS    (gNB_scheduler_dlsch.c:1340-1347)
 *              - DL TDM credit increment        (gNB_scheduler_dlsch.c:1683-1684)
 *              - UL hard-isolation slot weights (gNB_scheduler_ulsch.c:156)
 *              - UL per-slice PRB cap           (gNB_scheduler_ulsch.c:2132)
 *          So the implemented model is "weighted share", not the richer
 *          "dedicated / guaranteed / capped" model the struct advertises.
 *          The names should not be read as implemented guarantees.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/nr_mac_gNB.h:602-609
 * ========================================================================= */

// ============ SLICE DATA STRUCTURES ============

/// Slice PRB allocation policy
typedef struct NR_slice_prb_policy_s {
  uint8_t dedicated_ratio; // 0 to 100 - exclusive PRBs for this slice
  uint8_t min_ratio;       // 0 to 100 - minimum guaranteed PRBs
  uint8_t max_ratio;       // max value = 100 - maximum PRBs allowed
} NR_slice_prb_policy_t;


/* ============================================================================
 * [ADDED] NR_slice_info_t - one configured slice, cell-wide
 * ----------------------------------------------------------------------------
 * WHAT:    The definition of a slice as the operator configured it: its local
 *          numeric ID, the 3GPP slice identity (S-NSSAI) that bearers carry,
 *          and its capacity policy.
 * VANILLA: Did not exist.
 * WHY:     The core network does not know about "slice 1"; it labels each
 *          bearer with an S-NSSAI (SST/SD pair). The gNB needs a translation
 *          table from that label to a small integer it can use as an array
 *          index in the hot scheduling path. This struct is one row of that
 *          table; the whole table is gNB_MAC_INST.SL_info.
 *
 *          Field notes:
 *            sid    - slice ID, and also the index of this entry in the table.
 *                     0 is the default/signalling slice. The comment says
 *                     "-1 => not valid" but no code ever stores -1 into a
 *                     NR_slice_info_t.sid; entries are either allocated (with
 *                     sid == their index) or the pointer is NULL. sid is
 *                     therefore redundant with the array index, kept because
 *                     the SL_iterator macro walks pointers, not indices.
 *            nssai  - the (SST, SD) pair from the gNB config's snssai list.
 *                     This is the field actually matched against a bearer's
 *                     S-NSSAI at bearer setup (gNB_scheduler_dlsch.c:852-854).
 *            spolicy- the 60/30/10 weight, see the previous block.
 *
 *          Populated in openair2/GNB_APP/gnb_config.c:1683-1704 at start-up:
 *          list[0] is the hard-coded default slice (max_ratio 100), and
 *          list[1..N] come from the config file's snssai list, in order.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/nr_mac_gNB.h:611-616
 * ========================================================================= */

/// Slice information structure
typedef struct NR_slice_info_s {
  int16_t sid;  // -1 => not valid, 0 => default slice for SRB
  nssai_t nssai;
  NR_slice_prb_policy_t spolicy;
} NR_slice_info_t;


/* ============================================================================
 * [ADDED] nr_macrlc_slice_info_t - per-UE slice bookkeeping entry
 * ----------------------------------------------------------------------------
 * WHAT:    A tiny (slice ID, how many bytes are queued for it) record. The same
 *          type is used for two different per-UE arrays inside
 *          NR_UE_sched_ctrl_t: dl_sl_info[] (indexed by LCID) and
 *          avail_slice_list[] (a compacted list of slices that have data now).
 * VANILLA: Did not exist.
 * WHY:     Every slot the scheduler must answer "which slices does this UE
 *          currently have traffic for, and how much?". Vanilla only tracks
 *          per-LCID buffer occupancy (rlc_status[]), which says nothing about
 *          slices. This record is the bridge: LCID -> slice -> pending bytes.
 *
 *          Field notes:
 *            sid   - slice ID. In dl_sl_info[lcid] it is the slice that LCID
 *                    belongs to (0 for signalling / unmatched). In
 *                    avail_slice_list[] entries, -1 marks an unused entry -
 *                    this is the one place the "-1 => not valid" convention in
 *                    the comment is actually used (gNB_scheduler_dlsch.c:872).
 *            nssai - DEAD. Written once per bearer at
 *                    gNB_scheduler_dlsch.c:849 (dl_sl_info[lcid].nssai =
 *                    lc->nssai) and never read anywhere. In avail_slice_list[]
 *                    it is never even written. The matching that this field
 *                    looks like it exists for is done against the *global*
 *                    table's nssai instead. Pure overhead in a per-UE,
 *                    per-LCID array.
 *            bytes - live and important: the sum of RLC buffer occupancy of
 *                    all LCIDs belonging to this slice. Only used in
 *                    avail_slice_list[]; drives "does this slice actually have
 *                    anything to send this slot" and the TDM credit selection
 *                    (gNB_scheduler_dlsch.c:898, 950, 1681).
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/nr_mac_gNB.h:618-623
 * ========================================================================= */

/// Per-LCID slice mapping information
typedef struct nr_macrlc_slice_info_s {
  int16_t sid;  // -1 => not valid, 0 => default slice for SRB
  nssai_t nssai;
  uint32_t bytes;  // pending bytes for this slice
} nr_macrlc_slice_info_t;


/* ============================================================================
 * [ADDED] NR_Slices_t - the cell's slice table
 * ----------------------------------------------------------------------------
 * WHAT:    A NULL-terminated array of pointers to the configured slices, plus a
 *          mutex that is never taken.
 * VANILLA: Did not exist.
 * WHY:     This is the single source of truth for "what slices exist and what
 *          are they entitled to". One instance lives in gNB_MAC_INST.SL_info.
 *          It is written once at start-up and read every slot by the scheduler.
 *          NULL-termination lets the SL_iterator macro (below) walk it without
 *          carrying a count.
 *
 *          Two honesty notes:
 *
 *          1. mutex is DEAD. It is pthread_mutex_init()'d exactly once
 *             (gnb_config.c:1681) and never locked or unlocked anywhere in the
 *             tree. That happens to be safe today because the table is
 *             immutable after configuration and all readers run under the
 *             pre-existing gNB_MAC_INST.sched_lock - but the field advertises a
 *             synchronisation contract that is not implemented. If slice policy
 *             ever becomes runtime-reconfigurable (e.g. from an O-RAN
 *             controller), this becomes a real data race.
 *
 *          2. list[] is sized MAX_NUM_SLICE + 1 == 9 and the comment says
 *             "NULL-terminated", but the terminator is written at
 *             list[num_configured_slices + 1] (gnb_config.c:1703). With slot 0
 *             consumed by the default slice, only 7 configured data slices fit
 *             before the terminator write runs off the end of the array. The
 *             array needs to be MAX_NUM_SLICE + 2 for the name to be honest.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/nr_mac_gNB.h:625-629
 * ========================================================================= */

/// Slice list management structure
typedef struct {
  pthread_mutex_t mutex;
  NR_slice_info_t *list[MAX_NUM_SLICE + 1];  // NULL-terminated
} NR_Slices_t;


/* ============================================================================
 * [ADDED] nr_slice_stats_t - per-slice counters (ENTIRELY DEAD CODE)
 * ----------------------------------------------------------------------------
 * WHAT:    A per-slice mirror of OAI's existing per-direction MAC statistics
 *          (bytes moved, PRBs used, retransmitted PRBs, MAC SDUs built).
 * VANILLA: Did not exist.
 * WHY:     Intended so the periodic MAC stats dump could report throughput per
 *          slice and prove the 60/30/10 split from the gNB's own counters.
 *
 *          THIS WAS NEVER WIRED UP. The type is referenced exactly twice in the
 *          entire source tree: this definition, and the slice[] array added to
 *          NR_mac_dir_stats_t (annotated further down). No field of it is ever
 *          assigned or read - not in the scheduler, not in the stats printer,
 *          not in the E2/O-RAN reporting code. It costs 9 * 44 bytes of dead
 *          memory in every direction of every UE's stats block.
 *
 *          The per-slice throughput numbers used in the experiments come from
 *          application-level and iperf measurements plus the LOG_D/LOG_W trace
 *          lines in the scheduler, not from these counters.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/nr_mac_gNB.h:631-641
 * ========================================================================= */

/// Slice statistics
typedef struct nr_slice_stats_s {
  int16_t sid;
  uint64_t total_bytes;
  uint32_t current_bytes;
  uint64_t total_sdu_bytes;
  uint32_t total_rbs;
  uint32_t total_rbs_retx;
  uint32_t num_mac_sdu;
  uint32_t current_rbs;
} nr_slice_stats_t;


/* ============================================================================
 * [ADDED - DISABLED - failed experiment] second PDCCH resources in the
 *          per-UE scheduling context
 * ----------------------------------------------------------------------------
 * WHAT:    A duplicate of the three fields that describe where a UE's downlink
 *          control message is placed, so a second one could be sent in the same
 *          slot.
 * VANILLA: Only the single search_space / coreset / sched_pdcch existed.
 * WHY:     Belongs to the abandoned "multi-PDSCH" experiment, which tried to
 *          give one UE two independent downlink transmissions in a single slot
 *          so two slices could be served simultaneously in frequency. It is
 *          shown here only because it sits inside the struct region we must
 *          quote; it is unrelated to the slicing data model and is compiled but
 *          inert unless the MULTI_PDSCH_ENABLE environment variable is set
 *          (main.c:346). The shipped 60/30/10 results do not use it.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/nr_mac_gNB.h:649-652
 * ========================================================================= */

/*! \brief scheduling control information set through an API */
typedef struct {
  /// CCE index and aggregation, should be coherent with cce_list
  NR_SearchSpace_t *search_space;
  NR_ControlResourceSet_t *coreset;
  NR_sched_pdcch_t sched_pdcch;
  /// 2nd search space for multi-PDSCH scheduling
  NR_SearchSpace_t *search_space_2;
  NR_ControlResourceSet_t *coreset_2;
  NR_sched_pdcch_t sched_pdcch_2; // Precomputed PDCCH structure for 2nd CORESET

  /* ... unchanged: ~90 lines of vanilla per-UE scheduling state - CCE index,
   *     PUCCH schedule, HARQ process lists, power/timing control, CSI reports,
   *     per-LC RLC buffer status, BLER statistics ... */

  // pdcch closed loop adjust for PDCCH aggregation level, range <0, 1>
  // 0 - good channel, 1 - bad channel
  float pdcch_cl_adjust;


/* ============================================================================
 * [ADDED] per-UE slice membership and per-slot slice selection
 * ----------------------------------------------------------------------------
 * WHAT:    Four fields that answer, for one UE, "which slices does it have, and
 *          which one (if any) owns this slot".
 * VANILLA: Did not exist. Vanilla schedules a UE's LCIDs by priority alone and
 *          has no notion that two LCIDs might belong to different tenants.
 * WHY:     This is the core of downlink slicing. Rebuilt every slot in two
 *          passes before the proportional-fair allocator runs:
 *
 *          Pass 1, nr_get_ue_active_slice_list() (gNB_scheduler_dlsch.c:865):
 *            walks the UE's configured logical channels, uses dl_sl_info[lcid]
 *            to attribute each channel's queued bytes to a slice, then writes
 *            the slices that actually have bytes into avail_slice_list[0..n-1]
 *            and sets num_slice_d = n. If nothing is queued it falls back to a
 *            single entry for slice 0.
 *
 *          Pass 2, nr_slice_preprocess() / the TDM path
 *            (gNB_scheduler_dlsch.c:914 and 1660): picks the slot's winner and
 *            stores it in slice_for_this_sched.
 *
 *          Field notes:
 *            dl_sl_info[NR_MAX_NUM_LCID]  - LCID -> slice map (32 entries,
 *              indexed directly by LCID). Filled at bearer setup by matching
 *              the bearer's S-NSSAI against the global slice table
 *              (gNB_scheduler_dlsch.c:846-858). Despite the "dl_" prefix this
 *              is the map the *uplink* slicing code uses too
 *              (gNB_scheduler_ulsch.c:82, 95, 147) - the LCID<->slice binding is
 *              direction-independent, so the name is misleading.
 *            avail_slice_list[MAX_NUM_SLICE + 1] - compacted, packed from index
 *              0, of only those slices with pending bytes this slot. Unused
 *              entries carry sid == -1.
 *            num_slice_d - how many entries of avail_slice_list are valid.
 *              Also the "is there contention?" test: 1 means this UE has
 *              nothing to arbitrate this slot.
 *            slice_for_this_sched - the slot's verdict, and a mode flag:
 *                > 0  serve only this slice ID this slot (TDM mode)
 *                  0  no data slice selected; signalling / default slice only
 *                 -2  byte-budget mode: serve all slices in one transport
 *                     block, capped per slice (this is the default mode, see
 *                     gNB_scheduler_dlsch.c:1716)
 *              The header comment claims "-1 if none". That is wrong: -1 is
 *              never assigned to this field anywhere. "None" is encoded as 0.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/nr_mac_gNB.h:748-756
 *          (this and the next four blocks are one contiguous inserted region,
 *           lines 748-773, inside NR_UE_sched_ctrl_t)
 * ========================================================================= */

  // ============ SLICE SCHEDULING FIELDS ============
  /// Per-LCID slice info (maps each LCID to a slice)
  nr_macrlc_slice_info_t dl_sl_info[NR_MAX_NUM_LCID];
  /// Available slices for this UE (aggregated from dl_sl_info)
  nr_macrlc_slice_info_t avail_slice_list[MAX_NUM_SLICE + 1];
  /// Number of distinct slices this UE has data for
  uint16_t num_slice_d;
  /// Which slice is selected for scheduling in current slot (-1 if none, -2 = byte-budget mode)
  int16_t slice_for_this_sched;


/* ============================================================================
 * [ADDED] per-slice byte budget - the DEFAULT enforcement mechanism
 * ----------------------------------------------------------------------------
 * WHAT:    A per-slice allowance of bytes for the current slot, and a running
 *          count of what has been spent against it.
 * VANILLA: Did not exist. Vanilla fills a UE's transport block by walking its
 *          logical channels in priority order until the block is full - a
 *          greedy loop with no per-tenant accounting.
 * WHY:     The problem with picking one slice per slot (TDM) is that a slot is
 *          coarse: a UE with three slices only gets its 60/30/10 right on
 *          average over many slots, and bursty traffic makes that average
 *          noisy. Byte-budget mode instead lets every slice into the SAME
 *          transmission, and enforces the ratio *within* it.
 *
 *          Mechanism, once the transport block size is known:
 *            1. Sum the max_ratio of every slice that has data
 *               (gNB_scheduler_dlsch.c:1337-1341).
 *            2. slice_byte_budget[sid] = TBS * max_ratio[sid] / sum_of_ratios
 *               (gNB_scheduler_dlsch.c:1346). With 60/30/10 all active, a
 *               10000-byte block becomes 6000/3000/1000.
 *            3. slice_byte_budget[0] = TBS - signalling is never capped.
 *            4. While building the MAC PDU, the per-LCID loop consults the
 *               budget of that LCID's slice: it skips an LCID whose slice is
 *               exhausted (dlsch.c:2206), trims the last read to the remaining
 *               allowance (dlsch.c:2229), and adds each emitted chunk to
 *               slice_bytes_used (dlsch.c:2267).
 *          Both arrays are zeroed at the start of every slot for every UE
 *          (dlsch.c:1696-1697 and 1717-1718), so a budget never carries over.
 *
 *          Note the ratio is renormalised over ACTIVE slices only: if the 30%
 *          slice is idle, the 60% and 10% slices split the block 6:1, not
 *          60:10 with 30% wasted. That is what makes the policy work-conserving.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/nr_mac_gNB.h:757-759
 * ========================================================================= */

  /// Per-slice byte budget for frequency-domain slicing (v2.0.0)
  uint32_t slice_byte_budget[MAX_NUM_SLICE + 1];
  uint32_t slice_bytes_used[MAX_NUM_SLICE + 1];


/* ============================================================================
 * [ADDED] dl_slice_credits - weighted round-robin accumulator for TDM mode
 * ----------------------------------------------------------------------------
 * WHAT:    One signed counter per slice. Each slot every slice that has data
 *          earns credit equal to its ratio; the highest-credit slice wins the
 *          slot and pays 100 credits for it.
 * VANILLA: Did not exist.
 * WHY:     This is the alternative enforcement strategy to byte budgets, used
 *          when the fork runs in TDM mode: instead of splitting one
 *          transmission, give whole slots to whole slices in the long-run
 *          proportion 60:30:10.
 *
 *          A naive "every 10 slots give 6 to A, 3 to B, 1 to C" rota fails
 *          under bursty traffic, because a slice with nothing to send at its
 *          turn simply loses it. The credit scheme fixes that: an idle slice
 *          keeps banking credit while others are served, so its next active
 *          slot outbids them. It is the classic deficit/weighted-round-robin
 *          idea applied to slots. Implementation:
 *          gNB_scheduler_dlsch.c:1673-1695.
 *
 *          Signed (int32_t) on purpose - the winner is debited 100 and can go
 *          negative, which is exactly how it repays a slot it took early.
 *          Note the credits are per-UE, not cell-wide, so with several UEs the
 *          ratio is enforced independently inside each UE.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/nr_mac_gNB.h:760-763
 * ========================================================================= */

  /// Per-slice credit accumulator for v8.4.0 TDM credit-based selection.
  /// Each slot every active slice earns credit = max_ratio; highest wins
  /// and is debited 100. Resilient to bursty per-slice arrivals.
  int32_t dl_slice_credits[MAX_NUM_SLICE + 1];


/* ============================================================================
 * [ADDED] alreadySched - vestigial guard flag (DEAD)
 * ----------------------------------------------------------------------------
 * WHAT:    A per-UE boolean whose comment says it prevents a UE being scheduled
 *          twice in one slot.
 * VANILLA: Did not exist.
 * WHY:     Nothing. It is write-only. The three references in the whole tree
 *          all set it to false and none ever tests it:
 *            gNB_scheduler_dlsch.c:926   sched_ctrl->alreadySched = false;
 *            gNB_scheduler_ulsch.c:181   sched_ctrl->alreadySched = false;
 *          The double-scheduling protection the comment describes is actually
 *          provided by the existing per-slot allocation bookkeeping (the VRB
 *          map and the HARQ process lists). This flag is a leftover from an
 *          earlier iteration of the slice pre-processor and can be deleted.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/nr_mac_gNB.h:764-765
 * ========================================================================= */

  /// Flag to prevent double-scheduling in same slot
  bool alreadySched;


/* ============================================================================
 * [ADDED] uplink slicing state
 * ----------------------------------------------------------------------------
 * WHAT:    Five fields that let the gNB apply slice policy to traffic flowing
 *          UE -> gNB: an activity timer per uplink logical channel, a flag
 *          saying this slot's uplink grant is reserved for one slice, and the
 *          state of a custom control message that tells the UE which slice to
 *          transmit from.
 * VANILLA: Did not exist. Vanilla has no uplink slice concept at all.
 * WHY:     Uplink is fundamentally harder than downlink, and this is the part
 *          of the fork that most needs explaining.
 *
 *          Downlink: the gNB holds the queues, so it can simply choose which
 *          slice's bytes to send. Uplink: the gNB only issues a *grant* - "you
 *          may transmit N bytes in slot X" - and the UE alone decides which of
 *          its logical channels fills that grant. The gNB cannot see per-slice
 *          uplink queues (the standard buffer status report is aggregated, and
 *          only per logical channel *group*). So a naive uplink slicer has two
 *          blind spots: it does not know which slices are actually active, and
 *          it cannot stop the UE putting the wrong slice's data in a grant.
 *
 *          The fork attacks both:
 *
 *          ul_lcid_active[NR_MAX_NUM_LCID] - inference. When a MAC PDU arrives
 *            on an uplink logical channel, its counter is set to
 *            UL_LCID_ACTIVE_WINDOW (200 slots ~ 100 ms) and decremented every
 *            slot (gNB_scheduler_ulsch.c:79-80, 632, 652). A slice counts as
 *            "active in uplink" if any of its LCIDs has a non-zero counter.
 *            That is a decaying observation of recent traffic used in place of
 *            the queue visibility the gNB does not have.
 *
 *          ul_hard_iso_active - enforcement. When a UE has two or more
 *            established data slices, nr_ul_hard_slice_select()
 *            (gNB_scheduler_ulsch.c:136-186) deterministically assigns each
 *            uplink slot to exactly one of them, weighted by max_ratio, writes
 *            the winner into slice_for_this_sched and sets this flag. Downstream
 *            (ulsch.c:2350) the flag suppresses the generic per-slice PRB
 *            capping, because the slot is already exclusively owned. "Hard"
 *            means there is no fallback: if the owning slice has nothing to
 *            send, the UE sends nothing on data channels that slot - real
 *            isolation, at the cost of some idle airtime.
 *
 *          ul_slice_hint_pending - signalling. Isolation only works if the UE
 *            agrees on whose slot it is, so the gNB pushes the chosen slice
 *            down to the UE in a custom downlink MAC control element
 *            (NR_MAC_CE_SLICE_HINT, defined in NR_MAC_COMMON/nr_mac.h:164;
 *            built at gNB_scheduler_dlsch.c:199-202; consumed by the patched UE
 *            at NR_MAC_UE/nr_ue_procedures.c:4125). This field holds the slice
 *            ID awaiting transmission, -1 when idle. It is initialised to -1
 *            for every new UE (gNB_scheduler_primitives.c:3010) and cleared
 *            once the CE has been sent (dlsch.c:2379). Note it also inflates
 *            the MAC header overhead estimate by 4 bytes while pending
 *            (dlsch.c:1320) - the fork is careful not to overrun the block.
 *            This is a non-standard extension: it only works against the
 *            matching patched UE in this fork, not a commercial handset.
 *
 *          ul_hint_cooldown - a countdown (2000 slots ~ 2 s, set at UE
 *            creation, gNB_scheduler_primitives.c:3011) that suppresses hints
 *            immediately after a UE attaches, decremented at
 *            gNB_scheduler_ulsch.c:2914. Without it the gNB would start sending
 *            slice hints while the UE's bearers are still being set up, when
 *            the LCID->slice map is incomplete.
 *
 *          ul_slice_hint_slot - DEAD. Declared here as "Target PUSCH slot hash
 *            for MAC CE", but its only reference in the tree writes zero and
 *            says the opposite:
 *              gNB_scheduler_ulsch.c:2931  sc->ul_slice_hint_slot = 0;
 *                                          // Not used for slot matching anymore
 *            It is never read. An earlier design had the gNB name a specific
 *            future slot in the hint; the shipped design lets both sides derive
 *            the slot from a shared deterministic function of frame/slot
 *            instead, so this field survived only as a stale comment.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/nr_mac_gNB.h:766-774
 * ========================================================================= */

  // UL slicing: per-LCID activity countdown (set when data received, decremented each slot)
  uint8_t ul_lcid_active[NR_MAX_NUM_LCID];
  // UL hard isolation engaged for this UE in the current PUSCH slot (v8.5.0)
  bool ul_hard_iso_active;
  // UL slice hint: slice ID to signal to UE via custom MAC CE (-1 = none)
  int16_t ul_slice_hint_pending;
  uint8_t ul_slice_hint_slot;     // Target PUSCH slot hash for MAC CE
  int32_t ul_hint_cooldown;  // Slots to wait after UE connect before sending hints
} NR_UE_sched_ctrl_t;


/* ============================================================================
 * [ADDED] per-slice statistics in the MAC counters block (DEAD)
 * ----------------------------------------------------------------------------
 * WHAT:    An array of per-slice counters and a per-slot scheduling counter
 *          appended to OAI's existing per-direction MAC statistics struct
 *          (there is one NR_mac_dir_stats_t for downlink and one for uplink in
 *          every UE's NR_mac_stats_t).
 * VANILLA: The struct existed with the aggregate counters above; the two new
 *          members did not.
 * WHY:     Intended to let the standard MAC statistics output break throughput
 *          down per slice.
 *
 *          BOTH MEMBERS ARE DEAD. Grepping the whole tree, `slice[` on a
 *          NR_mac_dir_stats_t and `num_sched_slots` appear nowhere except this
 *          declaration - never assigned, never printed, never exported over
 *          E2/O-RAN. Nothing in the slicing path depends on them, and removing
 *          them would change no behaviour. They are the visible remains of a
 *          per-slice telemetry feature that was replaced by scheduler LOG_D /
 *          LOG_W traces and by application-level measurement.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/nr_mac_gNB.h:787-788
 * ========================================================================= */

typedef struct NR_mac_dir_stats {
  uint64_t lc_bytes[64];
  uint64_t rounds[8];
  uint64_t errors;
  uint64_t total_bytes;
  uint32_t current_bytes;
  uint64_t total_sdu_bytes;
  uint32_t total_rbs;
  uint32_t total_rbs_retx;
  uint32_t num_mac_sdu;
  uint32_t current_rbs;
  nr_slice_stats_t slice[MAX_NUM_SLICE + 1];
  uint8_t num_sched_slots;
} NR_mac_dir_stats_t;

/* ... unchanged ... */


/* ============================================================================
 * [ADDED] dl_thr_ue_slice - per-slice throughput estimate (DEAD)
 * ----------------------------------------------------------------------------
 * WHAT:    A per-slice sibling of vanilla's dl_thr_ue, the smoothed downlink
 *          throughput estimate the proportional-fair scheduler uses to decide
 *          which UE is currently "under-served".
 * VANILLA: Only the aggregate per-UE dl_thr_ue existed (and still does,
 *          unchanged, on the line above).
 * WHY:     The intent is easy to reconstruct and is the natural design: make
 *          the fairness metric slice-aware, so proportional fairness runs per
 *          (UE, slice) rather than per UE, and a slice that has been starved
 *          gets priority automatically.
 *
 *          IT WAS NEVER IMPLEMENTED. This array is referenced exactly once in
 *          the tree - this declaration. Nothing computes it and nothing reads
 *          it. The fork enforces its policy entirely through the byte-budget
 *          and credit mechanisms described above, which sit *around* the
 *          unmodified proportional-fair core rather than inside it. Worth
 *          knowing when reading the scheduler: pf_dl() is still slice-blind;
 *          slicing is applied before it (slice selection) and after it (byte
 *          budgets during PDU assembly).
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/nr_mac_gNB.h:862
 * ========================================================================= */

typedef struct NR_UE_info {
  /* ... unchanged ... */
  // UE selected beam index
  uint16_t UE_beam_index;
  float ul_thr_ue;
  float dl_thr_ue;
  float dl_thr_ue_slice[MAX_NUM_SLICE + 1];  // Per-slice throughput tracking
  long pdsch_HARQ_ACK_Codebook;
  /* ... unchanged ... */
} NR_UE_info_t;


/* ============================================================================
 * [ADDED] SL_iterator - walk the slice table
 * ----------------------------------------------------------------------------
 * WHAT:    A for-loop macro that iterates a NULL-terminated array of
 *          NR_slice_info_t pointers, exposing each as a named local.
 * VANILLA: Did not exist. The line above it, UE_iterator, is vanilla and is the
 *          template this was copied from - same trick, same shape, applied to
 *          the slice list instead of the UE list.
 * WHY:     Ergonomics and consistency: slice lookups in the scheduler read as
 *              SL_iterator(SL_info->list, SL) { ... SL->nssai ... }
 *          exactly like existing UE loops, so the slicing code looks native to
 *          the file. The trailing "pptr" name is built with token pasting
 *          (VaR##pptr) so the hidden cursor variable cannot collide with the
 *          caller's identifiers.
 *
 *          Used in 4 places, all in gNB_scheduler_dlsch.c: three in the slice
 *          policy loader (lines 802, 815, 823) and one in the hot path that
 *          maps a bearer's S-NSSAI to a slice ID at bearer setup (line 852).
 *
 *          Caveat inherited from UE_iterator: the loop relies entirely on the
 *          NULL terminator, so it is only as safe as the terminator write
 *          discussed in the NR_Slices_t block above.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/nr_mac_gNB.h:900
 * ========================================================================= */

#define UE_iterator(BaSe, VaR) for (NR_UE_info_t **VaR##pptr=BaSe, *VaR=*VaR##pptr; VaR; VaR=*(++VaR##pptr))
#define SL_iterator(BaSe, VaR) for (NR_slice_info_t **VaR##pptr=BaSe, *VaR=*VaR##pptr; VaR; VaR=*(++VaR##pptr))

/* ... unchanged ... */


/* ============================================================================
 * [ADDED - DISABLED - failed experiment] multi-PDSCH worker forward
 *          declaration and counters
 * ----------------------------------------------------------------------------
 * WHAT:    An opaque handle type for a background worker thread plus five
 *          counters describing what it did.
 * VANILLA: Did not exist.
 * WHY:     Part of the abandoned attempt to send two downlink transmissions to
 *          one UE per slot. Shown only for completeness of the diff; no slicing
 *          field depends on it. The counters (submitted / committed / timeout /
 *          rlc_empty / busy_skip) are the post-mortem instrumentation of why
 *          the second transmission usually could not be built in time.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/nr_mac_gNB.h:965-974
 * ========================================================================= */

struct multi_pdsch_job_s;
typedef struct multi_pdsch_job_s multi_pdsch_job_t;

typedef struct multi_pdsch_stats_s {
  uint64_t submitted;
  uint64_t committed;
  uint64_t timeout;
  uint64_t rlc_empty;
  uint64_t busy_skip;
} multi_pdsch_stats_t;


/* ============================================================================
 * [ADDED] cell-wide slicing configuration in gNB_MAC_INST
 * ----------------------------------------------------------------------------
 * WHAT:    Four fields at the end of the top-level MAC instance: how many
 *          slices exist, the slice table itself, the path to the policy file,
 *          and an unused PRB cap.
 * VANILLA: Did not exist; gNB_MAC_INST ended after num_scheduled_prach_rx.
 * WHY:     This is where slicing is switched on and configured for the cell.
 *
 *          dl_num_slice - number of configured slices INCLUDING the implicit
 *            default slice 0, so it is (configured S-NSSAIs + 1)
 *            (gnb_config.c:1677). It doubles as the master on/off switch: the
 *            test `mac->dl_num_slice > 1` guards essentially every slicing
 *            branch in the scheduler (dlsch.c:1189, 1227, 1335, 1599, 2200;
 *            ulsch.c:2350). With no slices configured, dl_num_slice == 1 and
 *            the fork behaves like vanilla OAI. That is the single most useful
 *            fact for reviewing this fork: the slicing code is entirely
 *            bypassed, not merely inert, on an unsliced deployment.
 *          SL_info - the slice table described earlier. Populated at start-up
 *            from the gNB config's snssai list, then refined by the JSON policy
 *            file. Read every slot.
 *          SliceConfigFile - path to the JSON that carries the actual ratios
 *            (the "60/30/10"). Set from the MACRLC config section
 *            (gnb_config.c:1662) and parsed by the slice policy loader
 *            (gNB_scheduler_dlsch.c:743). If absent, all slices keep their
 *            defaults of max_ratio=100 - i.e. no policy, everyone unconstrained.
 *            Note the separation: *which* slices exist comes from the ordinary
 *            gNB config file, but *what they are entitled to* comes from this
 *            separate JSON, so policy can be changed without touching the
 *            radio configuration.
 *          max_prbs_allocable_dl - DEAD. Its comment advertises an "O-RAN
 *            controlled max PRBs", i.e. an external RAN Intelligent Controller
 *            capping the cell. No such control exists: the field is referenced
 *            exactly once in the tree, this declaration, and is never assigned
 *            or read. Treat the comment as an intention, not a description.
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/nr_mac_gNB.h:1098-1102
 * ========================================================================= */

/*! \brief top level eNB MAC structure */
typedef struct gNB_MAC_INST_s {
  /* ... unchanged: ~110 lines of vanilla cell state - FAPI/PHY interface,
   *     common channels, per-UE list, timing statistics, BWP and BLER config,
   *     RRC interface, scheduler mutex ... */

  dlul_mac_stats_t mac_stats;
  uint64_t num_scheduled_prach_rx;

  // ============ SLICING CONFIGURATION ============
  uint8_t dl_num_slice;        // Number of configured DL slices
  NR_Slices_t SL_info;         // Slice list and mutex
  char *SliceConfigFile;       // Path to slice configuration JSON
  int max_prbs_allocable_dl;   // O-RAN controlled max PRBs


/* ============================================================================
 * [ADDED - DISABLED - failed experiment] multi-PDSCH worker state
 * ----------------------------------------------------------------------------
 * WHAT:    Enable/debug flags, the worker handle, and its counters.
 * VANILLA: Did not exist.
 * WHY:     Tail end of the abandoned two-transmissions-per-slot experiment.
 *          multi_pdsch_enable is false unless the MULTI_PDSCH_ENABLE
 *          environment variable is set at start-up (main.c:346), so on every
 *          shipped configuration this whole path is dormant and the fork falls
 *          back to the byte-budget slicing described above - which is exactly
 *          what the log line at gNB_scheduler_dlsch.c:2505 prints
 *          ("disabled (byte-budget)").
 * WHERE:   openair2/LAYER2/NR_MAC_gNB/nr_mac_gNB.h:1104-1108
 * ========================================================================= */

  // ============ MULTI-PDSCH WORKER (v7.0.0) ============
  bool multi_pdsch_enable;
  bool multi_pdsch_debug;
  struct multi_pdsch_job_s *multi_pdsch_job;
  multi_pdsch_stats_t multi_pdsch_stats;
} gNB_MAC_INST;

#endif /*__LAYER2_NR_MAC_GNB_H__ */


/* ============================================================================
 * READING ORDER FOR SOMEONE NEW TO THIS FORK
 * ----------------------------------------------------------------------------
 * 1. gNB_MAC_INST.SL_info / dl_num_slice   - what slices exist (static config).
 * 2. NR_UE_sched_ctrl_t.dl_sl_info[]       - which slice each bearer belongs to
 *                                            (set once per bearer).
 * 3. avail_slice_list[] + num_slice_d      - which slices have data right now
 *                                            (rebuilt every slot).
 * 4. slice_for_this_sched                  - the slot's decision and mode flag.
 * 5. slice_byte_budget[]/slice_bytes_used[]- how the ratio is enforced inside
 *                                            one transmission (default mode).
 *    dl_slice_credits[]                    - how it is enforced across slots
 *                                            (TDM mode).
 * 6. ul_* fields                           - the uplink story, which needs the
 *                                            custom MAC CE to work at all.
 *
 * Everything else added to this header (nr_slice_stats_t, the stats slice[]
 * array, num_sched_slots, dl_thr_ue_slice[], max_prbs_allocable_dl,
 * alreadySched, ul_slice_hint_slot, the NR_Slices_t mutex, and the nssai
 * member of nr_macrlc_slice_info_t) is declared but never used, and can be
 * ignored when reasoning about behaviour.
 * ========================================================================= */
