/* ============================================================================
 * config_and_ce.annotated.c
 * ANNOTATED FORK DIFF - "configuration + the new air-interface message"
 * ----------------------------------------------------------------------------
 * This is a READING AID, not compilable code. Every code fragment below is
 * copied verbatim from the fork; the comment blocks around them are new.
 *
 * FORK    (ours, gNB scheduler v8.5.0):
 *   /home/workstation/Documents/RAN_Research/oai-slicing/ran/as-built/openairinterface5g
 * VANILLA (upstream OAI 2.4.0, commit 5a339d66):
 *   /home/workstation/Documents/RAN_Research/vanilla-oai-baseline
 *
 * ----------------------------------------------------------------------------
 * WHAT THESE FILES ARE IN OAI
 * ----------------------------------------------------------------------------
 * openair2/GNB_APP/gnb_config.c
 *   The gNB's ("5G base station") start-up configuration reader. It parses the
 *   libconfig text file (gnb.conf) that the operator writes and pushes the
 *   values into the running data structures of each layer. The function of
 *   interest, RCconfig_nr_macrlc(), configures the MAC/RLC layer - the piece
 *   that decides, every 0.5 ms, which user gets to transmit on the radio.
 *
 * openair2/GNB_APP/MACRLC_nr_paramdef.h
 *   A pure table file: it declares the *names, types and defaults* of every key
 *   that may appear in the MACRLCs = ( { ... } ) section of gnb.conf, plus the
 *   integer index by which C code fetches each parsed value. A new config key
 *   cannot exist without a row here, so it is included even though the task
 *   nominally covers gnb_config.c - it is the other half of "the SliceConf key".
 *
 * openair2/LAYER2/NR_MAC_COMMON/nr_mac.h
 *   Shared gNB+UE header describing the on-the-wire format of MAC-layer
 *   messages. In 5G, the MAC layer can piggyback tiny control messages, called
 *   MAC Control Elements ("MAC CEs"), inside an ordinary data transmission.
 *   Each CE is identified by a 6-bit tag called an LCID (Logical Channel ID)
 *   carried in a 1-byte subheader in front of it. 3GPP TS 38.321 Table 6.2.1-1
 *   fixes the meaning of every LCID value; a handful are marked "reserved".
 *   This header is where OAI transcribes that table into #defines and C structs.
 *
 * ----------------------------------------------------------------------------
 * WHAT THE FORK CHANGED, OVERALL
 * ----------------------------------------------------------------------------
 * Two things, and they are of very different natures.
 *
 * (1) CONFIGURATION (gnb_config.c + MACRLC_nr_paramdef.h).
 *     Vanilla OAI's MAC scheduler has no notion of a "slice". It reads the
 *     operator's slice identifiers (snssaiList) only to advertise them to the
 *     core network and to the CU over F1/NG signalling - the scheduler itself
 *     never sees them. The fork adds a start-up block that (a) reads a new
 *     gnb.conf key `SliceConf` pointing at a JSON policy file, (b) re-reads the
 *     same snssaiList the signalling code already reads, and (c) builds the
 *     scheduler's own slice table: slice 0 = "default/unassigned", slices
 *     1..N = one per snssaiList entry, in config-file order, each carrying a
 *     capacity policy (min/max/dedicated percentage) loaded from the JSON.
 *     Everything else in the fork's scheduler keys off this table; in
 *     particular the whole uplink slicing path is gated on `dl_num_slice > 1`,
 *     so this ~48-line block is the on/off switch for the entire feature.
 *
 * (2) A NEW AIR-INTERFACE MESSAGE (nr_mac.h).
 *     A custom 3-byte MAC Control Element, NR_MAC_CE_SLICE_HINT, sent
 *     gNB -> UE on a *reserved* LCID (0x2E = 46). This is not a local software
 *     structure: it is a real protocol extension, extra bytes transmitted over
 *     the radio that no standards-compliant device would understand. It tells
 *     the handset which of its logical channels belongs to which slice and, in
 *     v8.5.0, how much of the capacity that slice is entitled to, so the handset
 *     can independently compute the same uplink slot ownership schedule that
 *     the base station computed. Interoperability consequence: this fork's gNB
 *     only interworks fully with this fork's UE (see block 8).
 *
 * ----------------------------------------------------------------------------
 * SUMMARY OF REGIONS ANNOTATED HERE
 * ----------------------------------------------------------------------------
 *   [ADDED]     8 regions   (1 in MACRLC_nr_paramdef.h - four one-line inserts
 *                            grouped; 5 in gnb_config.c; 2 in nr_mac.h)
 *   [MODIFIED]  0 regions
 *
 * Both files changed by pure insertion: `diff -u` against vanilla shows no
 * deleted or rewritten upstream line in either file. That is deliberate - the
 * slicing feature is bolted on at the end of the MACRLC configuration loop and
 * as new entries at the end of existing tables, so a vanilla config file still
 * boots this binary unchanged (with slicing simply inactive).
 *
 * A 5G glossary sufficient to read the rest of this file:
 *   S-NSSAI  - the standard 5G slice identifier: an 8-bit Slice/Service Type
 *              (SST, e.g. 1 = enhanced mobile broadband) plus an optional
 *              24-bit Slice Differentiator (SD). 0xffffff means "no SD".
 *   LCID     - Logical Channel ID, 6 bits. Values 0-3 are control channels;
 *              4 and up are user-data channels (one per data bearer). Values
 *              in the 0x21-0x3F range on the downlink instead tag MAC CEs.
 *   MAC CE   - a small fixed-size control message the MAC layer inserts into a
 *              transmission, ahead of the user data. Costs 1 subheader byte
 *              plus the CE payload.
 *   DRB      - Data Radio Bearer: one user-data flow between UE and network.
 *              Each DRB occupies one LCID and belongs to exactly one S-NSSAI.
 *   slot     - the scheduling quantum on the radio, here 0.5 ms.
 * ========================================================================= */


