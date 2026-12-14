/* ============================================================================
 * ue_side.annotated.c  —  THE UE HALF OF THE SLICING FORK
 * ============================================================================
 *
 * COVERS TWO FILES (both under openair2/LAYER2/NR_MAC_UE/ in the fork):
 *
 *   1. nr_ue_procedures.c   — RECEIVES and STORES the slice-hint control
 *                             message sent down by the base station.
 *   2. nr_ue_scheduler.c    — APPLIES that stored state when deciding what to
 *                             put into each uplink transmission.
 *
 * FORK:     /home/workstation/Documents/RAN_Research/oai-slicing/ran/as-built/openairinterface5g
 * VANILLA:  /home/workstation/Documents/RAN_Research/vanilla-oai-baseline   (upstream OAI 2.4.0, 5a339d66)
 *
 * ---------------------------------------------------------------------------
 * WHAT THESE FILES ARE IN OAI
 * ---------------------------------------------------------------------------
 * OpenAirInterface implements a 5G radio network in software. It builds two
 * separate programs from one source tree:
 *
 *   - the gNB  ("next-generation NodeB") — the base station / cell tower;
 *   - the UE   ("user equipment")        — the handset / modem.
 *
 * Both contain a "MAC layer" (Medium Access Control), the piece that decides
 * which bytes go on the air in which time slot. The gNB's MAC lives in
 * .../NR_MAC_gNB/, the UE's in .../NR_MAC_UE/ — the two directories annotated
 * here.
 *
 *   nr_ue_procedures.c  is the UE's MAC event handler. Among many other jobs
 *                       it parses every downlink MAC PDU (the packet the base
 *                       station sends), walking a list of sub-headers and
 *                       dispatching each one on its LCID (see glossary).
 *
 *   nr_ue_scheduler.c   is the UE's MAC *transmit* path. Its central function
 *                       nr_ue_get_sdu() is called once per uplink grant: the
 *                       base station has told the UE "you may send N bytes in
 *                       slot X"; nr_ue_get_sdu() picks which of the UE's data
 *                       streams actually fill those N bytes.
 *
 * ---------------------------------------------------------------------------
 * FIVE 5G TERMS, ONCE, SO THE REST READS AS PLAIN C
 * ---------------------------------------------------------------------------
 *   SLOT      The radio clock tick. Time on the air is chopped into slots
 *             (0.5 ms each at the numerology used here) inside 10 ms FRAMES.
 *             Everything in this fork is "who owns this slot".
 *
 *   LCID      "Logical Channel ID", a small integer naming one stream of data
 *             inside the radio link. Think of it as a port number that the MAC
 *             layer understands. By OAI convention LCIDs 1..3 are control
 *             traffic (signalling: attach, reconfigure, measurement reports)
 *             and LCIDs >= 4 are user data bearers — one LCID per "DRB"
 *             (Data Radio Bearer). In this fork ONE LCID == ONE SLICE.
 *             That equivalence is the whole trick: the MAC never needs to
 *             parse IP; it just has to know which LCID owns the current slot.
 *
 *   MAC CE    "MAC Control Element": a tiny in-band control message that rides
 *             inside a normal data packet, identified by a reserved LCID value
 *             in its sub-header. 3GPP defines a fixed catalogue of these
 *             (timing advance, power headroom, ...). This fork invents a new
 *             one — see DL_SCH_LCID_SLICE_HINT below.
 *
 *   UPLINK /  Uplink  = UE -> base station.
 *   DOWNLINK  Downlink = base station -> UE.
 *
 *   LCP       "Logical Channel Prioritisation", 3GPP TS 38.321 §5.4.3.1. The
 *             standard algorithm the UE runs to divide one uplink grant among
 *             its logical channels: highest priority first, each channel first
 *             getting its guaranteed "prioritised bit rate", then leftovers
 *             going to the highest priority channel with data. nr_ue_get_sdu()
 *             is OAI's implementation of it, and the fork's filter sits on top.
 *
 * ---------------------------------------------------------------------------
 * WHY THE UE NEEDS ANY OF THIS AT ALL  (the key idea — read this)
 * ---------------------------------------------------------------------------
 * The fork's goal is to give three virtual networks ("slices") a guaranteed
 * share of one radio: 60 % / 30 % / 10 %. On the DOWNLINK that is easy to
 * enforce unilaterally, because the base station both owns the schedule and
 * owns the data — it simply picks whose bytes to transmit in each slot.
 *
 * The UPLINK is different, and this is the crux. The base station can only
 * hand out grants of the form "UE 42, you may send 900 bytes in slot 137". It
 * does NOT get to say which slice those 900 bytes come from — because the data
 * is sitting in queues inside the UE, and it is the UE's own LCP algorithm
 * that decides which queue to drain. Vanilla LCP drains strictly by priority
 * and then round-robins equal-priority channels, so a saturating slice will
 * happily eat a grant that the base station "meant" for a starved slice. The
 * gNB's uplink slicing decision would be silently undone one hop later.
 *
 * There are two ways out. Either (a) extend the grant format so every grant
 * names its slice — which would mean changing the over-the-air DCI format, a
 * standards change, and would cost bits on every single grant; or (b) make the
 * two sides compute the same answer independently. This fork chose (b):
 *
 *     gNB side:  nr_ul_hard_slice_select()      (gNB_scheduler_ulsch.c)
 *     UE  side:  the filter in nr_ue_get_sdu()  (this file, PART 2)
 *
 * Both call the SAME pure function, nr_ul_slice_index_for_slot(), on the SAME
 * inputs — (frame, slot, TDD frame structure, slice weights) — so both arrive
 * at the same owning slice for every slot with ZERO per-slot signalling. The
 * only thing that has to be signalled is the slowly-changing configuration:
 * which slice maps to which LCID, and what weight each slice has. That is what
 * the slice-hint MAC CE carries, and it is sent once per bearer setup, not
 * once per slot.
 *
 * So: PART 1 (nr_ue_procedures.c) is "learn and remember the configuration".
 *     PART 2 (nr_ue_scheduler.c)  is "recompute the owner every slot and obey".
 *
 * ---------------------------------------------------------------------------
 * WHAT THE FORK CHANGED, OVERALL
 * ---------------------------------------------------------------------------
 * nr_ue_procedures.c  (+~98 lines):
 *   - a new case in the downlink MAC PDU parser for the fork's private
 *     slice-hint MAC CE, which registers/updates a (slice id -> LCID, weight)
 *     table on the UE MAC instance;                                  [ADDED]
 *   - an opt-in HARQ-ACK debug trace;                                [ADDED]
 *   - two AssertFatal() calls downgraded to soft returns. These two are NOT
 *     slicing work — they are leftovers from an abandoned multi-PDSCH
 *     experiment. They are flagged as such, and one of them has a real bug
 *     (wrong error code), documented below.                       [MODIFIED x2]
 *
 * nr_ue_scheduler.c  (+~51 lines):
 *   - an owner-priority slice filter with a work-conserving fallback, layered
 *     on top of the standard LCP loop in nr_ue_get_sdu().               [ADDED]
 *   - a matching per-LCID guard inside the LCP loop itself.             [ADDED]
 *
 * REGION COUNT:  6 regions total  —  4 x [ADDED],  2 x [MODIFIED].
 *
 * ORDER: this file is presented as PART 1 = nr_ue_procedures.c (receive and
 * store) then PART 2 = nr_ue_scheduler.c (apply), because that is the order
 * the data flows. Within each part, regions appear in source-line order.
 * A short APPENDIX at the end reproduces three small definitions that live in
 * OTHER files but that PARTS 1 and 2 are meaningless without; they are marked
 * [REFERENCE] and are NOT counted in the 6 regions above.
 *
 * A NOTE ON HONESTY: several comments in the fork contradict the code they sit
 * above (the code was revised, the comment was not), and one struct field name
 * no longer means what it says. Each such case is called out explicitly in the
 * annotation rather than quietly tidied. Two genuine latent defects are also
 * flagged. Nothing below has been reformatted: all code is byte-for-byte from
 * the fork.
 * ========================================================================= */


