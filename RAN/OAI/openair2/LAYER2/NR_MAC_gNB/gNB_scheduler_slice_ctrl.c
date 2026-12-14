/*
 * Runtime slice-policy control (dynamic slicing, step 1).
 * See gNB_scheduler_slice_ctrl.h for the API contract and locking model.
 */
#include <pthread.h>
#include <string.h>

#include "common/ran_context.h"
#include "NR_MAC_gNB/nr_mac_gNB.h"
#include "gNB_scheduler_slice_ctrl.h"

_Static_assert(NR_SLICE_CTRL_MAX_SLICES == MAX_NUM_SLICE + 1, "slice ctrl table size");

/* level-1 network-slice policy (gNB_scheduler_dlsch.c, used by INTER_UE_SLICE_SCHED) */
extern bool interue_ns_policy;
extern int interue_ns_ratio[256];
/* inter-UE deficit counters (gNB_scheduler_dlsch.c / gNB_scheduler_ulsch.c) */
extern void nr_interue_slice_reset_dl(void);
extern void nr_interue_slice_reset_ul(void);

#define NR_SLICE_CTRL_MAX_MOD 4

typedef struct {
  pthread_mutex_t mtx;
  bool init;
  int num; /* slices incl. sid 0 */
  nr_slice_ctrl_policy_t staged[NR_SLICE_CTRL_MAX_SLICES]; /* latest accepted (pending or applied) */
  nr_slice_ctrl_policy_t active[NR_SLICE_CTRL_MAX_SLICES]; /* mirror of what SL_info holds */
  int16_t ns_staged[256];
  int16_t ns_active[256];
  uint32_t pending_seq; /* bumped by writers (under mtx) */
  uint32_t applied_seq; /* written by the scheduler (under mtx) */
  uint64_t dl_bytes[NR_SLICE_CTRL_MAX_SLICES], dl_prbs[NR_SLICE_CTRL_MAX_SLICES];
  uint64_t ul_bytes[NR_SLICE_CTRL_MAX_SLICES], ul_prbs[NR_SLICE_CTRL_MAX_SLICES];
} slice_ctrl_state_t;

static slice_ctrl_state_t slice_ctrl[NR_SLICE_CTRL_MAX_MOD] = {
    [0 ... NR_SLICE_CTRL_MAX_MOD - 1] = {.mtx = PTHREAD_MUTEX_INITIALIZER}};

static slice_ctrl_state_t *get_state(int mod_id)
{
  if (mod_id < 0 || mod_id >= NR_SLICE_CTRL_MAX_MOD)
    return NULL;
  slice_ctrl_state_t *st = &slice_ctrl[mod_id];
  return __atomic_load_n(&st->init, __ATOMIC_ACQUIRE) ? st : NULL;
}

const char *nr_slice_ctrl_strerror(int err)
{
  switch (err) {
    case NR_SLICE_CTRL_OK:
      return "ok";
    case NR_SLICE_CTRL_ENOTREADY:
      return "slicing not initialised (need >= 1 configured S-NSSAI)";
    case NR_SLICE_CTRL_ENOENT:
      return "no configured slice with this S-NSSAI (must be in snssaiList)";
    case NR_SLICE_CTRL_ERANGE:
      return "ratio out of range 0..100";
    case NR_SLICE_CTRL_EORDER:
      return "need dedicated <= min <= max";
    case NR_SLICE_CTRL_ESUM_MIN:
      return "sum of min_ratio would exceed 100";
    case NR_SLICE_CTRL_ESUM_DED:
      return "sum of dedicated_ratio would exceed 100";
    case NR_SLICE_CTRL_EINVAL:
      return "invalid argument";
    default:
      return "unknown error";
  }
}

static int check_one(int min_ratio, int dedicated_ratio, int max_ratio)
{
  if (min_ratio < 0 || min_ratio > 100 || dedicated_ratio < 0 || dedicated_ratio > 100 || max_ratio < 0 || max_ratio > 100)
    return NR_SLICE_CTRL_ERANGE;
  if (dedicated_ratio > min_ratio || min_ratio > max_ratio)
    return NR_SLICE_CTRL_EORDER;
  return NR_SLICE_CTRL_OK;
}

static int check_sums(const nr_slice_ctrl_policy_t *p, int n)
{
  int sum_min = 0, sum_ded = 0;
  for (int i = 0; i < n; i++) {
    sum_min += p[i].min_ratio;
    sum_ded += p[i].dedicated_ratio;
  }
  if (sum_min > 100)
    return NR_SLICE_CTRL_ESUM_MIN;
  if (sum_ded > 100)
    return NR_SLICE_CTRL_ESUM_DED;
  return NR_SLICE_CTRL_OK;
}