/* ############################################################################
 * PART 1 - openair2/GNB_APP/MACRLC_nr_paramdef.h
 * The declaration of the new gnb.conf key. Four one-line inserts.
 * ######################################################################### */

/* ============================================================================
 * [ADDED] The `SliceConf` config key: name, descriptor row, index, check row
 * ----------------------------------------------------------------------------
 * WHAT:    Declares a new optional string key `SliceConf` inside the MACRLCs
 *          block of gnb.conf. Its value is a filesystem path to a JSON file
 *          holding the per-slice capacity policy. Four separate one-line
 *          additions are needed because OAI's config framework keeps the key
 *          name, the parse descriptor, the numeric index and the value-checker
 *          in four parallel tables that must stay index-aligned.
 * VANILLA: Did not exist. Upstream's MACRLCs block ends at `stats_max_ue`
 *          (index 42); there is no slicing key anywhere in vanilla OAI.
 * WHY:     The slice *identities* (which slices exist) come from the standard
 *          snssaiList, but the slice *policy* (what share of the radio each one
 *          gets) is not part of any OAI config schema. Rather than invent a
 *          dozen new libconfig keys, the fork points at an external JSON file
 *          whose shape mirrors the O-RAN "rrmPolicyRatio" object, so the policy
 *          can be swapped between experiment runs without touching gnb.conf.
 *          A concrete deployed value, from configs/config4-ota-multi-upf-tdm:
 *              SliceConf = "/opt/oai-gnb/etc/slice_policy.json";
 *          and that file's contents (the 60/30/10 split):
 *              { "rrmPolicyRatio": [
 *                  { "sst":1,          "min_ratio":0,  "max_ratio":10 },
 *                  { "sst":1, "sd":1,  "min_ratio":60, "max_ratio":60 },
 *                  { "sst":1, "sd":8,  "min_ratio":30, "max_ratio":30 },
 *                  { "sst":1, "sd":3,  "min_ratio":10, "max_ratio":10 } ] }
 *          NOTE the operational footgun: the key is optional with default NULL,
 *          so commenting it out does not fail the boot - it silently produces a
 *          gNB with slices declared but every policy left at max_ratio=100,
 *          i.e. no isolation at all. This has bitten the project before; the
 *          "no-slicing control run" is produced exactly this way, on purpose.
 * WHERE:   openair2/GNB_APP/MACRLC_nr_paramdef.h:83, :156, :203, :252
 * ========================================================================= */
#define CONFIG_STRING_MACRLC_STATS_MAX_UE                  "stats_max_ue"
#define CONFIG_STRING_MACRLC_SLICE_CONF                "SliceConf"

/* ... unchanged ... */

/* Parse descriptor: no help string, no flags, parsed as a string, default NULL.
 * This row is appended as the LAST entry of MACRLCPARAMS_DESC.            */
  {CONFIG_STRING_MACRLC_STATS_MAX_UE,                HLP_MACRLC_STATS_MAX_UE,  0, .iptr=NULL,   .defintval=8,               TYPE_INT,     0}, \
  {CONFIG_STRING_MACRLC_SLICE_CONF,                  NULL,                     0, .strptr=NULL, .defstrval=NULL,            TYPE_STRING,  0}, \
}