/* ############################################################################
 * #                                                                          #
 * #   PART 1  —  openair2/LAYER2/NR_MAC_UE/nr_ue_procedures.c                #
 * #              RECEIVING AND STORING THE SLICE HINT                        #
 * #                                                                          #
 * ############################################################################
 */


/* ============================================================================
 * [MODIFIED] SRS-field assertion downgraded to a soft DCI drop (UL DCI 0_1)
 * ----------------------------------------------------------------------------
 * WHAT:    Vanilla crashed the whole UE process if an uplink grant arrived with
 *          an unexpected field width. The fork logs at debug level and returns
 *          instead, discarding that one grant.
 * VANILLA: AssertFatal(dci->srs_request.nbits == 2, ...) — abort() on mismatch.
 *   vanilla:  AssertFatal(dci->srs_request.nbits == 2, "If SUL is supported in the cell, there is an additional bit in SRS request field\n");
 *   ours:     if (dci->srs_request.nbits != 2) { LOG_D(...); return NR_DCI_NONE; }
 * WHY:     NOT SLICING WORK. This is residue from an abandoned multi-PDSCH
 *          experiment (the log string still says "[Multi-PDSCH]"). Background
 *          in one sentence: a "DCI" is the small control message that carries a
 *          grant, its fields have configuration-dependent bit widths, and if the
 *          UE's idea of the layout disagrees with the gNB's it decodes garbage.
 *          The experiment provoked exactly that, and a hard assert made the UE
 *          die on every stray bit pattern, so the assert was softened. The code
 *          is live in the shipped build, which is why it is documented here.
 *
 *          BUG, and it is real: the function's contract is "return negative on
 *          failure". Its only caller does
 *              int ret = nr_ue_process_dci(...);
 *              if (ret < 0) { mac->stats.bad_dci++; return NR_DCI_NONE; }
 *          but NR_DCI_NONE is the LAST enumerator of nr_dci_format_t and is
 *          therefore POSITIVE (value 8), not negative. So this early return is
 *          seen by the caller as SUCCESS: the bad-DCI counter is never bumped
 *          and nr_ue_process_dci_indication_pdu() reports the DCI as processed,
 *          even though no uplink transmission was scheduled. The grant is
 *          dropped silently and invisibly. `return -1;` — the value every other
 *          error path in this same function uses — was clearly intended.
 *          Mitigating factor: the early return happens BEFORE lockGet_ul_config()
 *          at line 676, so no half-built transmission descriptor is committed.
 * WHERE:   openair2/LAYER2/NR_MAC_UE/nr_ue_procedures.c:639-645
 *          (enclosing function starts at :594)
 * ========================================================================= */
static int nr_ue_process_dci_ul_01(NR_UE_MAC_INST_t *mac,
                                   frame_t frame,
                                   int slot,
                                   dci_pdu_rel15_t *dci,
                                   fapi_nr_dci_indication_pdu_t *dci_ind)
{
  /* ... unchanged: ~40 lines of comments listing the DCI 0_1 field layout ... */

  /* CSI_REQUEST */
  long csi_K2 = -1;
  nfapi_nr_ue_csi_payload_t csi_report = {0};
  if (dci->csi_request.nbits > 0 && dci->csi_request.val > 0)
    csi_report = nr_ue_aperiodic_csi_reporting(mac, dci->csi_request, dci->time_domain_assignment.val, &csi_K2);

  /* SRS_REQUEST */
  if (dci->srs_request.nbits != 2) {
    LOG_D(NR_MAC, "[Multi-PDSCH] DCI field mismatch (srs_request.nbits=%d), skipping garbled DCI\n", dci->srs_request.nbits);
    return NR_DCI_NONE;
  }
  if (dci->srs_request.val > 0)
    nr_ue_aperiodic_srs_scheduling(mac, dci->srs_request.val, frame, slot);

  /* ... unchanged: builds the PUSCH (uplink transmission) descriptor ... */
}


/* ============================================================================
 * [MODIFIED] The same assertion downgrade, in the DL DCI 1_1 handler
 * ----------------------------------------------------------------------------
 * WHAT:    Identical change, applied to the downlink-grant handler.
 * VANILLA: same AssertFatal.
 *   vanilla:  AssertFatal(dci->srs_request.nbits == 2, "If SUL is supported in the cell, there is an additional bit in SRS request field\n");
 *   ours:     if (dci->srs_request.nbits != 2) { LOG_D(...); return NR_DCI_NONE; }
 * WHY:     Same abandoned experiment, same reasoning, and the same wrong return
 *          value (NR_DCI_NONE == 8, caller tests `ret < 0`). Also benign as far
 *          as state corruption goes: dl_config->number_pdus++ happens at line
 *          1472, well after this early return, so a partially-populated
 *          descriptor is never published to the PHY layer.
 *          Note the two DCI formats touched — 0_1 and 1_1 — are exactly the two
 *          "full" grant formats that carry a 2-bit SRS-request field; the
 *          fallback formats 0_0 and 1_0 were left untouched.
 * WHERE:   openair2/LAYER2/NR_MAC_UE/nr_ue_procedures.c:1335-1341
 *          (enclosing function starts at :1097)
 * ========================================================================= */