int nr_slice_ctrl_check_sums(const gNB_MAC_INST *mac)
{
  nr_slice_ctrl_policy_t p[NR_SLICE_CTRL_MAX_SLICES] = {0};
  int n = 0;
  for (int s = 0; s <= MAX_NUM_SLICE && mac->SL_info.list[s]; s++, n++) {
    p[n].min_ratio = mac->SL_info.list[s]->spolicy.min_ratio;
    p[n].dedicated_ratio = mac->SL_info.list[s]->spolicy.dedicated_ratio;
  }
  return check_sums(p, n);
}

static void policy_from_sl(nr_slice_ctrl_policy_t *p, const NR_slice_info_t *sl)
{
  p->sst = sl->nssai.sst;
  p->sd = sl->nssai.sd;
  p->min_ratio = sl->spolicy.min_ratio;
  p->dedicated_ratio = sl->spolicy.dedicated_ratio;
  p->max_ratio = sl->spolicy.max_ratio;
}

void nr_slice_ctrl_init(gNB_MAC_INST *mac)
{
  if (mac->Mod_id >= NR_SLICE_CTRL_MAX_MOD)
    return;
  slice_ctrl_state_t *st = &slice_ctrl[mac->Mod_id];
  pthread_mutex_lock(&st->mtx);
  st->num = 0;
  for (int s = 0; s <= MAX_NUM_SLICE && mac->SL_info.list[s]; s++) {
    policy_from_sl(&st->active[s], mac->SL_info.list[s]);
    st->num++;
  }
  memcpy(st->staged, st->active, sizeof(st->staged));
  for (int i = 0; i < 256; i++)
    st->ns_active[i] = st->ns_staged[i] = interue_ns_ratio[i];
  st->pending_seq = st->applied_seq = 0;
  __atomic_store_n(&st->init, true, __ATOMIC_RELEASE);
  pthread_mutex_unlock(&st->mtx);
  for (int s = 1; s < st->num; s++)
    LOG_I(NR_MAC,
          "[SLICE-CTRL] sid %d SST=%d SD=0x%06x min=%d ded=%d max=%d%s\n",
          s,
          st->active[s].sst,
          st->active[s].sd,
          st->active[s].min_ratio,
          st->active[s].dedicated_ratio,
          st->active[s].max_ratio,
          st->active[s].max_ratio == 0 ? " (pooled/inactive)" : "");
}

/* sid of a configured (non-default) slice, or ENOENT */
static int find_sid(const slice_ctrl_state_t *st, uint8_t sst, uint32_t sd)
{
  for (int s = 1; s < st->num; s++)
    if (st->staged[s].sst == sst && st->staged[s].sd == sd)
      return s;
  return NR_SLICE_CTRL_ENOENT;
}

int nr_slice_ctrl_set_policy(int mod_id, const nr_slice_ctrl_policy_t *p, int n)
{
  slice_ctrl_state_t *st = get_state(mod_id);
  if (!st || st->num < 2)
    return NR_SLICE_CTRL_ENOTREADY;
  if (!p || n <= 0 || n > MAX_NUM_SLICE)
    return NR_SLICE_CTRL_EINVAL;
  for (int i = 0; i < n; i++) {
    int rc = check_one(p[i].min_ratio, p[i].dedicated_ratio, p[i].max_ratio);
    if (rc != NR_SLICE_CTRL_OK)
      return rc;
  }

  pthread_mutex_lock(&st->mtx);
  nr_slice_ctrl_policy_t cand[NR_SLICE_CTRL_MAX_SLICES];
  memcpy(cand, st->staged, sizeof(cand));
  int rc = NR_SLICE_CTRL_OK;
  for (int i = 0; i < n && rc == NR_SLICE_CTRL_OK; i++) {
    const int sid = find_sid(st, p[i].sst, p[i].sd);
    if (sid < 0) {
      rc = sid;
      break;
    }
    cand[sid].min_ratio = p[i].min_ratio;
    cand[sid].dedicated_ratio = p[i].dedicated_ratio;
    cand[sid].max_ratio = p[i].max_ratio;
  }
  if (rc == NR_SLICE_CTRL_OK)
    rc = check_sums(cand, st->num);
  if (rc == NR_SLICE_CTRL_OK) {
    memcpy(st->staged, cand, sizeof(cand));
    __atomic_add_fetch(&st->pending_seq, 1, __ATOMIC_RELEASE);
  }
  const uint32_t seq = st->pending_seq;
  pthread_mutex_unlock(&st->mtx);

  if (rc == NR_SLICE_CTRL_OK)
    LOG_I(NR_MAC, "[SLICE-CTRL] staged policy seq %u (%d slice(s))\n", seq, n);
  else
    LOG_W(NR_MAC, "[SLICE-CTRL] rejected policy update: %s\n", nr_slice_ctrl_strerror(rc));
  return rc;
}