/* ... unchanged ... */

/* The index by which C code retrieves the parsed value; must equal this key's
 * position in MACRLCPARAMS_DESC.                                           */
#define MACRLC_STATS_MAX_UE_IDX                                42
#define MACRLC_SLICE_CONF_IDX                                  43

/* ... unchanged ... */

/* Value-checker table, also index-aligned: `.s5 = { NULL }` means "accept any
 * value, no range check". A missing row here is a compile-time assert.     */
  { .s5 = { NULL } }, \
  { .s5 = { NULL } }, /* SliceConf */ \
}


/* ############################################################################
 * PART 2 - openair2/GNB_APP/gnb_config.c
 * Building the scheduler's slice table at start-up. All five regions below sit
 * consecutively at the tail of the per-MACRLC-instance configuration loop, just
 * before the call that hands the finished config to the PHY.
 * ######################################################################### */

/* --- Placement context (all vanilla, shown so the reader can locate things) --
 * `RC` is OAI's global "RAN Context"; RC.nrmac[j] is MAC instance j. There is
 * normally exactly one (j == 0). All five [ADDED] regions are inside this loop.
 */
void RCconfig_nr_macrlc(configmodule_interface_t *cfg)
{
  int j = 0;

  /* ... unchanged: parses GNBs, MACRLCs, RUs, BWPs, HARQ, beamforming ... */

    for (j = 0; j < RC.nb_nr_macrlc_inst; j++) {
      RC.nb_nr_mac_CC[j] = *(MacRLC_ParamList.paramarray[j][MACRLC_CC_IDX].iptr);

      /* ... unchanged: ~120 lines of midhaul addresses, BLER/MCS targets,
       *     HARQ round limits, PRB blacklist, analog beam weights ...      */

/* ============================================================================
 * [ADDED] Read the slice policy file path out of gnb.conf
 * ----------------------------------------------------------------------------
 * WHAT:    Pulls the `SliceConf` string declared in Part 1 out of the parsed
 *          MACRLCs section and stores a private copy on the MAC instance. The
 *          file is not opened here - only the path is remembered.
 * VANILLA: Did not exist. `gNB_MAC_INST` has no SliceConfigFile member upstream
 *          (the field is a fork addition in nr_mac_gNB.h:1101).
 * WHY:     The policy file must be read *after* the slice list exists, because
 *          loading it means matching each JSON entry against a slice's S-NSSAI.
 *          So configuration is split: remember the path now, use it at the end
 *          of this block (see block 6). The triple guard
 *          `slice_conf && *slice_conf && strlen(*slice_conf) > 0` is because the
 *          key is optional: OAI leaves the pointer-to-pointer valid but the
 *          string NULL/empty when the operator omitted the key, and in that
 *          case SliceConfigFile stays NULL and slicing runs with default (i.e.
 *          unconstrained) policies.
 * WHERE:   openair2/GNB_APP/gnb_config.c:1659-1664
 * ========================================================================= */
      // Slice configuration initialization
      char **slice_conf = MacRLC_ParamList.paramarray[j][MACRLC_SLICE_CONF_IDX].strptr;
      if (slice_conf && *slice_conf && strlen(*slice_conf) > 0) {
        RC.nrmac[j]->SliceConfigFile = strdup(*slice_conf);
        LOG_I(GNB_APP, "SliceConfigFile: %s\n", RC.nrmac[j]->SliceConfigFile);
      }

/* ============================================================================
 * [ADDED] Re-parse the standard snssaiList to learn which slices exist
 * ----------------------------------------------------------------------------
 * WHAT:    Builds the config path string "gNBs.[0].plmn_list.[0]" and asks the
 *          config framework for the list of S-NSSAI entries underneath it. The
 *          count of entries determines how many slices the scheduler will
 *          track: one per entry, plus one implicit default slice.
 * VANILLA: The *parsing* exists upstream (identical GET_PARAMS_LIST call in the
 *          static helper set_snssai_config(), gnb_config.c:99-118 of vanilla),
 *          but its result is used only to fill F1AP/NGAP "served cell"
 *          signalling - i.e. to tell the core network and the CU which slices
 *          this cell supports. Vanilla never gives the MAC scheduler a slice
 *          list, and `gNB_MAC_INST` upstream has no dl_num_slice / SL_info.
 * WHY:     Reuses the operator's existing, standards-defined slice declaration
 *          instead of inventing a parallel one, so a slice is defined in exactly
 *          one place. From configs/config4-ota-multi-upf-tdm/gnb.conf:
 *              snssaiList = ( { sst = 1; },
 *                             { sst = 1; sd = 0x000001; },
 *                             { sst = 1; sd = 0x000008; },
 *                             { sst = 1; sd = 0x000003; } );
 *          giving num_configured_slices = 4 and dl_num_slice = 5.
 *          `dl_num_slice` is the master switch for the feature: the uplink
 *          slicing preprocessor is wrapped in `if (nr_mac->dl_num_slice > 1)`
 *          (gNB_scheduler_ulsch.c:2904), so an empty/absent snssaiList leaves
 *          dl_num_slice == 1 and every slicing path in the fork is bypassed.
 * HONESTY: The gNB index and the PLMN index are both hardcoded to 0, while the
 *          enclosing loop iterates over MACRLC instance `j`. With more than one
 *          MACRLC instance every instance would be handed the slice set of
 *          gNB 0 / PLMN 0; slices declared on a second PLMN are invisible to the
 *          scheduler. Harmless in this project (num_gnbs is asserted == 1
 *          upstream at line 1407 and all configs use a single PLMN) but it is a
 *          latent limitation, not a considered design.
 * WHERE:   openair2/GNB_APP/gnb_config.c:1666-1677
 * ========================================================================= */
      // Get S-NSSAI count from config for slice initialization
      char slice_snssaistr[MAX_OPTNAME_SIZE * 2 + 8];
      snprintf(slice_snssaistr, sizeof(slice_snssaistr), "%s.[%i].%s.[%i]", GNB_CONFIG_STRING_GNB_LIST, 0, GNB_CONFIG_STRING_PLMN_LIST, 0);
      GET_PARAMS_LIST(SliceSNSSAIParamList,
                      SliceSNSSAIParams,
                      GNBSNSSAIPARAMS_DESC,
                      GNB_CONFIG_STRING_SNSSAI_LIST,
                      slice_snssaistr,
                      SNSSAIPARAMS_CHECK);

      int num_configured_slices = SliceSNSSAIParamList.numelt;
      RC.nrmac[j]->dl_num_slice = num_configured_slices + 1;  // +1 for default slice 0

/* ============================================================================
 * [ADDED] Create the slice table and its slice 0 ("everything unassigned")
 * ----------------------------------------------------------------------------
 * WHAT:    Initialises the MAC instance's slice container and allocates entry
 *          0, a catch-all slice used for any traffic that does not map to a
 *          declared S-NSSAI. Its policy is left wide open (max_ratio = 100).
 * VANILLA: Did not exist. NR_Slices_t, NR_slice_info_t and
 *          NR_slice_prb_policy_t are all fork-added types (nr_mac_gNB.h:602-629)
 *          and `SL_info` is a fork-added member of gNB_MAC_INST.
 * WHY:     Not every logical channel belongs to a slice. Signalling channels
 *          (LCID 1-3: RRC control, attach, handover) and any data bearer whose
 *          S-NSSAI does not match a declared slice must still be schedulable, or
 *          the UE could never even connect. Slice 0 is that home. It is
 *          deliberately unrestricted: the scheduler's credit accounting treats
 *          "slice 0" as exempt rather than as a competitor for the 60/30/10
 *          budget, so control signalling is never starved by a policy.
 *          The three policy percentages mean:
 *            dedicated_ratio - share of radio resources reserved exclusively,
 *                              usable by nobody else even when this slice is idle
 *            min_ratio       - guaranteed floor when this slice has traffic
 *            max_ratio       - ceiling; also the field the fork reuses as the
 *                              slice's relative "weight" (see blocks 6 and 7)
 * HONESTY: `pthread_mutex_init(&SL_info->mutex, NULL)` initialises a lock that
 *          is never taken anywhere in the fork - grepping the whole tree finds
 *          exactly this one reference to SL_info.mutex. It is dead code: the
 *          slice list is written once at start-up and afterwards only read, so
 *          the lock was never needed, but the struct member and this init call
 *          remain and could mislead a reader into thinking the list is mutable
 *          at runtime. It is not (there is no runtime slice add/remove path).
 * WHERE:   openair2/GNB_APP/gnb_config.c:1679-1689
 * ========================================================================= */
      // Initialize slice list
      NR_Slices_t *SL_info = &RC.nrmac[j]->SL_info;
      pthread_mutex_init(&SL_info->mutex, NULL);

      // Slice 0: default slice (for UEs without slice assignment)
      SL_info->list[0] = (NR_slice_info_t *)calloc(1, sizeof(NR_slice_info_t));
      SL_info->list[0]->sid = 0;
      SL_info->list[0]->spolicy.dedicated_ratio = 0;
      SL_info->list[0]->spolicy.min_ratio = 0;
      SL_info->list[0]->spolicy.max_ratio = 100;
      LOG_I(GNB_APP, "Initialized default slice 0 (max_ratio=100)\n");

/* ============================================================================
 * [ADDED] One slice per snssaiList entry, numbered 1..N in config-file order
 * ----------------------------------------------------------------------------
 * WHAT:    Allocates one slice record per declared S-NSSAI, copies the SST and
 *          SD into it, assigns it a small integer slice id (sid), seeds a
 *          permissive default policy, and NULL-terminates the array.
 * VANILLA: Did not exist.
 * WHY:     The rest of the scheduler works with a compact `sid` (0..N), not with
 *          the 32-bit S-NSSAI, because sid indexes fixed-size per-slice arrays
 *          (credit counters, byte budgets, statistics) in the hot scheduling
 *          path. The S-NSSAI is kept alongside it purely as the join key: when
 *          a data bearer is set up, gNB_scheduler_dlsch.c:852-855 walks this
 *          list comparing the bearer's (sst, sd) against each slice's and
 *          records the winning sid against that bearer's LCID. That LCID->sid
 *          map is what the whole per-slice accounting - and the slice-hint CE in
 *          Part 3 - is built on.
 *          The sid ordering is therefore *positional*: sid is the 1-based index
 *          of the entry in gnb.conf, NOT a function of SST/SD. Reordering
 *          snssaiList renumbers the slices (the JSON policy still follows,
 *          because it matches on SST/SD, but every log line and every stats
 *          column changes meaning).
 *          The permissive seed values matter: if the operator supplies no
 *          SliceConf, or the JSON omits a slice, that slice keeps
 *          min=0/max=100/dedicated=0, which the scheduler reads as "unlimited".
 *          Slices exist but nothing is enforced.
 * HONESTY: Three real defects, none of which fire in this project's configs:
 *          (1) No bound check against MAX_NUM_SLICE (8, nr_mac_gNB.h:101).
 *              `list` is `NR_slice_info_t *list[MAX_NUM_SLICE + 1]`, i.e. 9
 *              pointers, indices 0..8. With 8 declared S-NSSAIs the loop fills
 *              indices 1..8 and then the NULL-terminator write below lands on
 *              list[9] - one past the end of the array, corrupting whatever
 *              follows SL_info in gNB_MAC_INST. Upstream's equivalent helper
 *              does assert (`AssertFatal(num_ssi < max_num_ssi, ...)`); this
 *              copy dropped the assert. Safe only because every config used
 *              here declares 3-4 slices.
 *          (2) `nssai.sd` is assigned from the raw config value with no
 *              `sd <= 0xffffff` assert (vanilla has one). The range checker in
 *              SNSSAIPARAMS_CHECK covers it, so this is belt-without-braces.
 *          (3) The calloc'd records are never freed and there is no re-entry
 *              guard; calling RCconfig_nr_macrlc() twice would leak the whole
 *              list. It is only ever called once, at boot.
 * WHERE:   openair2/GNB_APP/gnb_config.c:1691-1705
 * ========================================================================= */
      // Initialize configured slices from S-NSSAI
      for (int s = 0; s < num_configured_slices; s++) {
        SL_info->list[s + 1] = (NR_slice_info_t *)calloc(1, sizeof(NR_slice_info_t));
        SL_info->list[s + 1]->sid = s + 1;
        SL_info->list[s + 1]->nssai.sst = *SliceSNSSAIParamList.paramarray[s][GNB_SLICE_SERVICE_TYPE_IDX].uptr;
        SL_info->list[s + 1]->nssai.sd = *SliceSNSSAIParamList.paramarray[s][GNB_SLICE_DIFFERENTIATOR_IDX].uptr;
        // Default policy values - will be overridden by SliceConf JSON
        SL_info->list[s + 1]->spolicy.dedicated_ratio = 0;
        SL_info->list[s + 1]->spolicy.min_ratio = 0;
        SL_info->list[s + 1]->spolicy.max_ratio = 100;
        LOG_I(GNB_APP, "Initialized slice %d: SST=%d SD=%d\n",
              s + 1, SL_info->list[s + 1]->nssai.sst, SL_info->list[s + 1]->nssai.sd);
      }
      SL_info->list[num_configured_slices + 1] = NULL;  // NULL-terminate the list
      LOG_I(GNB_APP, "Slice initialization complete: %d slices configured\n", RC.nrmac[j]->dl_num_slice);

/* ============================================================================
 * [ADDED] Apply the JSON policy over the freshly built slice list
 * ----------------------------------------------------------------------------
 * WHAT:    One call, at the very end of the configuration block: open the
 *          SliceConf JSON remembered in block 2 and overwrite each slice's
 *          min/max/dedicated percentages.
 * VANILLA: Did not exist; the function itself is fork-added
 *          (gNB_scheduler_dlsch.c:735, declared in mac_proto.h:60).
 * WHY:     Ordering. Policies are matched to slices by S-NSSAI, so the slice
 *          records must already carry their SST/SD - hence this call comes after
 *          block 5, not next to the path read in block 2. What the callee does,
 *          summarised so this file stands alone:
 *            - returns immediately if SliceConfigFile is NULL/empty (the
 *              "declared but unenforced" case described above);
 *            - reads the "rrmPolicyRatio" array; for each element matches
 *              (sst, sd) against every slice and copies in min/max/dedicated.
 *              A JSON element with no "sd" defaults to 0xffffff, which is
 *              exactly the default the config framework gives a gnb.conf entry
 *              written as `{ sst = 1; }`, so the "no SD" slice matches naturally;
 *            - clamps nonsense (dedicated > min, min > max) with a warning;
 *            - if the min_ratios or dedicated_ratios sum above 100% it does not
 *              refuse to start - it logs a warning and resets ALL of them to 0,
 *              i.e. a typo in the policy file yields a silently unsliced gNB.
 *              Worth knowing when a run comes back with no isolation.
 *          Note this loads the policy for BOTH directions despite living in a
 *          function named for the downlink: the uplink scheduler reads the same
 *          max_ratio values, and it is max_ratio (not min_ratio) that the fork
 *          uses as each slice's relative weight - which is what gets shipped to
 *          the handset by the MAC CE in Part 3.
 * WHERE:   openair2/GNB_APP/gnb_config.c:1706
 * ========================================================================= */
      nr_update_slice_policy(j);

      // triggers also PHY initialization in case we have L1 via FAPI
      nr_mac_config_scc(RC.nrmac[j], scc, &config);
    } //  for (j=0;j<RC.nb_nr_macrlc_inst;j++)

  /* ... unchanged: DU cell info, SIBs, F1 setup ... */
}