static int nr_ue_process_dci_dl_11(NR_UE_MAC_INST_t *mac,
                                   frame_t frame,
                                   int slot,
                                   dci_pdu_rel15_t *dci,
                                   fapi_nr_dci_indication_pdu_t *dci_ind)
{
  /* ... unchanged: ~230 lines decoding the downlink assignment ... */

  /* SRS_REQUEST */
  if (dci->srs_request.nbits != 2) {
    LOG_D(NR_MAC, "[Multi-PDSCH] DCI field mismatch (srs_request.nbits=%d), skipping garbled DCI\n", dci->srs_request.nbits);
    return NR_DCI_NONE;
  }
  if (dci->srs_request.val > 0)
    nr_ue_aperiodic_srs_scheduling(mac, dci->srs_request.val, frame, slot);
  /* CBGTI */
  dlsch_pdu->cbgti = dci->cbgti.val;

  /* ... unchanged ... dl_config->number_pdus++ at :1472 commits the descriptor ... */
}


/* ============================================================================
 * [ADDED] Opt-in trace of the acknowledgement bits the UE transmits
 * ----------------------------------------------------------------------------
 * WHAT:    After the UE has assembled its HARQ-ACK feedback word, optionally
 *          print it. Controlled by the environment variable UCI_DEBUG; with the
 *          variable unset (the normal case) this costs one predictable branch
 *          and produces no output.
 * VANILLA: did not exist.
 * WHY:     Diagnostic scaffolding, not a feature. Glossary: every downlink
 *          transport block the UE receives must be acknowledged ("HARQ-ACK" —
 *          Hybrid ARQ acknowledgement); those ack bits are packed into a small
 *          word and sent back on PUCCH, the uplink control channel. When
 *          several blocks are outstanding, the bits are packed by a fiddly
 *          index computation (the loop just above, TS 38.213 §9.1.3) and are
 *          then bit-reversed by reverse_bits(). If the gNB and UE disagree on
 *          the packing, the gNB reads an ACK as a NACK and retransmits forever
 *          — the throughput symptom that "H#3" refers to. This block dumps
 *          both the pre- and post-reversal words plus the first four raw ack
 *          values so the two ends can be compared offline.
 *          `number_harq_feedback >= 2` keeps the trace quiet in the common
 *          single-block case where the packing is trivial.
 *          Honest notes: (1) the `static int uci_dbg` cache is not thread-safe,
 *          but the worst outcome is two threads both calling getenv(), so it is
 *          harmless; (2) it logs at LOG_W (warning) rather than LOG_D so that
 *          it survives the default log level — deliberate, but it does mean
 *          enabling UCI_DEBUG floods the warning stream; (3) ack_data[0][0..3]
 *          is printed unconditionally even when fewer than four entries are
 *          meaningful, so trailing values may be stale — fine for a debug
 *          probe, misleading if read as truth.
 * WHERE:   openair2/LAYER2/NR_MAC_UE/nr_ue_procedures.c:2519-2529
 *          (enclosing function get_downlink_ack() starts at :2342)
 * ========================================================================= */
bool get_downlink_ack(NR_UE_MAC_INST_t *mac, frame_t frame, int slot, PUCCH_sched_t *pucch)
{
  /* ... unchanged: ~170 lines counting outstanding downlink blocks and
   *     packing their ack bits into o_ACK per TS 38.213 9.1.3 ... */

  pucch->ack_payload = reverse_bits(o_ACK, number_harq_feedback);
  pucch->n_harq = number_harq_feedback;

  /* H#3 debug: log what UE actually transmits in PUCCH HARQ-ACK feedback. */
  static int uci_dbg = -1;
  if (uci_dbg < 0) {
    const char *e = getenv("UCI_DEBUG");
    uci_dbg = (e && atoi(e) > 0) ? 1 : 0;
  }
  if (uci_dbg && number_harq_feedback >= 2) {
    LOG_W(NR_MAC, "[UCI-TX] frame=%d slot=%d n_harq=%d o_ACK=0x%x ack_payload=0x%x ack_data[0]=[%d,%d,%d,%d]\n",
          frame, slot, number_harq_feedback, o_ACK, pucch->ack_payload,
          ack_data[0][0], ack_data[0][1], ack_data[0][2], ack_data[0][3]);
  }

  return (number_harq_feedback > 0);
}


