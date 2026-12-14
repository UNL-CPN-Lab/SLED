/* ============================================================================
 * ANNOTATED FORK SOURCE
 *   file:     openair2/LAYER2/NR_MAC_COMMON/nr_mac_common.c
 *   fork:     /home/workstation/Documents/RAN_Research/oai-slicing/ran/as-built/openairinterface5g
 *             (gNB scheduler v8.5.0, network-slicing research fork)
 *   vanilla:  /home/workstation/Documents/RAN_Research/vanilla-oai-baseline
 *             (upstream OpenAirInterface 2.4.0, commit 5a339d66)
 * ----------------------------------------------------------------------------
 * WHAT THIS FILE IS IN OAI
 *   nr_mac_common.c is the shared MAC helper library for 5G New Radio: ~4970
 *   lines of stateless lookup tables and pure functions transcribed from the
 *   3GPP specifications (buffer-status-report tables from TS 38.321, control-
 *   channel and time-allocation tables from TS 38.213/38.214, timing constants
 *   such as get_delta_for_k2()). It is deliberately dependency-light, and it is
 *   the ONE MAC source file that CMake compiles into both radio endpoints:
 *
 *       add_library(MAC_NR_COMMON
 *                   ${OPENAIR2_DIR}/LAYER2/NR_MAC_COMMON/nr_mac_common.c ...)
 *
 *   MAC_NR_COMMON is linked into the base station binary (nr-softmodem, the
 *   "gNB") and into the handset binary (nr-uesoftmodem, the "UE"). That
 *   dual-compilation property is the entire reason the fork's centrepiece
 *   function lives here and not in the scheduler.
 *
 * WHAT THE FORK CHANGED IN THIS FILE, OVERALL
 *   Nothing upstream was edited or deleted. The whole delta is 62 lines
 *   appended at the end of the file (vanilla 4970 lines -> fork 5032 lines;
 *   `diff -u` produces a single hunk at EOF):
 *
 *     - ul_slice_gcd()                 - a 9-line greatest-common-divisor helper
 *     - nr_ul_slice_index_for_slot()   - THE CENTREPIECE. Given a radio frame
 *                                        number, a slot number, the cell's
 *                                        uplink/downlink time pattern and a
 *                                        list of per-slice weights, it returns
 *                                        which slice owns that uplink slot.
 *                                        Pure, stateless, lock-free, identical
 *                                        on both sides of the radio link.
 *
 *   The public declaration lives in the sibling header (also fork-added):
 *     openair2/LAYER2/NR_MAC_COMMON/nr_mac_common.h:334-339
 *
 *   SUMMARY COUNT:  3 [ADDED] regions, 0 [MODIFIED] regions.
 *   (0 modified is worth stating plainly: this file is purely additive, so
 *   there is no upstream behaviour here that the fork can have broken.)
 *
 * ----------------------------------------------------------------------------
 * FIVE-MINUTE 5G VOCABULARY (everything you need to read the rest of this file)
 *
 *   slot          The radio's unit of scheduling. Time is chopped into 10 ms
 *                 "radio frames", each frame into a fixed number of slots. The
 *                 count depends on the "numerology" (subcarrier spacing): at
 *                 the 30 kHz spacing this deployment uses, a frame holds 20
 *                 slots of 0.5 ms each.
 *   frame / SFN   System Frame Number: a 10-bit counter of 10 ms frames. It
 *                 wraps 1023 -> 0 every 10.24 s. (See honesty note H4.)
 *   DL / UL       Downlink = base station to handset. Uplink = handset to base
 *                 station. Slicing the downlink is easy: the base station owns
 *                 that direction outright. The uplink is the hard case, below.
 *   TDD           Time Division Duplex: uplink and downlink share ONE frequency
 *                 and take turns on a fixed repeating pattern, e.g. "7 slots
 *                 downlink, 1 mixed, 2 uplink" every 5 ms. Consequence: only
 *                 certain slot indices can ever carry uplink data.
 *   FDD           Frequency Division Duplex: uplink and downlink use separate
 *                 frequencies, so EVERY slot can carry uplink.
 *   mixed slot    Under TDD, a slot split symbol-wise between the two
 *                 directions. It counts as uplink-capable if it contains at
 *                 least one uplink symbol.
 *   PUSCH         Physical Uplink Shared Channel: where handset user data
 *                 actually travels. "The PUSCH slot" = the future slot a
 *                 handset has been granted for transmission.
 *   grant         The base station's permission slip: "you, handset X, may send
 *                 N bytes in slot S". Crucially it grants BYTES, not content.
 *   logical
 *   channel /     A per-bearer queue inside the handset's MAC layer, identified
 *   LCID          by a small integer. LCIDs 0-3 are signalling/control; LCIDs
 *                 >= 4 carry user data and are what this fork maps onto slices.
 *   LCP           Logical Channel Prioritisation: the 3GPP-defined procedure by
 *                 which the HANDSET decides which of its logical channels get
 *                 to fill a grant. The spec puts this decision on the handset.
 *   MAC CE        MAC Control Element: a tiny in-band control message piggy-
 *                 backed on data. The fork uses a custom "slice hint" CE to
 *                 tell the handset which LCID belongs to which slice, and each
 *                 slice's weight.
 *   slice         The thing this fork is about: a virtual network sharing one
 *                 radio, guaranteed a share of capacity. Policy here is
 *                 60/30/10 across three slices.
 *
 * ----------------------------------------------------------------------------
 * THE PROBLEM THIS FILE SOLVES, IN ONE PARAGRAPH
 *   The base station can slice the downlink unilaterally - it decides every
 *   downlink byte. The uplink it cannot, because of the grant/LCP split above:
 *   the base station grants a number of bytes, but 3GPP gives the HANDSET the
 *   choice of which logical channel fills them. So a base station that decides
 *   "slot 47 belongs to slice B" achieves nothing unless the handset reaches
 *   the same conclusion. There are two ways to make that happen: signal the
 *   decision per slot (there is no standard field for it, and inventing one
 *   costs airtime on every single slot), or have both ends independently
 *   compute the SAME deterministic function of information they already share.
 *   The fork chose the second. nr_ul_slice_index_for_slot() is that function,
 *   placed in the only MAC file both binaries compile, so the two processes -
 *   on two different machines, with no message between them - always agree.
 *   Zero per-slot signalling overhead.
 * ========================================================================= */


