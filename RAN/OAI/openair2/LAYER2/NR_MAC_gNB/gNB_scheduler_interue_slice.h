/*
 * Inter-UE slice-aware scheduling (env INTER_UE_SLICE_SCHED).
 *
 * Without this, slice max_ratio only splits bytes among the slices of ONE UE
 * (byte-budget mode); between UEs the scheduler is plain proportional fair,
 * so two UEs on two different slices get ~50/50 whatever the policy says.
 *
 * With INTER_UE_SLICE_SCHED set, pf_dl()/pf_ul() order the UEs of a slot by
 * their slice's PRB deficit first and by the PF coefficient second (PF within
 * a slice). The deficit ("credit", in PRBs) is a deficit-round-robin counter:
 *
 *   1 = work-conserving weighted fair share (default when enabled).
 *       Each slot, the PRBs actually granted are credited to the ACTIVE slices
 *       (slices with a UE that has data) in proportion to max_ratio,
 *       normalized over the active slices only, and debited from the slice
 *       that used them. The unallocated remainder of the policy (e.g. the 10%
 *       of a 70/20 policy) is therefore redistributed: 70:20 -> 77.8/22.2.
 *       A slice alone in the cell gets the whole cell. No grant is shrunk:
 *       a scheduled UE still gets the full allocation it can use (>= min RB).
 *   2 = hard cap (opt-in, NOT work-conserving).
 *       In each scheduling opportunity (a slot in which at least one UE could
 *       actually be served: data + free HARQ, or a retransmission) an active
 *       slice earns max_ratio% of the slot's PRBs, and it may get new-data
 *       grants only while its credit is positive, so it never exceeds
 *       max_ratio% of the usable PRBs over time; unused capacity stays idle.
 *       (Counting every slot instead over-grants whenever a UE cannot use
 *       every slot, e.g. HARQ/PUCCH-limited: measured 35% for a 20% cap.)
 *       Debt survives idle periods; at most one slot of credit is banked.
 *       HARQ retransmissions and UL keep-alive grants are never blocked.
 *
 * Grants stay whole-slot / time-domain friendly: the policy is enforced by
 * which UE goes first, never by trimming a grant below its useful size
 * (avoids the "cap < min_rb => no UL grant" starvation of the per-slot cap).
 *
 * Hierarchical mode (NS + SensorSlicer): if slice_policy.json carries an
 * optional "nsPolicyRatio": [{"sst": 1, "max_ratio": 70}, ...] list, the
 * level-1 groups above are network slices keyed by SST, with those ratios:
 * all S-NSSAIs sharing an SST form one group (credits are kept under the
 * group's lowest sid). Level 2 -- the split of a UE's grant among its own
 * S-NSSAIs by their rrmPolicyRatio max_ratio (DL byte budget, UL weighted
 * hard isolation) -- is the existing per-UE slicing, unchanged. Without
 * nsPolicyRatio every S-NSSAI is its own group, weighted by its max_ratio.
 *
 * State is per direction and per process (one cell, as in the rest of the
 * slicing code). Intended with FDM_ROUND_ROBIN/TDM_ROUND_ROBIN/MULTI_UE_FDM off.
 */
#ifndef GNB_SCHEDULER_INTERUE_SLICE_H
#define GNB_SCHEDULER_INTERUE_SLICE_H

#include <float.h>
#include <stdlib.h>
#include <string.h>

/* level-1 network-slice policy, keyed by SST (parsed in nr_update_slice_policy) */
extern bool interue_ns_policy;
extern int interue_ns_ratio[256];

typedef struct {
  float credit[MAX_NUM_SLICE + 1];     // PRB deficit; > 0 means the slice is owed PRBs
  float share_ewma[MAX_NUM_SLICE + 1]; // served PRB share (log only)
  int used[MAX_NUM_SLICE + 1];         // PRBs granted in the current slot
  bool active[MAX_NUM_SLICE + 1];      // slice has a UE with data/retx in this slot
  bool opportunity;                    // some UE was schedulable in this slot
  uint64_t n_slots;
  int n_opp, n_alloc; // per log period: slots with a schedulable UE / with a grant
} interue_slice_t;

static inline int interue_slice_mode(void)
{
  static int mode = -1;
  if (mode < 0) {
    const char *e = getenv("INTER_UE_SLICE_SCHED");
    mode = e ? atoi(e) : 0;
    if (mode < 0 || mode > 2)
      mode = 0;
    LOG_I(NR_MAC, "INTER_UE_SLICE_SCHED=%d (%s)\n", mode,
          mode == 0 ? "off" : mode == 1 ? "work-conserving" : "hard cap");
  }
  return mode;
}

static inline bool interue_slice_valid(int sid)
{
  return sid > 0 && sid <= MAX_NUM_SLICE;
}

/* Slice a UE competes in: in DL its active slice with the most buffered
 * bytes, otherwise (and in UL, where per-slice buffer is unknown) the slice
 * of its first data DRB; 0 if the UE has no data DRB on a configured slice. */
static inline int interue_ue_slice(const NR_UE_sched_ctrl_t *sc, bool dl)
{
  if (dl) {
    int best = 0;
    uint32_t best_bytes = 0;
    for (int k = 0; k < sc->num_slice_d && k <= MAX_NUM_SLICE; k++) {
      if (interue_slice_valid(sc->avail_slice_list[k].sid) && sc->avail_slice_list[k].bytes > best_bytes) {
        best = sc->avail_slice_list[k].sid;
        best_bytes = sc->avail_slice_list[k].bytes;
      }
    }
    if (best > 0)
      return best;
  }
  for (int lcid = 4; lcid < NR_MAX_NUM_LCID; lcid++)
    if (interue_slice_valid(sc->dl_sl_info[lcid].sid))
      return sc->dl_sl_info[lcid].sid;
  return 0;
}