/* ============================================================================
 * [ADDED] Parse and register the slice-hint MAC control element
 * ----------------------------------------------------------------------------
 * WHAT:    A new case in the UE's downlink MAC PDU parser. When the base
 *          station sends the fork's private 3-byte slice-hint control element,
 *          the UE records "slice S lives on logical channel L and is entitled
 *          to weight W" in a small table on its MAC instance. That table is
 *          what PART 2 consults every slot.
 * VANILLA: did not exist. Upstream's switch has no case for LCID 0x2E on the
 *          downlink, so vanilla falls through to
 *              default: LOG_W(MAC, "unknown lcid %02x\n", rx_lcid); break;
 *          and — because mac_len stays 0 while mac_subheader_len stays 1 — then
 *          advances the parse pointer by only 1 byte, i.e. it would go on to
 *          misparse the CE's 3 payload bytes as further sub-headers. So this
 *          case is load-bearing, not merely additive: without it the whole
 *          downlink PDU containing a hint would be mangled.
 * WHY:     This is the "slow" half of the two-sided agreement described in the
 *          file header. Recomputing the slot owner every slot (PART 2) needs
 *          three pieces of configuration that the UE cannot know on its own:
 *            - which slices exist,
 *            - which of the UE's logical channels each slice corresponds to,
 *            - each slice's policy weight (60, 30, 10).
 *          The gNB knows all three (they come from its config file). It ships
 *          them down once per bearer, piggy-backed on ordinary downlink data,
 *          using a MAC control element — a few bytes with a reserved LCID in
 *          their sub-header. The gNB-side writer is in
 *          NR_MAC_gNB/gNB_scheduler_dlsch.c:155-208.
 *
 *          Wire format (NR_MAC_CE_SLICE_HINT, 3 bytes, see APPENDIX):
 *              byte 0  SLICE_ID     the gNB's slice number
 *              byte 1  TARGET_LCID  the logical channel that slice maps to
 *              byte 2  TARGET_SLOT  <-- MISNAMED. See below.
 *
 *          HONESTY 1 — the field name lies. TARGET_SLOT and its comment in
 *          nr_mac.h still describe an earlier design in which the byte carried
 *          an absolute slot number ("(sched_frame * slots_per_frame +
 *          sched_slot) % 256", i.e. per-slot signalling). Version 8.5.0
 *          repurposed the byte to carry the slice's policy weight (max_ratio)
 *          and abandoned per-slot signalling entirely; the struct field was
 *          never renamed. Line 4154 below reads it as `weight`. Both the
 *          field name and the header comment are stale and actively
 *          misleading.
 *
 *          HONESTY 2 — LCID 0x2E is squatted, not standardised. In 3GPP TS
 *          38.321 Table 6.2.1-1, codepoint 46 is Reserved in the downlink
 *          direction (it means Sidelink BSR in the *uplink* direction, which is
 *          why the value looks familiar). This fork claims it for its own
 *          message. Consequence: a commercial off-the-shelf UE will not
 *          understand these hints, and this fork's UE would misinterpret any
 *          future standard use of 46. This is a research fork, so that is an
 *          acceptable trade, but it does mean the uplink slicing feature is
 *          fork-UE-only by construction.
 *
 *          MECHANISM, step by step:
 *
 *          (a) LCID-existence check (:4135-4147). The gNB broadcasts hints for
 *              every slice it tracks, but any given UE usually has only one or
 *              two data bearers. Registering a slice whose LCID this UE does
 *              not own would make PART 2 hand slots to a non-existent channel,
 *              silently starving the UE's real bearer. So a hint is ignored
 *              unless its TARGET_LCID appears in this UE's configured
 *              logical-channel list. (The comment credits "v8.0.0 multi-UE FDM
 *              mode" for finding this; the guard is correct regardless of how
 *              it was found.)
 *
 *          (b) Data-only filter (:4153). `target_lcid >= 4` rejects control
 *              channels; 0xFF is the gNB's "no LCID found for this slice"
 *              sentinel (gNB_scheduler_dlsch.c:159 initialises target_lcid to
 *              0xFF and leaves it there if the slice has no established
 *              bearer). Note 0xFF is already excluded by the >= 4 test only in
 *              combination with (a), so the explicit != 0xFF is belt-and-braces.
 *
 *          (c) Idempotent update (:4156-4172). A hint for a slice/LCID pair
 *              that is already registered identically returns immediately via
 *              `goto slice_reg_done` — hints are retransmitted, and re-inserting
 *              on every arrival would churn the table. Otherwise ANY existing
 *              entry matching EITHER the slice id OR the LCID is deleted first.
 *              Matching on either key matters because a PDU-session teardown
 *              and re-establishment can move a slice to a different LCID (or
 *              reuse an LCID for a different slice); keying on one field alone
 *              would leave a stale duplicate. `i--` after the shift-left is
 *              correct: it re-examines the index that the shift just refilled.
 *
 *          (d) Sorted insert (:4173-4194). The table is kept ordered by slice
 *              id. This is REQUIRED for correctness, not cosmetic: PART 2 and
 *              the gNB both index their weight arrays positionally, so the two
 *              sides must enumerate slices in the same order or they will
 *              disagree about who owns the slot. The gNB sorts by slice id at
 *              gNB_scheduler_ulsch.c:167-173; this is the matching sort.
 *
 *          HONESTY 3 — silent drop when full. The table holds 4 entries. If it
 *          is already full and a genuinely new slice arrives, step (c) deletes
 *          nothing, the `if (mac->ul_slice_count < 4)` test fails, and the hint
 *          is discarded with NO log line at all — not even a debug one, since
 *          the LOG_W is inside the accepted branch. With the 3-slice policy this
 *          is unreachable, but it is a silent failure mode.
 *
 *          HONESTY 4 — the label `slice_reg_done:` is also reached by ordinary
 *          fall-through, so the trailing LOG_D runs on every hint, accepted or
 *          deduplicated. That is presumably intended, but the label reads like
 *          an error exit and is not one.
 * WHERE:   openair2/LAYER2/NR_MAC_UE/nr_ue_procedures.c:4124-4200
 *          (enclosing function nr_ue_process_mac_pdu() starts at :3957)
 * ========================================================================= */