/* ############################################################################
 * PART 3 - openair2/LAYER2/NR_MAC_COMMON/nr_mac.h
 * THE PROTOCOL EXTENSION. Two small additions, but this is the part that leaves
 * the machine: extra bytes on the radio, on an LCID codepoint 3GPP marks
 * reserved. Read the [ADDED] notes below before treating this as a detail.
 * ######################################################################### */

/* --- Placement context (vanilla): the fork's struct is appended immediately
 *     after the last standard MAC CE struct in this group. --------------- */

// single Entry PHR MAC CE
// TS 38.321 ch. 6.1.3.8
typedef struct {
  uint8_t PH: 6;    // octet 1 [5:0]
  uint8_t R1: 2;    // octet 1 [7:6]
  uint8_t PCMAX: 6; // octet 2 [5:0]
  uint8_t R2: 2;    // octet 2 [7:6]
} __attribute__ ((__packed__)) NR_SINGLE_ENTRY_PHR_MAC_CE;

/* ============================================================================
 * [ADDED] NR_MAC_CE_SLICE_HINT - a custom 3-byte MAC Control Element
 * ----------------------------------------------------------------------------
 * WHAT:    The on-the-wire layout of a brand-new control message the base
 *          station sends to the handset, piggybacked on ordinary downlink data.
 *          Three bytes: which slice this is about, which of the handset's
 *          logical channels carries that slice, and - since v8.5.0 - that
 *          slice's policy weight.
 * VANILLA: Did not exist, and could not: every struct around it in this header
 *          is a transcription of a table in 3GPP TS 38.321 (each carries its
 *          "ch. 6.1.3.x" citation). This one has no citation because there is
 *          no clause to cite. It is an invention of this fork.
 * WHY:     Uplink slicing has a chicken-and-egg problem that downlink slicing
 *          does not. On the downlink the base station holds all the data and can
 *          simply choose whose packets to send, so policy is enforced entirely
 *          in the gNB. On the uplink the *handset* holds the data, and when the
 *          gNB grants it airtime, the handset alone decides which of its own
 *          logical channels to empty into that grant. Standard 5G gives the gNB
 *          no way to say "this particular grant is for your video slice" - the
 *          only per-channel controls in the standard (prioritised bit rate,
 *          logical channel priority) are static, configured at bearer setup, and
 *          cannot express "slice B owns the next slot". So a gNB that carefully
 *          hands out uplink slots 60/30/10 gets its policy destroyed by a
 *          handset that fills every slot from whichever queue is longest.
 *          This CE closes the loop: the gNB tells the handset the slice->LCID
 *          mapping and the slice weights; the handset then runs
 *          nr_ul_slice_index_for_slot() - the *same* function, in shared
 *          common code, that the gNB runs - and so computes, slot by slot,
 *          the identical answer to "whose slot is this?" without further
 *          signalling. Enforcement becomes cooperative and deterministic
 *          rather than advisory.
 *          Cost on air: 3 bytes plus a 1-byte subheader = 4 bytes, and the
 *          downlink scheduler explicitly reserves those 4 bytes when a hint is
 *          pending (gNB_scheduler_dlsch.c:1320). It is sent only to UEs that
 *          have more than one data bearer, and cleared once transmitted, so it
 *          is a few bytes per slice change, not per slot.
 * HONESTY: The comments inside this struct are STALE and now actively wrong -
 *          they were not updated when the field was repurposed in v8.5.0:
 *          - "TARGET_SLOT ... (sched_frame * slots_per_frame + sched_slot) % 256"
 *            describes what an earlier version put here: an absolute slot number
 *            naming one specific slot the hint applied to. In v8.5.0 the byte
 *            carries the slice's policy weight (its max_ratio, 1..255) instead.
 *            The gNB writes it as `slice_weight` (gNB_scheduler_dlsch.c:187-201)
 *            and the UE reads it as `weight` (nr_ue_procedures.c:4148-4154).
 *            The field name is now a lie; only the comment above the assignment
 *            in the .c files tells the truth. This is the single most confusing
 *            thing in the fork's protocol code.
 *          - "SLICE_ID ... (informational)" is also stale: the UE uses SLICE_ID
 *            as a registration key - it de-duplicates by it and sorts its slice
 *            table by it so its ordering matches the gNB's (nr_ue_procedures.c:
 *            4157-4190). Drop it and the two sides disagree about which weight
 *            belongs to which slice.
 *          - "TARGET_LCID ... (0xFF = drain all)" is an unimplemented semantic.
 *            The gNB does emit 0xFF when it cannot resolve the slice to one of
 *            the UE's LCIDs, but the UE discards such a hint twice over: the
 *            "does this LCID exist on me" scan fails for 255, and the
 *            registration is additionally guarded by `target_lcid != 0xFF`.
 *            Nothing anywhere implements "drain all". A 0xFF hint is 4 wasted
 *            bytes on the air.
 *          Also note the struct is declared __packed__ but is three plain
 *          uint8_t fields, so packing is a no-op here; it is carried over from
 *          the surrounding bitfield structs, where it matters.
 * WHERE:   openair2/LAYER2/NR_MAC_COMMON/nr_mac.h:158-164
 * ========================================================================= */
