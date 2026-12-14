/*
 * Runtime slice-policy control for the gNB MAC slicing scheduler
 * ("dynamic slicing", step 1).
 *
 * Transport-agnostic API: the telnet "slice" command module
 * (common/utils/telnetsrv/telnetsrv_slice.c) is the first user; an E2 SLICE
 * SM / O1 handler is expected to call exactly the same functions.
 *
 * ---------------------------------------------------------------------------
 * Model
 * ---------------------------------------------------------------------------
 * The slice table (gNB_MAC_INST.SL_info) is still built once at startup from
 * gNB.plmn_list.snssaiList, so every S-NSSAI the cell may ever serve must be
 * listed there. This API only changes the per-slice PRB policy
 * (min/dedicated/max ratio, 0..100) and the optional level-1 network-slice
 * ratio per SST used by INTER_UE_SLICE_SCHED (nsPolicyRatio).
 *
 * Slice pool: a configured slice whose max_ratio is 0 is INACTIVE:
 *   - DL: its DRBs get no data scheduling and earn no TDM/inter-UE credit.
 *     Only RLC control PDUs (AM STATUS) still pass, so AM bearers on the
 *     slice do not time out / trigger RLF while parked.
 *   - UL: hard-isolation slot weight is floored to 1 (same floor the UE
 *     applies to the slice-hint weight), so the UE and gNB slot->slice maps
 *     stay identical without a UE change; a parked slice therefore keeps a
 *     ~1/(sum+1) UL keep-alive share. (UL strict zero needs a UE change.)
 * Activating a slice = giving it a nonzero max_ratio (nr_slice_ctrl_activate()
 * or nr_slice_ctrl_set_ratio()). The default slice 0 (SRBs) cannot be changed.
 *
 * ---------------------------------------------------------------------------
 * Threading / locking
 * ---------------------------------------------------------------------------
 * Writers (any thread: telnet, E2 agent, ...) never touch SL_info. They take
 * a small control mutex, build a complete candidate table from the current
 * staged policy, validate it, and store it as the PENDING policy (double
 * buffer: ACTIVE mirror + PENDING) with an incremented sequence number.
 * The MAC scheduler calls nr_slice_ctrl_apply_pending() at the start of every
 * slot while holding sched_lock; if a newer pending policy exists it copies it
 * into SL_info, resets per-UE DL TDM credits and the inter-UE deficit
 * counters, and mirrors it into ACTIVE. The scheduler only try-locks the
 * control mutex, so it never blocks on a writer (worst case: applied one slot
 * later). Multiple writes between two slots coalesce; each successful write
 * is validated against the full table, so the applied table is always valid.
 *
 * The UL slice-hint MAC CE carries max_ratio read live from SL_info, and is
 * re-sent every UL scheduling slot, so the UE picks up the new weights within
 * a few slots of the apply.
 *
 * ---------------------------------------------------------------------------
 * Validation (shared with the startup JSON path, nr_update_slice_policy())
 * ---------------------------------------------------------------------------
 *   0 <= dedicated <= min <= max <= 100 per slice,
 *   sum(min) <= 100 and sum(dedicated) <= 100 over all configured slices.
 * The runtime API REJECTS invalid input (returns a negative code, nothing is
 * changed). The startup JSON path keeps its historical lenient behaviour
 * (clamp per slice, reset min/dedicated if a sum exceeds 100).
 *
 * All functions return NR_SLICE_CTRL_OK (0) or a negative nr_slice_ctrl_err_t.
 */
#ifndef GNB_SCHEDULER_SLICE_CTRL_H
#define GNB_SCHEDULER_SLICE_CTRL_H

#include <stdbool.h>
#include <stdint.h>

#define NR_SLICE_CTRL_MAX_SLICES 9 /* MAX_NUM_SLICE + 1 (sid 0..8) */
#define NR_SLICE_CTRL_SD_NONE 0xffffff /* S-NSSAI without SD */

typedef enum {
  NR_SLICE_CTRL_OK = 0,
  NR_SLICE_CTRL_ENOTREADY = -1, /* MAC/slicing not initialised, or < 2 slices */
  NR_SLICE_CTRL_ENOENT = -2,    /* no configured slice with this S-NSSAI */
  NR_SLICE_CTRL_ERANGE = -3,    /* a ratio outside 0..100 */
  NR_SLICE_CTRL_EORDER = -4,    /* not dedicated <= min <= max */
  NR_SLICE_CTRL_ESUM_MIN = -5,  /* sum of min_ratio would exceed 100 */
  NR_SLICE_CTRL_ESUM_DED = -6,  /* sum of dedicated_ratio would exceed 100 */
  NR_SLICE_CTRL_EINVAL = -7,    /* other bad argument (e.g. sst, default slice) */
} nr_slice_ctrl_err_t;