/* ---------------------------------------------------------------------------
 * CONTEXT ANCHOR: the last vanilla function in the file. Everything the fork
 * added is appended after this closing brace, at line 4971 onward.
 * ------------------------------------------------------------------------ */

int get_j_for_k2(int mu)
{
  // 38.214 Table 6.1.2.1.1-4: Definition of value j
  int j_table[] = {1, 1, 2, 3, 11, 21};
  AssertFatal(mu >= 0 && mu < sizeofArray(j_table), "Invalid numerology %d\n", mu);
  return j_table[mu];
}

/* ============================================================================
 * [ADDED] Design-rationale comment for the shared uplink slot->slice mapping
 * ----------------------------------------------------------------------------
 * WHAT:    A block comment stating the contract of the function below: both
 *          radio endpoints call it with identical inputs and therefore reach
 *          identical conclusions about which slice owns a given uplink slot,
 *          with no message exchanged. It also names the two design tricks -
 *          ranking uplink slots rather than using raw arithmetic on the slot
 *          number, and reducing the weights by their greatest common divisor.
 * VANILLA: Did not exist. Upstream OAI has no concept of network slicing in
 *          the MAC scheduler at all, so it has no notion of a slot "belonging"
 *          to anyone; the uplink scheduler simply serves handsets by priority
 *          and channel quality.
 * WHY:     The correctness of the whole uplink-slicing scheme rests on an
 *          unwritten agreement between two separately-built binaries. If a
 *          later maintainer "optimises" this function on one side only, or
 *          changes the weight ordering on one side only, the two ends silently
 *          disagree and uplink traffic is mis-attributed with no error
 *          anywhere. The comment is the only thing enforcing that contract -
 *          there is no shared test, no version handshake, no assertion.
 * WHERE:   openair2/LAYER2/NR_MAC_COMMON/nr_mac_common.c:4972-4983
 * ========================================================================= */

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