static void nr_ue_process_mac_pdu(NR_UE_MAC_INST_t *mac, nr_downlink_indication_t *dl_info, int pdu_id)
{
  /* ... unchanged: unpacks dl_info, handles 2-step random access ... */

  while (!done && pdu_len > 0){
    uint16_t mac_len = 0x0000;
    uint16_t mac_subheader_len = 0x0001; //  default to fixed-length subheader = 1-oct
    uint8_t rx_lcid = ((NR_MAC_SUBHEADER_FIXED *)pduP)->LCID;

    LOG_D(MAC, "[UE] LCID %d, PDU length %d\n", rx_lcid, pdu_len);
    bool ret;
    switch (rx_lcid) {

      /* ... unchanged: ~120 lines of standard MAC CE cases — timing advance,
       *     DRX, contention resolution, SCell activation, ... ... */

      case DL_SCH_LCID_SLICE_HINT:
        mac_len = sizeof(NR_MAC_CE_SLICE_HINT);
        {
          NR_MAC_CE_SLICE_HINT *hint = (NR_MAC_CE_SLICE_HINT *)(pduP + mac_subheader_len);
          uint8_t target_lcid = hint->TARGET_LCID;
          uint8_t slice_id = hint->SLICE_ID;
          // Only register hints for LCIDs that ACTUALLY exist on this UE.
          // In v8.0.0 multi-UE FDM mode, the gNB sends hints for all slices it
          // tracks, but each UE only has ONE data DRB. Without this check the
          // UE would register foreign LCIDs and the slot-modulo filter would
          // block legitimate data transmissions on the UE's own DRB.
          bool lcid_exists = false;
          for (int i = 0; i < mac->lc_ordered_list.count; i++) {
            if (mac->lc_ordered_list.array[i]
                && mac->lc_ordered_list.array[i]->lcid == target_lcid) {
              lcid_exists = true;
              break;
            }
          }
          if (!lcid_exists) {
            LOG_D(NR_MAC, "[UE][SLICING] ignoring hint slice=%d lcid=%d (LCID not configured on this UE)\n",
                  slice_id, target_lcid);
            break;
          }
          /* v8.5.0: TARGET_SLOT byte carries the slice's policy weight
           * (max_ratio) so the UE can run the same weighted slot->slice
           * mapping as the gNB. Registration dedups by slice_id AND lcid,
           * updating in place if either is re-announced (robust against
           * PDU session re-establishment changing the LCID<->slice map). */
          if (target_lcid >= 4 && target_lcid != 0xFF) {
            uint8_t weight = hint->TARGET_SLOT > 0 ? hint->TARGET_SLOT : 1;
            // Drop any stale entry that has this slice_id or this lcid
            bool changed = false;
            for (int i = 0; i < mac->ul_slice_count; i++) {
              if (mac->ul_slice_ids[i] == slice_id || mac->ul_slice_lcids[i] == target_lcid) {
                if (mac->ul_slice_ids[i] == slice_id && mac->ul_slice_lcids[i] == target_lcid
                    && mac->ul_slice_weights[i] == weight)
                  goto slice_reg_done; // identical entry already registered
                // remove stale entry (shift left)
                for (int j = i; j < mac->ul_slice_count - 1; j++) {
                  mac->ul_slice_lcids[j] = mac->ul_slice_lcids[j + 1];
                  mac->ul_slice_ids[j] = mac->ul_slice_ids[j + 1];
                  mac->ul_slice_weights[j] = mac->ul_slice_weights[j + 1];
                }
                mac->ul_slice_count--;
                changed = true;
                i--;
              }
            }
            if (mac->ul_slice_count < 4) {
              // Insert sorted by slice_id to match the gNB's sid ordering
              int pos = mac->ul_slice_count;
              for (int i = 0; i < mac->ul_slice_count; i++) {
                if (mac->ul_slice_ids[i] > slice_id) {
                  pos = i;
                  break;
                }
              }
              for (int i = mac->ul_slice_count; i > pos; i--) {
                mac->ul_slice_lcids[i] = mac->ul_slice_lcids[i - 1];
                mac->ul_slice_ids[i] = mac->ul_slice_ids[i - 1];
                mac->ul_slice_weights[i] = mac->ul_slice_weights[i - 1];
              }
              mac->ul_slice_lcids[pos] = target_lcid;
              mac->ul_slice_ids[pos] = slice_id;
              mac->ul_slice_weights[pos] = weight;
              mac->ul_slice_count++;
              LOG_W(NR_MAC, "[UE][SLICING] Registered slice %d -> LCID %d w=%d (total=%d%s)\n",
                    slice_id, target_lcid, weight, mac->ul_slice_count,
                    changed ? ", updated" : "");
            }
          }
slice_reg_done:
          LOG_D(NR_MAC, "[UE] Received UL slice hint: slice=%d target_lcid=%d\n",
                hint->SLICE_ID, hint->TARGET_LCID);
        }
        break;
      case DL_SCH_LCID_PADDING:
        done = 1;
        //  end of MAC PDU, can ignore the rest.
        break;

      /* ... unchanged: case 1 ... 32 delivers ordinary user data up to RLC,
       *     default logs "unknown lcid", then the pointer advances by
       *     (mac_subheader_len + mac_len) — which is why setting mac_len = 3
       *     at the top of our case is what keeps the parse in step. ... */
    }
    pduP += (mac_subheader_len + mac_len);
    pdu_len -= (mac_subheader_len + mac_len);
    if (pdu_len < 0)
      LOG_E(MAC, "[UE %d][%d.%d] nr_ue_process_mac_pdu, residual mac pdu length %d < 0!\n", mac->ue_id, frameP, slot, pdu_len);
  }
}


/* ############################################################################
 * #                                                                          #
 * #   PART 2  —  openair2/LAYER2/NR_MAC_UE/nr_ue_scheduler.c                 #
 * #              APPLYING THE SLICE FILTER TO THE UPLINK                     #
 * #                                                                          #
 * ############################################################################
 */