typedef struct {
  uint8_t sst;
  uint32_t sd; /* NR_SLICE_CTRL_SD_NONE if absent */
  uint8_t min_ratio;
  uint8_t dedicated_ratio;
  uint8_t max_ratio;
} nr_slice_ctrl_policy_t;

typedef struct {
  int sid; /* MAC slice id (0 = default/SRB slice) */
  nr_slice_ctrl_policy_t policy; /* as currently APPLIED */
  bool active; /* max_ratio > 0 (sid 0 always active) */
  int ns_ratio; /* level-1 SST ratio for INTER_UE_SLICE_SCHED, -1 = unset */
  /* cumulative counters since start (all UEs) */
  uint64_t dl_bytes; /* MAC SDU bytes scheduled on the slice's DRBs (new tx) */
  uint64_t dl_prbs; /* PDSCH PRBs attributed to the slice (byte-proportional) */
  uint64_t ul_bytes; /* MAC SDU bytes received on the slice's DRBs */
  uint64_t ul_prbs; /* PUSCH PRBs granted in the slice's hard-isolation slots */
} nr_slice_ctrl_entry_t;

typedef struct {
  int num_slices; /* entries used in slice[] (incl. sid 0) */
  uint32_t applied_seq; /* sequence of the applied policy (0 = startup) */
  uint32_t pending_seq; /* == applied_seq when nothing is pending */
  bool ns_policy; /* any ns_ratio set */
  nr_slice_ctrl_entry_t slice[NR_SLICE_CTRL_MAX_SLICES];
} nr_slice_ctrl_table_t;

#define NR_SLICE_CTRL_MAX_DRB 8

/* UE -> slice association (for E2 indications / "slice ues") */
typedef struct {
  uint16_t rnti;
  int num_drb;
  struct {
    uint8_t lcid;
    int16_t sid; /* MAC slice id, 0 = not mapped to a configured slice */
    uint8_t sst;
    uint32_t sd;
  } drb[NR_SLICE_CTRL_MAX_DRB];
} nr_slice_ctrl_ue_t;

/* ---- control API (any thread) ---- */

/* Set min/dedicated/max for one configured slice. max=0 parks the slice. */
int nr_slice_ctrl_set_ratio(int mod_id, uint8_t sst, uint32_t sd, int min_ratio, int dedicated_ratio, int max_ratio);
/* Activate a (pooled) slice: same as set_ratio, but max_ratio must be > 0. */
int nr_slice_ctrl_activate(int mod_id, uint8_t sst, uint32_t sd, int min_ratio, int dedicated_ratio, int max_ratio);
/* Park a slice in the pool: min = dedicated = max = 0. */
int nr_slice_ctrl_deactivate(int mod_id, uint8_t sst, uint32_t sd);
/* Atomically set several slices (e.g. one E2 RRM policy message). All-or-nothing. */
int nr_slice_ctrl_set_policy(int mod_id, const nr_slice_ctrl_policy_t *p, int n);
/* Level-1 (INTER_UE_SLICE_SCHED) ratio of all S-NSSAIs with this SST; -1 clears. */
int nr_slice_ctrl_set_ns_ratio(int mod_id, uint8_t sst, int ratio);
/* Snapshot of the applied table + per-slice counters. */
int nr_slice_ctrl_get(int mod_id, nr_slice_ctrl_table_t *out);
/* Connected UEs and the slice of each data DRB; returns the number of UEs
 * written (<= max) or a negative error. Takes the MAC sched_lock briefly, so
 * call it from a control thread, never from the scheduler itself. */
int nr_slice_ctrl_get_ues(int mod_id, nr_slice_ctrl_ue_t *out, int max);
const char *nr_slice_ctrl_strerror(int err);

/* ---- MAC-internal hooks ---- */
struct gNB_MAC_INST_s;
/* after SL_info is built and the startup JSON applied */
void nr_slice_ctrl_init(struct gNB_MAC_INST_s *mac);
/* scheduler thread, under sched_lock, once per slot */
void nr_slice_ctrl_apply_pending(struct gNB_MAC_INST_s *mac);
/* sums check shared with the startup JSON path; returns OK/ESUM_MIN/ESUM_DED */
int nr_slice_ctrl_check_sums(const struct gNB_MAC_INST_s *mac);
/* statistics (scheduler thread, under sched_lock) */
void nr_slice_ctrl_account_dl(const struct gNB_MAC_INST_s *mac, int sid, uint32_t bytes, uint32_t prbs);
void nr_slice_ctrl_account_ul(const struct gNB_MAC_INST_s *mac, int sid, uint32_t bytes, uint32_t prbs);

#endif