/* ============================================================================
 * [ADDED] ul_slice_gcd() - greatest common divisor, iterative Euclid
 * ----------------------------------------------------------------------------
 * WHAT:    Textbook Euclidean algorithm returning gcd(a, b), except that it
 *          never returns zero: a zero result is coerced to 1.
 * VANILLA: Did not exist. Upstream OAI has no GCD helper anywhere in the MAC.
 * WHY:     Slice weights arrive as policy percentages - 60, 30, 10 - which sum
 *          to 100. Used raw, that would make the assignment cycle 100 slots
 *          long, and because the mapping hands out one contiguous run per
 *          slice, the 10% slice would get 10 slots in a row and then wait 90.
 *          Dividing all weights by their GCD (here 10) yields 6/3/1: the exact
 *          same long-run proportions - GCD division is exact by construction,
 *          it introduces no rounding whatsoever - but a cycle of 10 instead of
 *          100, so the smallest slice waits 9 uplink opportunities instead of
 *          90. See the WALKTHROUGH at the end of this file for the full
 *          arithmetic and the millisecond figures.
 *
 *          The `a > 0 ? a : 1` guard exists so the caller's `w[i] /= g` can
 *          never divide by zero, which would be an immediate crash of the base
 *          station. In practice g cannot reach 0 because the caller forces
 *          every weight to at least 1 before feeding it in, so this is
 *          belt-and-braces - see honesty note H2.
 *
 *          `static` keeps it file-local: it is an implementation detail of the
 *          function below, not part of the cross-endpoint contract.
 * WHERE:   openair2/LAYER2/NR_MAC_COMMON/nr_mac_common.c:4984-4992
 * ========================================================================= */

static int ul_slice_gcd(int a, int b)
{
  while (b) {
    int t = a % b;
    a = b;
    b = t;
  }
  return a > 0 ? a : 1;
}