int nr_slice_ctrl_set_ratio(int mod_id, uint8_t sst, uint32_t sd, int min_ratio, int dedicated_ratio, int max_ratio)
{
  const int rc = check_one(min_ratio, dedicated_ratio, max_ratio);
  if (rc != NR_SLICE_CTRL_OK)
    return rc;
  nr_slice_ctrl_policy_t p = {.sst = sst,
                              .sd = sd,
                              .min_ratio = min_ratio,
                              .dedicated_ratio = dedicated_ratio,
                              .max_ratio = max_ratio};
  return nr_slice_ctrl_set_policy(mod_id, &p, 1);
}

int nr_slice_ctrl_activate(int mod_id, uint8_t sst, uint32_t sd, int min_ratio, int dedicated_ratio, int max_ratio)
{
  if (max_ratio <= 0)
    return NR_SLICE_CTRL_ERANGE;
  return nr_slice_ctrl_set_ratio(mod_id, sst, sd, min_ratio, dedicated_ratio, max_ratio);
}

int nr_slice_ctrl_deactivate(int mod_id, uint8_t sst, uint32_t sd)
{
  return nr_slice_ctrl_set_ratio(mod_id, sst, sd, 0, 0, 0);
}

int nr_slice_ctrl_set_ns_ratio(int mod_id, uint8_t sst, int ratio)
{
  slice_ctrl_state_t *st = get_state(mod_id);
  if (!st || st->num < 2)
    return NR_SLICE_CTRL_ENOTREADY;
  if (ratio < -1 || ratio > 100)
    return NR_SLICE_CTRL_ERANGE;
  pthread_mutex_lock(&st->mtx);
  bool known = false;
  for (int s = 1; s < st->num; s++)
    known |= st->staged[s].sst == sst;
  if (known) {
    st->ns_staged[sst] = ratio;
    __atomic_add_fetch(&st->pending_seq, 1, __ATOMIC_RELEASE);
  }
  pthread_mutex_unlock(&st->mtx);
  if (!known)
    return NR_SLICE_CTRL_ENOENT;
  LOG_I(NR_MAC, "[SLICE-CTRL] staged ns ratio SST=%d -> %d\n", sst, ratio);
  return NR_SLICE_CTRL_OK;
}

int nr_slice_ctrl_get(int mod_id, nr_slice_ctrl_table_t *out)
{
  slice_ctrl_state_t *st = get_state(mod_id);
  if (!out)
    return NR_SLICE_CTRL_EINVAL;
  memset(out, 0, sizeof(*out));
  if (!st)
    return NR_SLICE_CTRL_ENOTREADY;
  pthread_mutex_lock(&st->mtx);
  out->num_slices = st->num;
  out->applied_seq = st->applied_seq;
  out->pending_seq = st->pending_seq;
  for (int s = 0; s < st->num; s++) {
    nr_slice_ctrl_entry_t *e = &out->slice[s];
    e->sid = s;
    e->policy = st->active[s];
    e->active = s == 0 || st->active[s].max_ratio > 0;
    e->ns_ratio = s == 0 ? -1 : st->ns_active[st->active[s].sst];
    out->ns_policy |= e->ns_ratio >= 0;
    e->dl_bytes = __atomic_load_n(&st->dl_bytes[s], __ATOMIC_RELAXED);
    e->dl_prbs = __atomic_load_n(&st->dl_prbs[s], __ATOMIC_RELAXED);
    e->ul_bytes = __atomic_load_n(&st->ul_bytes[s], __ATOMIC_RELAXED);
    e->ul_prbs = __atomic_load_n(&st->ul_prbs[s], __ATOMIC_RELAXED);
  }
  pthread_mutex_unlock(&st->mtx);
  return NR_SLICE_CTRL_OK;
}