/* ============================================================================
 * [ADDED] Owner-priority slice filter with work-conserving fallback
 * ----------------------------------------------------------------------------
 * WHAT:    Before the UE divides an uplink grant among its data streams, work
 *          out which slice owns this particular slot, and — if that slice has
 *          anything to send — mark every other data stream as "no data" so the
 *          standard prioritisation loop below cannot touch them. If the owning
 *          slice is idle, do nothing and let the loop run normally.
 * VANILLA: did not exist. Upstream goes straight from select_logical_channels()
 *          into the `do { ... } while (...)` loop, dividing every grant purely
 *          by logical-channel priority and prioritised bit rate. Slot identity
 *          plays no part in vanilla's decision at all.
 * WHY:     This is the enforcement point for uplink slicing, and the reason the
 *          UE had to be modified at all (see the file header). The gNB has
 *          already decided, for this exact (frame, slot), that slice X owns the
 *          airtime — but its grant cannot say so. This block reconstructs the
 *          gNB's decision locally.
 *
 *          THE AGREEMENT MECHANISM. nr_ul_slice_index_for_slot() (reproduced in
 *          the APPENDIX) is a pure function of (frame, slot, TDD structure,
 *          weights, count). The gNB calls it in nr_ul_hard_slice_select()
 *          (gNB_scheduler_ulsch.c:175); the UE calls it here at :2472. Same
 *          inputs, same output, no negotiation, no per-slot overhead. The three
 *          inputs that could drift are handled deliberately:
 *            - the weights come from the hint CE (PART 1), so they are the
 *              gNB's own policy numbers, not a UE guess;
 *            - the slice ORDER is sorted by slice id on both sides, because the
 *              function returns a positional index;
 *            - the set of slices is "those with an established data bearer" on
 *              both sides — the gNB filters on dl_sl_info[lcid].sid, the UE on
 *              "hint arrived and LCID exists". This equivalence is the fragile
 *              part of the design: it holds only as long as hints for
 *              established bearers actually get through.
 *
 *          WHY NOT JUST slot % N. An earlier revision did exactly that. It was
 *          replaced for two reasons, both visible in the APPENDIX code. First,
 *          slot % N ignores the weights, so 60/30/10 would come out 33/33/33.
 *          Second, in TDD ("Time Division Duplex" — uplink and downlink take
 *          turns on one frequency, on a repeating pattern of slots) only some
 *          slot indices are usable for uplink at all. If the uplink slots sit
 *          at, say, indices 7, 8, 17, 18 of every 20, then slot % 3 hits a
 *          biased subset of residues and one slice can be starved permanently.
 *          nr_ul_slice_index_for_slot() therefore indexes uplink slots by their
 *          RANK among uplink-capable slots, which is fair for any TDD pattern.
 *
 *          `mac->ul_slice_count >= 2`: with zero or one registered slice there
 *          is nothing to isolate, so the whole block is skipped and the UE
 *          behaves exactly like vanilla. This is what keeps the fork usable as
 *          a normal UE when slicing is not configured.
 *
 *          WORK-CONSERVING FALLBACK, and why it exists. Strictly enforcing
 *          "only the owner may transmit" is the textbook definition of hard
 *          isolation, and it was the original behaviour. It deadlocked. The
 *          reason is worth stating because it is the single most instructive
 *          finding in the UE-side work: the layer above MAC, RLC in
 *          Acknowledged Mode ("RLC AM" — the reliable, retransmitting mode used
 *          for TCP traffic), maintains a sliding window that only advances when
 *          the peer's STATUS reports get through. Those status reports travel
 *          on the same logical channel as the data. Under a strict filter, a
 *          slice that had exhausted its slot share could not send its own
 *          status reports either, so its window never advanced, so it never
 *          again had data the scheduler considered sendable — a permanent
 *          wedge, observed after saturating runs. The fix is the
 *          `owner_has_data` test: the owner is checked FIRST and always wins
 *          its slot, but an EMPTY owner does not waste the slot. That is the
 *          classic work-conserving weighted scheduler, and it preserves the
 *          guarantee (the owner is never pre-empted) while removing the
 *          starvation (idle airtime is reused).
 *          UL_STRICT_ISOLATION=1 restores the deadlocking behaviour, which is
 *          only useful for reproducing the measurement.
 *
 *          HONESTY 1 — the first comment block contradicts the code it
 *          introduces. Lines 2463-2464 say "TRUE hard isolation: if the owning
 *          slice has no data, no other data LCID is served this slot". That is
 *          precisely what the code does NOT do by default; the second comment
 *          (:2477-2482) describes the actual behaviour. The first comment is
 *          stale text from the pre-fallback revision and should be read as
 *          describing UL_STRICT_ISOLATION=1 only.
 *
 *          HONESTY 2 — the two sides are asymmetric, deliberately or not. The
 *          gNB's own comment at gNB_scheduler_ulsch.c:134-135 states "No
 *          fallback — if the owning slice has no data, the UE sends nothing on
 *          data LCIDs that slot (true hard isolation)". The UE no longer
 *          honours that. In practice this is safe — the gNB's grant is an upper
 *          bound on bytes, not an instruction about which bearer to drain, so a
 *          UE that fills an otherwise-wasted slot with a different bearer's data
 *          does not violate anything the gNB asserted — but the gNB comment is
 *          now wrong about its peer, and anyone reasoning from it will
 *          mis-predict the measured ratios (they will be closer to the policy
 *          under load and looser when a slice idles).
 *
 *          HONESTY 3 — the `slice_idx < 0` fallback at :2474-2475 is described
 *          as "should not happen", and for a real uplink grant it genuinely
 *          cannot: nr_ul_slice_index_for_slot() only returns -1 for a
 *          non-uplink slot or malformed inputs, and this function is only
 *          reached when the UE holds a grant. If it ever did fire, `slot %
 *          count` would silently reintroduce the un-weighted, TDD-unfair
 *          mapping that the whole rework existed to remove — a quiet
 *          correctness regression rather than a visible error. A LOG_E would be
 *          more honest than a silent downgrade.
 *
 *          HONESTY 4 — the filter mutates mac_ce_info.lcids_data_status[] in
 *          place rather than filtering the candidate array. That is what makes
 *          the do/while terminate correctly (its continuation condition calls
 *          get_dataavailability_buffers() over the same array), but it does
 *          mean the "does this channel have data" flag no longer means what its
 *          name says once the filter has run: it means "has data AND is allowed
 *          to send this slot".
 * WHERE:   openair2/LAYER2/NR_MAC_UE/nr_ue_scheduler.c:2457-2503
 *          (enclosing function nr_ue_get_sdu() starts at :2416)
 * ========================================================================= */