/* ============================================================================
 * [ADDED] nr_ul_slice_index_for_slot() - THE CENTREPIECE
 * ----------------------------------------------------------------------------
 * WHAT:    A pure function: given (frame number, slot number, the cell's
 *          uplink/downlink time pattern, an array of slice weights, and how
 *          many slices there are), it returns the array index of the slice
 *          that owns that uplink slot - or -1 if the slot cannot carry uplink
 *          at all. No state, no globals, no locks, no allocation. Same inputs
 *          always produce the same output, in any process, on any machine.
 *
 * VANILLA: Did not exist, and could not have: upstream OAI 2.4.0 has no slices
 *          in the MAC scheduler. Its uplink scheduler picks handsets by
 *          priority and radio conditions and lets each handset's own LCP fill
 *          the grant however it likes.
 *
 * WHY:     This is the synchronisation primitive that makes uplink slicing work
 *          without signalling. Both endpoints already know, independently and
 *          exactly:
 *            - the frame and slot of the upcoming transmission (the base
 *              station because it issued the grant; the handset because it
 *              received it),
 *            - the cell's uplink/downlink time pattern (broadcast in system
 *              information at cell setup - the handset must know it to receive
 *              anything at all),
 *            - the per-slice weights (base station from its own policy config;
 *              handset from the "slice hint" MAC control element).
 *          Feed the same three things into the same function and both ends
 *          compute the same owner. The base station then schedules that slice
 *          and the handset fills the grant from that slice's logical channel.
 *          Cost on the air: zero bits.
 *
 *          The two non-obvious design decisions inside are:
 *
 *          (a) IT RANKS UPLINK-CAPABLE SLOTS RATHER THAN USING slot % N.
 *              Under TDD, uplink slots sit at FIXED indices inside every
 *              frame. On this deployment (30 kHz spacing, 20 slots per frame,
 *              a 5 ms repeating pattern of 7 downlink + 1 mixed + 2 uplink)
 *              the only uplink-capable indices are {7, 8, 9, 17, 18, 19}.
 *              Indices 0-6 and 10-16 NEVER carry uplink. A naive
 *              `slot % num_slices` therefore samples only a fixed subset of
 *              residues and the shares come out wrong - catastrophically so
 *              with the real 6/3/1 weights, where it starves the 60% slice to
 *              exactly zero. Worked arithmetic in WALKTHROUGH (a) below.
 *              Instead the loop walks the frame counting uplink-capable slots
 *              and asks "which uplink opportunity is this, the 0th, 1st, 2nd
 *              ...?" That rank advances by exactly one per usable slot no
 *              matter where the usable slots physically sit, so the weighted
 *              cycle is swept evenly under ANY TDD pattern - and under FDD too,
 *              where every slot is uplink-capable and rank degenerates to the
 *              slot number itself.
 *
 *          (b) IT DIVIDES THE WEIGHTS BY THEIR GCD.
 *              60/30/10 becomes 6/3/1. Identical long-run shares, cycle length
 *              100 -> 10, worst-case wait for the smallest slice 90 uplink
 *              opportunities -> 9. Worked arithmetic and the latency numbers in
 *              WALKTHROUGH (b) below.
 *
 * WHERE:   openair2/LAYER2/NR_MAC_COMMON/nr_mac_common.c:4994-5032
 *
 * CALLED FROM (both verified in the fork tree):
 *   base station: openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_ulsch.c:175, inside
 *                 nr_ul_hard_slice_select(), which is invoked at
 *                 gNB_scheduler_ulsch.c:2908 with (next->f, next->s) - the
 *                 frame and slot of the PUSCH occasion being granted.
 *   handset:      openair2/LAYER2/NR_MAC_UE/nr_ue_scheduler.c:2472, inside
 *                 nr_ue_get_sdu(), called at nr_ue_scheduler.c:2694 with
 *                 (frame_tx, slot_tx) - the frame and slot it is transmitting
 *                 in. Same instant, same numbers, independently derived.
 *
 * TYPES USED (defined in common/utils/nr/nr_common.h:154-160 and
 *             openair2/LAYER2/NR_MAC_COMMON/nr_mac_common_tdd.c:233):
 *   frame_structure_t   { period_cfg, numb_slots_frame, numb_slots_period,
 *                         numb_period_frame, frame_type } - the cell's
 *                         uplink/downlink time pattern. numb_slots_frame is an
 *                         int8_t (max 80 slots per frame in OAI).
 *   is_ul_slot(s, fs)   true if slot s can carry uplink: unconditionally true
 *                         under FDD; under TDD true for a full uplink slot or
 *                         a mixed slot containing at least one uplink symbol.
 *
 * HOW IT WORKS, STAGE BY STAGE
 *   (Fork line numbers. The body below is reproduced byte-for-byte, so it
 *   carries no explanatory comments of mine - they are all here instead.)
 *
 *   GATE, lines 4996-4997
 *       `if (num < 1 || !fs || fs->numb_slots_frame <= 0) return -1;`
 *       The numb_slots_frame test also catches a frame structure that has not
 *       been configured yet - a zeroed struct during cell bring-up, before
 *       system information is applied. Returning -1 makes the caller fall back
 *       to un-sliced behaviour instead of dividing by zero further down.
 *
 *   STAGE 1 - rank the slot, lines 4999-5008
 *       The loop walks every slot of the frame, skipping those that cannot
 *       carry uplink. On exit `rank` is the 0-based position of `slot` among
 *       the frame's uplink-capable slots (-1 if `slot` is not one of them),
 *       and `k` is the TOTAL count of uplink-capable slots per frame. `k` is
 *       reused in stage 3 as the per-frame stride so the counter runs
 *       continuously across frame boundaries rather than restarting every
 *       10 ms. This is trick (a) - see WALKTHROUGH (a) for why `slot % N`
 *       fails here. The `fs->frame_type == TDD &&` half of the test is
 *       redundant - honesty note H1.
 *
 *   STAGE 2 - reduce the weights, lines 5010-5022
 *       Each weight is first floored at 1, so a mis-configured 0% slice still
 *       gets a turn instead of being divided into oblivion. `g` accumulates
 *       the running greatest common divisor across all weights, then every
 *       weight is divided by it and `sumw` becomes the cycle length. This is
 *       trick (b): 60/30/10 -> g = 10 -> {6,3,1}, sumw = 10 instead of 100.
 *       Both the `g > 0 ? g : w[i]` seed and ul_slice_gcd()'s zero guard are
 *       redundant here - honesty note H2.
 *
 *   STAGE 3 - place it on the cycle, line 5024
 *       `frame * k + rank` is a running count of uplink opportunities since
 *       frame 0; modulo `sumw` it becomes a position on the repeating weight
 *       cycle. Computed in uint32_t to avoid any signed-overflow question.
 *       Not truly monotonic across the system-frame-number wrap - note H4.
 *
 *   STAGE 4 - position to slice index, lines 5025-5031
 *       A cumulative-threshold scan: with w = {6,3,1}, positions 0-5 belong to
 *       slice 0, 6-8 to slice 1, and 9 to slice 2. Note that this gives each
 *       slice ONE CONTIGUOUS RUN per cycle rather than interleaving them,
 *       which is exactly why stage 2's reduction matters so much, and why a
 *       coprime weight set stays lumpy - note H5. The trailing
 *       `return num - 1;` on line 5031 is unreachable - note H3.
 * ========================================================================= */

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
 * WALKTHROUGH - the two clever details, with real numbers
 * ----------------------------------------------------------------------------
 * Reference deployment for all arithmetic below, taken from the fork's
 * configs/config4-ota-multi-upf-tdm/gnb.conf:
 *
 *   subcarrier spacing 30 kHz  ->  20 slots per 10 ms frame, 0.5 ms per slot
 *   TDD period 5 ms            ->  10 slots per period, 2 periods per frame
 *   pattern per period         ->  7 downlink slots, 1 mixed slot (6 downlink
 *                                  + 4 uplink symbols), 2 uplink slots
 *
 *   Uplink-capable slot indices in a frame: 7, 8, 9, 17, 18, 19.
 *   Hence k = 6 uplink opportunities per 10 ms frame, i.e. one every ~1.67 ms
 *   on average. Slice policy: A = 60%, B = 30%, C = 10%.
 *
 * ----------------------------------------------------------------------------
 * (a) WHY RANK, NOT slot % N
 *
 *   After the GCD reduction the weights are {6,3,1}, sumw = 10, and the
 *   cumulative table is:
 *
 *       position 0 1 2 3 4 5 | 6 7 8 | 9
 *       slice    A A A A A A | B B B | C
 *
 *   Take the naive approach - use the raw slot number, `slot % 10`, as the
 *   position. The only slots that ever ask are the uplink-capable ones:
 *
 *       slot  7 -> pos 7 -> slice B
 *       slot  8 -> pos 8 -> slice B
 *       slot  9 -> pos 9 -> slice C
 *       slot 17 -> pos 7 -> slice B
 *       slot 18 -> pos 8 -> slice B
 *       slot 19 -> pos 9 -> slice C
 *
 *   Result: B gets 4 of every 6 uplink slots (67%), C gets 2 (33%), and slice
 *   A - the 60% slice, the largest one in the policy - gets ZERO uplink slots,
 *   forever. Not skewed: completely starved. Positions 0-6 are unreachable
 *   because no uplink slot index is ever congruent to them mod 10 under this
 *   TDD pattern.
 *
 *   The failure is not specific to these weights. Even a trivial two-slice
 *   50/50 split via `slot % 2` gives {7,8,9,17,18,19} -> {1,0,1,1,0,1}, i.e.
 *   67/33. Whenever the uplink slot indices are not equidistributed modulo the
 *   cycle length, raw modulo arithmetic skews - and TDD guarantees they are
 *   not, because uplink slots are clustered at the end of each period.
 *
 *   Now the fork's approach - rank within the frame:
 *
 *       slot  7 -> rank 0        slot 17 -> rank 3
 *       slot  8 -> rank 1        slot 18 -> rank 4
 *       slot  9 -> rank 2        slot 19 -> rank 5
 *
 *   and the running counter is `frame * k + rank` with k = 6, so consecutive
 *   uplink opportunities produce consecutive counter values across frame
 *   boundaries too:
 *
 *       ... frame 3 slots 7,8,9,17,18,19 -> 18,19,20,21,22,23
 *           frame 4 slots 7,8,9,17,18,19 -> 24,25,26,27,28,29 ...
 *
 *   Modulo sumw = 10 this sweeps 0,1,2,...,9,0,1,... in order, so over any 10
 *   consecutive uplink opportunities slice A gets exactly 6, B exactly 3, C
 *   exactly 1 - the policy, exactly, and independently of where the TDD pattern
 *   happens to place its uplink slots. Change the pattern to 4 uplink slots per
 *   period, or switch the cell to FDD, and the shares stay 60/30/10; only k
 *   changes.
 *
 * ----------------------------------------------------------------------------
 * (b) WHY DIVIDE BY THE GCD
 *
 *   The weights come from policy as percentages, so they sum to 100. Because
 *   stage 4 assigns one contiguous run per slice, the unreduced cycle looks
 *   like this:
 *
 *       positions   0 ... 59 | 60 ... 89 | 90 ... 99
 *       slice          A     |     B     |     C
 *
 *   Slice C transmits on 10 consecutive uplink opportunities and then waits 90
 *   before its next turn. gcd(60,30,10) = 10, so the fork divides through:
 *
 *       positions   0 1 2 3 4 5 | 6 7 8 | 9
 *       slice           A       |   B   | C
 *
 *   Slice C now transmits on 1 opportunity and waits 9. The long-run share is
 *   bit-for-bit identical - dividing every weight by a COMMON divisor leaves
 *   the ratios exactly 60:30:10, with no remainder and no rounding, which is
 *   what makes this optimisation free rather than an approximation.
 *
 *   Cycle length:      100 uplink opportunities -> 10.
 *   Worst-case wait:    90 uplink opportunities ->  9. A 10x improvement.
 *
 *   In milliseconds, two ways of counting, both honest:
 *     - Counting one opportunity per 0.5 ms slot (the FDD case, where every
 *       slot is uplink-capable): 90 x 0.5 ms = 45 ms starvation gap, reduced to
 *       9 x 0.5 ms = 4.5 ms.
 *     - On the actual TDD pattern above, uplink opportunities arrive every
 *       ~1.67 ms, so the same 10x shrink runs ~150 ms -> ~15 ms.
 *   Either way the qualitative point is the same and is the reason this matters
 *   in practice: tens of milliseconds during which a slice cannot send a single
 *   uplink byte is long enough to inflate TCP round-trip estimates, trigger
 *   spurious retransmit timers, stall an RLC acknowledgement window and visibly
 *   judder a video or telemetry stream. A handful of milliseconds sits inside
 *   one round trip and is invisible to the application.
 *
 * ----------------------------------------------------------------------------
 * HONESTY NOTES - dead code, redundancy, and unguarded assumptions
 *
 *   H1. The `fs->frame_type == TDD &&` guard in stage 1 is redundant.
 *       is_ul_slot() (nr_mac_common_tdd.c:233) already returns true
 *       unconditionally when frame_type == FDD, so `!is_ul_slot(s, fs)` can
 *       never be true under FDD and the extra test never changes the outcome.
 *       It saves a function call per slot; harmless either way.
 *
 *   H2. Two redundancies in stage 2:
 *       - `g > 0 ? g : w[i]` is unnecessary. ul_slice_gcd(0, x) already returns
 *         x (first iteration: t = 0 % x = 0, a = x, b = 0, loop exits), so a
 *         plain `g = ul_slice_gcd(g, w[i]);` seeded at g = 0 gives an identical
 *         result.
 *       - ul_slice_gcd()'s `a > 0 ? a : 1` can never fire from this call site,
 *         because every w[i] has already been floored at 1, so the running gcd
 *         is always >= 1. It is defensive only.
 *
 *   H3. `return num - 1;` on the last line is unreachable dead code. `pos` is a
 *       modulo-sumw value so pos <= sumw - 1, and `cum` reaches exactly sumw on
 *       the final counted weight, so the `(int)pos < cum` test is guaranteed to
 *       fire inside the loop. Worse, if it ever DID fire with num > 8 it would
 *       return an index outside the weights the function actually considered.
 *       Harmless today, misleading tomorrow.
 *
 *   H4. The system frame number wraps 1023 -> 0 every 10.24 s, so the counter
 *       `frame * k + rank` is not truly monotonic - it restarts. Unless sumw
 *       divides 1024 * k, the cycle position jumps at that wrap. For this
 *       deployment (k = 6, sumw = 10): 1024 * 6 = 6144, and 6144 mod 10 = 4, so
 *       once every 10.24 seconds the sequence skips 4 positions and one cycle
 *       comes out slightly uneven. The effect on long-run share is negligible
 *       (a handful of slots in 20 000), but it is real and it is not documented
 *       anywhere in the fork.
 *
 *   H5. Contiguous runs, not an interleave. Within a cycle each slice is served
 *       in one unbroken block (AAAAAA BBB C), not spread out (ABABAC...). A
 *       weighted round-robin or Bresenham/deficit interleave would give the same
 *       shares with the minimum possible burstiness and would not depend on the
 *       weights sharing a factor. The GCD trick is a cheaper stand-in that
 *       happens to work very well for round-number policies - but it is only as
 *       good as the GCD. Policy weights of 61/29/10 have gcd 1, so the cycle
 *       stays 100 long and the smallest slice is back to a 90-opportunity wait
 *       with no warning to the operator. Nothing in the code or config
 *       validation flags that cliff edge.
 *
 *   H6. The fixed `int w[8]` and the `i < 8` clamps silently ignore slices past
 *       the eighth: they would be excluded from the GCD and from sumw, and
 *       could never be selected. No assert, no log. Current callers cannot
 *       trigger it (the base station's collection loop stops at 8 in
 *       gNB_scheduler_ulsch.c:146, and the handset's arrays
 *       ul_slice_lcids[4]/ul_slice_weights[4] in NR_MAC_UE/mac_defs.h:632-635
 *       cap it at 4), but the function's signature accepts any `num` and
 *       trusts `weights` to have that many entries - if a handset ever passed
 *       num > 4 it would read past its own 4-byte array.
 *
 *   H7. The two ends do not treat the -1 return identically. The base station
 *       skips the handset entirely (gNB_scheduler_ulsch.c:176-177), honouring
 *       the contract. The handset substitutes `slot % mac->ul_slice_count`
 *       (nr_ue_scheduler.c:2475, commented "defensive fallback, should not
 *       happen") - which is precisely the raw-modulo scheme this function
 *       exists to replace, and would reintroduce the skew of section (a). It
 *       should be unreachable, since a slot the handset is transmitting in is
 *       by definition uplink-capable, but if it ever runs the two ends diverge
 *       silently.
 *
 *   H8. The comment above nr_ul_hard_slice_select() in the base-station
 *       scheduler (gNB_scheduler_ulsch.c:134-135) still claims "No fallback -
 *       if the owning slice has no data, the UE sends nothing on data LCIDs
 *       that slot (true hard isolation)". The handset no longer behaves that
 *       way: since the owner-priority rework it is work-conserving by default
 *       and only enforces owner-or-nothing when the environment variable
 *       UL_STRICT_ISOLATION is set (nr_ue_scheduler.c:2466-2499). The two ends
 *       still agree on WHO OWNS the slot - which is what this file computes -
 *       but the base station's comment misdescribes what happens when the owner
 *       has nothing to send. Detail belongs to those files' annotations; noted
 *       here because it is the same shared contract.
 * ========================================================================= */