void nr_slice_ctrl_apply_pending(gNB_MAC_INST *mac)
{
  slice_ctrl_state_t *st = get_state(mac->Mod_id);
  if (!st)
    return;
  /* cheap unlocked check; applied_seq is only written by this thread */
  if (__atomic_load_n(&st->pending_seq, __ATOMIC_ACQUIRE) == st->applied_seq)
    return;
  if (pthread_mutex_trylock(&st->mtx) != 0)
    return; /* writer busy: apply next slot */

  for (int s = 1; s < st->num && mac->SL_info.list[s]; s++) {
    NR_slice_prb_policy_t *sp = &mac->SL_info.list[s]->spolicy;
    sp->min_ratio = st->staged[s].min_ratio;
    sp->dedicated_ratio = st->staged[s].dedicated_ratio;
    sp->max_ratio = st->staged[s].max_ratio;
  }
  bool ns = false;
  for (int i = 0; i < 256; i++) {
    interue_ns_ratio[i] = st->ns_staged[i];
    ns |= st->ns_staged[i] >= 0;
  }
  interue_ns_policy = ns;

  /* restart the credit/deficit counters so the new ratios take effect now
   * (old balances would otherwise bias the first seconds after a change) */
  UE_iterator (mac->UE_info.connected_ue_list, UE) {
    NR_UE_sched_ctrl_t *sc = &UE->UE_sched_ctrl;
    memset(sc->dl_slice_credits, 0, sizeof(sc->dl_slice_credits));
    /* v8.8.0 UL TDM: same reset; epoch = new policy seq (carried in the
     * per-grant UL slice tag CE so the UE can log when it applies) */
    memset(sc->ul_slice_credits, 0, sizeof(sc->ul_slice_credits));
    sc->ul_tdm_epoch = (uint8_t)st->pending_seq;
    sc->ul_tdm_epoch_logged = false;
  }
  nr_interue_slice_reset_dl();
  nr_interue_slice_reset_ul();

  memcpy(st->active, st->staged, sizeof(st->active));
  memcpy(st->ns_active, st->ns_staged, sizeof(st->ns_active));
  const uint32_t seq = st->pending_seq;
  st->applied_seq = seq;
  pthread_mutex_unlock(&st->mtx);

  char buf[384];
  int off = 0;
  for (int s = 1; s < st->num && off < (int)sizeof(buf) - 64; s++)
    off += snprintf(buf + off,
                    sizeof(buf) - off,
                    " | sid%d %d/0x%06x %d/%d/%d",
                    s,
                    st->active[s].sst,
                    st->active[s].sd,
                    st->active[s].min_ratio,
                    st->active[s].dedicated_ratio,
                    st->active[s].max_ratio);
  LOG_I(NR_MAC, "[SLICE-CTRL] frame %d: applied policy seq %u (sst/sd min/ded/max)%s\n", mac->frame, seq, buf);
}

void nr_slice_ctrl_account_dl(const gNB_MAC_INST *mac, int sid, uint32_t bytes, uint32_t prbs)
{
  if (sid < 0 || sid > MAX_NUM_SLICE || mac->Mod_id >= NR_SLICE_CTRL_MAX_MOD)
    return;
  slice_ctrl_state_t *st = &slice_ctrl[mac->Mod_id];
  __atomic_fetch_add(&st->dl_bytes[sid], bytes, __ATOMIC_RELAXED);
  __atomic_fetch_add(&st->dl_prbs[sid], prbs, __ATOMIC_RELAXED);
}

void nr_slice_ctrl_account_ul(const gNB_MAC_INST *mac, int sid, uint32_t bytes, uint32_t prbs)
{
  if (sid < 0 || sid > MAX_NUM_SLICE || mac->Mod_id >= NR_SLICE_CTRL_MAX_MOD)
    return;
  slice_ctrl_state_t *st = &slice_ctrl[mac->Mod_id];
  __atomic_fetch_add(&st->ul_bytes[sid], bytes, __ATOMIC_RELAXED);
  __atomic_fetch_add(&st->ul_prbs[sid], prbs, __ATOMIC_RELAXED);
}

int nr_slice_ctrl_get_ues(int mod_id, nr_slice_ctrl_ue_t *out, int max)
{
  if (!out || max <= 0)
    return NR_SLICE_CTRL_EINVAL;
  if (!get_state(mod_id) || mod_id >= RC.nb_nr_macrlc_inst || !RC.nrmac[mod_id])
    return NR_SLICE_CTRL_ENOTREADY;
  gNB_MAC_INST *mac = RC.nrmac[mod_id];
  int n = 0;
  NR_SCHED_LOCK(&mac->sched_lock);
  UE_iterator (mac->UE_info.connected_ue_list, UE) {
    if (n == max)
      break;
    NR_UE_sched_ctrl_t *sc = &UE->UE_sched_ctrl;
    nr_slice_ctrl_ue_t *u = &out[n++];
    memset(u, 0, sizeof(*u));
    u->rnti = UE->rnti;
    for (int i = 0; i < seq_arr_size(&sc->lc_config) && u->num_drb < NR_SLICE_CTRL_MAX_DRB; ++i) {
      const nr_lc_config_t *lc = seq_arr_at(&sc->lc_config, i);
      if (lc->lcid < 4)
        continue;
      u->drb[u->num_drb].lcid = lc->lcid;
      u->drb[u->num_drb].sid = sc->dl_sl_info[lc->lcid].sid;
      u->drb[u->num_drb].sst = lc->nssai.sst;
      u->drb[u->num_drb].sd = lc->nssai.sd;
      u->num_drb++;
    }
  }
  NR_SCHED_UNLOCK(&mac->sched_lock);
  return n;
}