static uint8_t nr_ue_get_sdu(NR_UE_MAC_INST_t *mac,
                             int CC_id,
                             frame_t frame,
                             slot_t slot,
                             uint8_t gNB_index,
                             uint8_t *ulsch_buffer,
                             const uint32_t buflen,
                             int tx_power,
                             int P_CMAX,
                             bool *BSRsent)
{
  NR_UE_MAC_CE_INFO mac_ce_info;

  /* ... unchanged: runs the buffer-status-report procedure, then
   *     nr_ue_get_sdu_mac_ce_pre() fills mac_ce_info — in particular
   *     mac_ce_info.lcids_data_status[], one bool per logical channel,
   *     "does this channel have anything queued in RLC". ... */

  nr_lcordered_info_t *lcids_bj_pos[mac->lc_ordered_list.count];
  int avail_lcids_count = select_logical_channels(mac, lcids_bj_pos);

  /* Deterministic weighted UL slice hard isolation (v8.5.0).
   * nr_ul_slice_index_for_slot() is the SAME function the gNB scheduler
   * uses over the same (frame, slot, weights) inputs, so both sides agree
   * on the slot's owning slice without per-slot signalling. Weights come
   * from the slice-hint MAC CE (policy max_ratio), so UL slot shares track
   * the policy ratios like the DL scheduler.
   * TRUE hard isolation: if the owning slice has no data, no other data
   * LCID is served this slot (control LCIDs < 4 always pass). */
  int8_t hard_filter_lcid = -1;
  if (mac->ul_slice_count >= 2) {
    static int ul_strict = -1;
    if (ul_strict < 0) {
      const char *e = getenv("UL_STRICT_ISOLATION");
      ul_strict = (e && atoi(e) > 0) ? 1 : 0;
    }
    int slice_idx = nr_ul_slice_index_for_slot(frame, slot, &mac->frame_structure,
                                               mac->ul_slice_weights, mac->ul_slice_count);
    if (slice_idx < 0)
      slice_idx = slot % mac->ul_slice_count; // defensive fallback, should not happen
    uint8_t target_lcid = mac->ul_slice_lcids[slice_idx];
    /* Owner-priority isolation: the slot's owning LCID always wins its slot.
     * Default (work-conserving): if the owner has NO buffered data, other
     * data LCIDs may use the slot — this keeps RLC AM status exchange and
     * TCP alive on all bearers (a strict no-fallback filter deadlocks RLC
     * AM windows after saturating runs). UL_STRICT_ISOLATION=1 restores
     * the strict behaviour (owner-or-nothing). */
    bool owner_has_data = false;
    for (int i = 0; i < avail_lcids_count; i++) {
      int lc = lcids_bj_pos[i]->lcid;
      if (lc == target_lcid && mac_ce_info.lcids_data_status[lcid_buffer_index(lc)]) {
        owner_has_data = true;
        break;
      }
    }
    if (owner_has_data || ul_strict) {
      hard_filter_lcid = target_lcid;
      // Mark non-owner data LCIDs unavailable so the LCP loop terminates properly
      for (int i = 0; i < avail_lcids_count; i++) {
        int lc = lcids_bj_pos[i]->lcid;
        if (lc >= 4 && lc != hard_filter_lcid)
          mac_ce_info.lcids_data_status[lcid_buffer_index(lc)] = false;
      }
    }
    LOG_D(NR_MAC, "[UE][SLICING] %d.%d: owner LCID %d (idx=%d/%d) %s\n",
          frame, slot, target_lcid, slice_idx, mac->ul_slice_count,
          owner_has_data ? "strict" : (ul_strict ? "strict-empty" : "fallback-open"));
  }

  /* -- execution continues into the LCP loop, next region -- */


/* ============================================================================
 * [ADDED] Per-channel guard inside the prioritisation loop
 * ----------------------------------------------------------------------------
 * WHAT:    Inside the standard loop that walks logical channels in priority
 *          order, skip any data channel that is not the slot's owner.
 * VANILLA: did not exist — vanilla goes straight from computing `idx` to the
 *          "skip if no data" test.
 * WHY:     Makes the intent explicit at the point of use: whatever else is
 *          true, a non-owning data channel does not get bytes in an owned slot.
 *          The `lcid >= 4` clause is what lets control traffic through
 *          unconditionally — signalling (LCIDs 1-3) is low-rate and must never
 *          be starved, or the radio link itself breaks.
 *
 *          HONESTY — this guard is, strictly speaking, REDUNDANT. The previous
 *          region already forced lcids_data_status[] to false for exactly the
 *          same set of channels (every lc >= 4 in lcids_bj_pos[] other than the
 *          owner), and the very next statement skips any channel whose
 *          lcids_data_status[] is false. Nothing between the two re-raises the
 *          flag: fill_mac_sdu() only ever clears it. So this `continue` can
 *          never be the reason a channel is skipped. It is defensive
 *          double-locking, and it costs one comparison per channel per pass. It
 *          is kept here because it documents the rule at the place the rule
 *          matters — and because it would become load-bearing if anyone ever
 *          changed the masking loop above to a non-mutating form.
 * WHERE:   openair2/LAYER2/NR_MAC_UE/nr_ue_scheduler.c:2526-2529
 * ========================================================================= */

  // multiplex in the order of highest priority
  do {
    /*
      go until there is space availabile in the MAC PDU and there is data available in RLC buffers of active logical channels
    */
    uint num_lcids_same_priority = 0;
    uint count_same_priority_lcids = 0;

    // variable used to store the total bytes read from rlc for each lcid
    uint32_t lcids_bytes_tot[NR_MAX_NUM_LCID] = {0};

    for (uint id = 0; id < avail_lcids_count; id++) {
      /*
  loop over all logical channels in the order of priority. As stated in TS138.321 Section 5.4.3.1, in the first run, only
  prioritized number of bytes are taken out from the corresponding RLC buffers of all active logical channels and if there is
  still space availble in the MAC PDU, then from the next run all the remaining data from the higher priority logical channel
  is placed in the MAC PDU before going on to next high priority logical channel
      */
      int lcid = lcids_bj_pos[id]->lcid;
      int idx = lcid_buffer_index(lcid);

      // UL slice hard isolation: only serve the assigned slice's LCID
      if (hard_filter_lcid >= 0 && lcid >= 4 && lcid != hard_filter_lcid) {
        continue;
      }

      // skip the logical channel if no data in the buffer initially or the data in the buffer was zero because it was written in to
      // MAC PDU
      if (!mac_ce_info.lcids_data_status[idx]) {
        continue;
      }

      /* ... unchanged: equal-priority accounting, then repeated fill_mac_sdu()
       *     calls that pull bytes from RLC into the outgoing MAC PDU ... */
    }

    mac_ce_info.lcp_allocation_counter++;
  } while (mac_ce_info.end_for_tailer - mac_ce_info.cur_ptr > sizeof(NR_MAC_SUBHEADER_LONG)
           && get_dataavailability_buffers(avail_lcids_count, lcids_bj_pos, mac_ce_info.lcids_data_status));

  /* ... unchanged: appends the buffer-status-report control elements and pads
   *     the remainder of the transport block ... */

  return mac_ce_info.num_sdus > 0; // success if we got at least one sdu
}


/* ############################################################################
 * #                                                                          #
 * #   APPENDIX  —  [REFERENCE] definitions that live in OTHER files          #
 * #                                                                          #
 * #   Reproduced verbatim because PARTS 1 and 2 cannot be understood without  #
 * #   them. They are annotated in full in their own files' outputs and are    #
 * #   NOT counted in this file's 4 [ADDED] / 2 [MODIFIED] region total.       #
 * #                                                                          #
 * ############################################################################
 */

/* ----------------------------------------------------------------------------
 * [REFERENCE] The wire format and its LCID codepoint.
 * From: openair2/LAYER2/NR_MAC_COMMON/nr_mac.h:158-164 and :383 (both [ADDED]
 * by the fork). Note again that TARGET_SLOT no longer holds a slot number —
 * since v8.5.0 it holds the slice's policy weight, and both the field name and
 * the comment beside it are stale.
 * ------------------------------------------------------------------------- */