// Custom MAC CE: UL slice hint (gNB -> UE)
// Contains slice ID (for logging) and target LCID (for LCP filtering)
typedef struct {
  uint8_t SLICE_ID;    // Slice ID (informational)
  uint8_t TARGET_LCID; // LCID to prioritize for UL (0xFF = drain all)
  uint8_t TARGET_SLOT;  // (sched_frame * slots_per_frame + sched_slot) % 256
} __attribute__((__packed__)) NR_MAC_CE_SLICE_HINT;

/* ... unchanged: SP ZP CSI-RS, TCI state, SP CSI reporting CEs, DCI formats ... */

/* ============================================================================
 * [ADDED] DL_SCH_LCID_SLICE_HINT 0x2E - squatting on a reserved 3GPP codepoint
 * ----------------------------------------------------------------------------
 * WHAT:    Assigns the new CE a tag on the wire. Every MAC message is preceded
 *          by a 1-byte subheader whose low 6 bits are this LCID; the receiver
 *          switches on it to decide how to parse what follows. 0x2E = decimal 46.
 * VANILLA: Did not exist. The surrounding lines are vanilla and unchanged: this
 *          is a single insertion into upstream's transcription of the downlink
 *          LCID table (TS 38.321 Table 6.2.1-1), placed between
 *          RECOMMENDED_BITRATE (0x2F) and SP_ZP_CSI_RS_RES_SET_ACT (0x30).
 * WHY:     A new message needs an unused tag. In the standard's downlink table
 *          the values below 0x2F are marked *reserved* - deliberately left
 *          unassigned for future releases - so 0x2E is free in the sense that no
 *          standard message uses it today. That is why it was chosen, and
 *          upstream's own list skips straight from 0x04 to 0x2F, confirming the
 *          gap.
 *          THIS IS THE PART TO NOT GLOSS OVER: taking a reserved codepoint means
 *          the fork is not merely instrumented software, it speaks a superset of
 *          5G on the radio. Consequences a reviewer should weigh:
 *          - Interoperability is one-way at best. A standards-compliant
 *            commercial handset receiving LCID 46 has no parser for it; per
 *            TS 38.321 a UE discards MAC subPDUs with reserved LCIDs, and since
 *            the CE's length is not self-describing, a receiver that does not
 *            know its 3-byte size cannot reliably skip it and may mis-parse the
 *            rest of that transport block. In practice this fork's uplink
 *            slicing only works gNB-fork <-> UE-fork. All results in this
 *            project were produced with both ends built from this tree.
 *          - It is forward-fragile: if a future 3GPP release assigns 46, this
 *            fork silently collides with it.
 *          - There is no uplink counterpart. The UE never sends this CE back;
 *            there is no acknowledgement and no negotiation. The gNB re-sends
 *            the hint whenever the selected slice changes, and the UE's
 *            registration is idempotent, which is the only robustness mechanism.
 *          Corresponding receive path (fork, UE side): the `case
 *          DL_SCH_LCID_SLICE_HINT:` arm at nr_ue_procedures.c:4124-4200, which
 *          sets mac_len = sizeof(NR_MAC_CE_SLICE_HINT) = 3 and registers the
 *          (slice_id, lcid, weight) triple.
 * WHERE:   openair2/LAYER2/NR_MAC_COMMON/nr_mac.h:383
 * ========================================================================= */