/* Level-1 group of a slice: itself, or with nsPolicyRatio the lowest sid with
 * the same SST. Group ratio: the SST's ns ratio, or the slice's max_ratio. */
static inline int interue_group(const gNB_MAC_INST *mac, int sid)
{
  if (!interue_ns_policy || !interue_slice_valid(sid) || !mac->SL_info.list[sid])
    return sid;
  const int sst = mac->SL_info.list[sid]->nssai.sst;
  for (int s = 1; s < sid; s++)
    if (mac->SL_info.list[s] && mac->SL_info.list[s]->nssai.sst == sst)
      return s;
  return sid;
}

static inline int interue_group_ratio(const gNB_MAC_INST *mac, int g)
{
  if (!mac->SL_info.list[g])
    return 0;
  if (interue_ns_policy) {
    if (interue_group(mac, g) != g)
      return 0; // not a group leader: never used
    const int r = interue_ns_ratio[mac->SL_info.list[g]->nssai.sst];
    if (r >= 0)
      return r;
  }
  return mac->SL_info.list[g]->spolicy.max_ratio;
}

static inline int interue_ue_group(const gNB_MAC_INST *mac, const NR_UE_sched_ctrl_t *sc, bool dl)
{
  return interue_group(mac, interue_ue_slice(sc, dl));
}

static inline void interue_slice_begin(interue_slice_t *st)
{
  memset(st->used, 0, sizeof(st->used));
  memset(st->active, 0, sizeof(st->active));
  st->opportunity = false;
}

static inline void interue_slice_mark(interue_slice_t *st, int sid)
{
  if (interue_slice_valid(sid))
    st->active[sid] = true;
}

/* Sort key, higher is served first. UEs without a data slice (SRB/MAC CE
 * only) always go first. */
static inline float interue_slice_prio(const interue_slice_t *st, int sid)
{
  return interue_slice_valid(sid) ? st->credit[sid] : FLT_MAX;
}

/* Hard-cap mode: a slice that has used up its budget gets no new-data grant. */
static inline bool interue_slice_may_send(const interue_slice_t *st, int sid)
{
  return interue_slice_mode() != 2 || !interue_slice_valid(sid) || st->credit[sid] > 0;
}

static inline void interue_slice_account(interue_slice_t *st, int sid, int rb)
{
  if (interue_slice_valid(sid) && rb > 0)
    st->used[sid] += rb;
}

/* PRBs already granted in this slot (retransmissions) */
static inline bool interue_slice_any_used(const interue_slice_t *st)
{
  for (int s = 1; s <= MAX_NUM_SLICE; s++)
    if (st->used[s] > 0)
      return true;
  return false;
}

/* Close the slot: update the deficit counters (see header comment). */
static inline void interue_slice_end(interue_slice_t *st, const gNB_MAC_INST *mac, int slot_rbs, const char *dir)
{
  const int mode = interue_slice_mode();
  int total = 0, sum_r = 0;
  for (int s = 1; s <= MAX_NUM_SLICE; s++) {
    total += st->used[s];
    if (st->active[s])
      sum_r += interue_group_ratio(mac, s);
  }
  const float cap = 4.0f * slot_rbs;
  for (int s = 1; s <= MAX_NUM_SLICE; s++) {
    const int r = interue_group_ratio(mac, s);
    if (st->active[s] && r > 0) {
      if (mode == 1 && sum_r > 0)
        st->credit[s] += (float)total * r / sum_r;
      else if (mode == 2 && st->opportunity)
        st->credit[s] += (float)slot_rbs * r / 100;
    } else if (mode == 1) {
      st->credit[s] *= 0.9f; // idle slice: forget its deficit, no banking
    } else if (st->credit[s] > 0) {
      st->credit[s] = 0; // hard cap: idle slice banks nothing, keeps its debt
    }
    st->credit[s] -= st->used[s];
    if (st->credit[s] > (mode == 2 ? slot_rbs : cap))
      st->credit[s] = mode == 2 ? slot_rbs : cap;
    if (st->credit[s] < -cap)
      st->credit[s] = -cap;
    if (total > 0)
      st->share_ewma[s] = 0.99f * st->share_ewma[s] + 0.01f * st->used[s] / total;
  }
  st->n_opp += st->opportunity;
  st->n_alloc += total > 0;
  if ((st->n_slots++ % 4000) == 0) {
    char buf[256];
    int off = 0;
    for (int s = 1; s <= MAX_NUM_SLICE && off < 200; s++)
      if (interue_group_ratio(mac, s) > 0)
        off += snprintf(buf + off, sizeof(buf) - off, " | g%d sst=%d r=%d act=%d cred=%.1f share=%.2f",
                        s, mac->SL_info.list[s]->nssai.sst, interue_group_ratio(mac, s),
                        st->active[s], st->credit[s], st->share_ewma[s]);
    LOG_I(NR_MAC, "[INTERUE-%s] mode=%d ns_policy=%d slots=4000 opp=%d alloc=%d%s\n", dir, mode, interue_ns_policy, st->n_opp, st->n_alloc, off ? buf : "");
    st->n_opp = st->n_alloc = 0;
  }
}

#endif