// Custom MAC CE: UL slice hint (gNB -> UE)
// Contains slice ID (for logging) and target LCID (for LCP filtering)
typedef struct {
  uint8_t SLICE_ID;    // Slice ID (informational)
  uint8_t TARGET_LCID; // LCID to prioritize for UL (0xFF = drain all)
  uint8_t TARGET_SLOT;  // (sched_frame * slots_per_frame + sched_slot) % 256
} __attribute__((__packed__)) NR_MAC_CE_SLICE_HINT;

#define DL_SCH_LCID_SLICE_HINT                     0x2E  // Custom: UL slice hint (reserved LCID 46)

/* ----------------------------------------------------------------------------
 * [REFERENCE] The UE's stored slice table — the state PART 1 writes and PART 2
 * reads. From: openair2/LAYER2/NR_MAC_UE/mac_defs.h:631-635, inside
 * NR_UE_MAC_INST_t (the fork [ADDED] these five lines). Zeroed at UE MAC
 * creation in main_ue_nr.c:142-145, so a UE that never receives a hint has
 * ul_slice_count == 0 and behaves exactly like vanilla.
 * ------------------------------------------------------------------------- */
  // Persistent UL slice config (registered via MAC CE from gNB)
  int8_t ul_slice_count;       // Number of registered slice LCIDs (0 = no slicing)
  uint8_t ul_slice_lcids[4];   // LCIDs for each slice, sorted by slice_id
  uint8_t ul_slice_ids[4];     // Corresponding slice IDs (for sorted insertion)
  uint8_t ul_slice_weights[4]; // Policy weights (max_ratio) carried in the hint CE

/* ----------------------------------------------------------------------------
 * [REFERENCE] DEAD FIELD, worth knowing about. The fork also [ADDED] a per
 * logical-channel slice id at mac_defs.h:475 —
 *     uint8_t slice_id;  // Slice ID for this LC (for UL slice hint filtering)
 * — and assigns it during bearer setup at config_ue.c:1062-1066 using the
 * hard-coded rule "DRB N -> slice N+1". Nothing anywhere in the UE ever READS
 * it. It is write-only dead code, superseded by the ul_slice_ids[] table above,
 * which learns the real mapping from the gNB instead of assuming one. It is
 * listed here so nobody mistakes it for part of the live mechanism.
 * ------------------------------------------------------------------------- */

/* ----------------------------------------------------------------------------
 * [REFERENCE] THE SHARED FUNCTION — the heart of the "both sides agree without
 * signalling" design. From: openair2/LAYER2/NR_MAC_COMMON/nr_mac_common.c:
 * 4972-5032 ([ADDED] by the fork). Declared in nr_mac_common.h:339 so it links
 * into BOTH the gNB binary and the UE binary. Called from exactly two places:
 *   gNB: gNB_scheduler_ulsch.c:175 (nr_ul_hard_slice_select)
 *   UE:  nr_ue_scheduler.c:2472    (PART 2 above)
 *
 * Reading it: the first loop assigns this slot its RANK among the frame's
 * uplink-capable slots (that is the TDD-fairness fix); the middle block divides
 * the weights by their GCD, so 60/30/10 becomes 6/3/1 and the repeating pattern
 * is 10 slots long instead of 100 — short bursts, less jitter; the final block
 * turns the global position `pos` into a slice index by walking the cumulative
 * weights. Being a pure function of its arguments is the entire point: identical
 * arguments on two machines give identical answers with no message exchanged.
 * ------------------------------------------------------------------------- */
/* === UL slicing: shared deterministic weighted slot->slice mapping ===
 * Called by BOTH the gNB UL scheduler and the UE LCP filter with identical
 * inputs, so the per-slot slice assignment agrees on both sides without any
 * per-slot signalling.
 *
 * (frame, slot) must be the PUSCH frame/slot. The mapping indexes UL-capable
 * slots by their rank inside the frame (fair for any TDD pattern, unlike a
 * raw slot%N which skews when UL slots sit at fixed indices). Weights are
 * reduced by their GCD so bursts stay short (60/30/10 -> 6/3/1).
 *
 * Returns index in [0,num) of the slice owning this slot, or -1 if the slot
 * is not UL-capable or inputs are invalid. */
static int ul_slice_gcd(int a, int b)
{
  while (b) {
    int t = a % b;
    a = b;
    b = t;
  }
  return a > 0 ? a : 1;
}

int nr_ul_slice_index_for_slot(int frame, int slot, const frame_structure_t *fs, const uint8_t *weights, int num)
{
  if (num < 1 || !fs || fs->numb_slots_frame <= 0)
    return -1;

  int rank = -1, k = 0;
  for (int s = 0; s < fs->numb_slots_frame; s++) {
    if (fs->frame_type == TDD && !is_ul_slot(s, fs))
      continue;
    if (s == slot)
      rank = k;
    k++;
  }
  if (rank < 0 || k == 0)
    return -1;

  int w[8];
  int g = 0;
  for (int i = 0; i < num && i < 8; i++) {
    w[i] = weights[i] > 0 ? weights[i] : 1;
    g = ul_slice_gcd(g > 0 ? g : w[i], w[i]);
  }
  int sumw = 0;
  for (int i = 0; i < num && i < 8; i++) {
    w[i] /= g;
    sumw += w[i];
  }
  if (sumw <= 0)
    return -1;

  uint32_t pos = ((uint32_t)frame * (uint32_t)k + (uint32_t)rank) % (uint32_t)sumw;
  int cum = 0;
  for (int i = 0; i < num && i < 8; i++) {
    cum += w[i];
    if ((int)pos < cum)
      return i;
  }
  return num - 1;
}

/* ============================================================================
 * END. Summary of the UE-side contribution in one paragraph:
 *
 * The UE learns, once per bearer, which of its logical channels belongs to
 * which slice and what that slice is worth (PART 1, a 3-byte control element on
 * a squatted LCID codepoint). Thereafter, on every uplink grant, it recomputes
 * the owning slice for that exact slot using a pure function that the base
 * station runs identically (APPENDIX), and refuses to spend the grant on any
 * other data channel — unless the owner has nothing queued, in which case the
 * slot is given away rather than wasted (PART 2). The result is that the base
 * station's uplink slicing policy survives the one hop where the base station
 * has no direct control, at a signalling cost of three bytes per bearer setup
 * and zero bytes per slot.
 * ========================================================================= */