//  38.321 ch6.2.1, 38.331
#define DL_SCH_LCID_CCCH                           0x00
#define DL_SCH_LCID_DCCH                           0x01
#define DL_SCH_LCID_DCCH1                          0x02
#define DL_SCH_LCID_DTCH                           0x04
#define DL_SCH_LCID_RECOMMENDED_BITRATE            0x2F
#define DL_SCH_LCID_SLICE_HINT                     0x2E  // Custom: UL slice hint (reserved LCID 46)
#define DL_SCH_LCID_SP_ZP_CSI_RS_RES_SET_ACT       0x30
/* ... unchanged: 0x31 .. 0x3F, then the whole UL_SCH_LCID_* table, untouched ... */


/* ============================================================================
 * END OF ANNOTATED REGIONS
 * ----------------------------------------------------------------------------
 * How the two parts connect, end to end, in one paragraph:
 *
 *   gnb.conf declares slices (snssaiList) and points at a policy file
 *   (SliceConf)  ->  Part 2 turns that into RC.nrmac[j]->SL_info, a list of
 *   {sid, S-NSSAI, min/max/dedicated %} records, and sets dl_num_slice, which
 *   arms the feature  ->  when a data bearer is set up, the scheduler matches
 *   its S-NSSAI against that list and tags its LCID with a sid  ->  for the
 *   downlink that tag is enough, the gNB just schedules to policy  ->  for the
 *   uplink the gNB additionally emits the Part 3 MAC CE, mapping sid -> LCID and
 *   handing over the slice's weight (max_ratio) in the byte still named
 *   TARGET_SLOT  ->  the UE registers that mapping and runs the shared
 *   nr_ul_slice_index_for_slot() to decide, per slot, which of its own logical
 *   channels it is allowed to empty - arriving at the same slot ownership the
 *   gNB computed, with no per-slot signalling.
 *
 * Files referenced but not annotated here (each has its own annotated file):
 *   openair2/LAYER2/NR_MAC_gNB/nr_mac_gNB.h         - the slice data structures
 *   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c - policy loader, DL sched,
 *                                                      CE construction
 *   openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_ulsch.c - UL slot ownership, hint
 *                                                      trigger
 *   openair2/LAYER2/NR_MAC_COMMON/nr_mac_common.c    - nr_ul_slice_index_for_slot
 *   openair2/LAYER2/NR_MAC_UE/nr_ue_procedures.c     - UE CE receive path
 *   openair2/LAYER2/NR_MAC_UE/nr_ue_scheduler.c      - UE-side enforcement
 * ========================================================================= */
