/*
 * Licensed to the OpenAirInterface (OAI) Software Alliance under one or more
 * contributor license agreements.  See the NOTICE file distributed with
 * this work for additional information regarding copyright ownership.
 * The OpenAirInterface Software Alliance licenses this file to You under
 * the OAI Public License, Version 1.1  (the "License"); you may not use this file
 * except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *      http://www.openairinterface.org/?page_id=698
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 *-------------------------------------------------------------------------------
 * For more information about the OpenAirInterface (OAI) Software Alliance:
 *      contact@openairinterface.org
 */

/*
 * FlexRIC SLICE SM (ran function 145) <-> gNB runtime slice-control API
 * (openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_slice_ctrl.h, "dynamic slicing").
 *
 * Slice identity: E2 slice id = (sst << 24) | sd, sd = 0xffffff for an S-NSSAI
 * without SD; label "sst<N>-sd<M>" (M decimal, "none" without SD). The MAC
 * default/SRB slice (sid 0) is reported with id 0 / label "default" and cannot
 * be controlled.
 *
 * Parameters: only SLICE_ALG_SM_V0_RATIO {min, dedicated, max} (percent of the
 * PRBs / TDM share). max_ratio = 0 parks a slice in the pool (inactive).
 *
 * Control:
 *  - ADD_MOD: the DL list is authoritative. All listed slices are updated in
 *    ONE atomic nr_slice_ctrl_set_policy() call (all-or-nothing); slices not
 *    listed keep their policy. max_ratio 0 => pooled (min/ded forced to 0).
 *    The UL list must be empty or identical to the DL list (one policy drives
 *    both DL TDM and UL hard isolation). Only S-NSSAIs of the pre-provisioned
 *    pool (gNB snssaiList) are accepted: runtime slice creation is not
 *    supported.
 *  - DEL: the listed slices (DL and UL id lists) are deactivated (pooled), atomically.
 *  - ASSOC_UE_SLICE: rejected. A UE's DRB belongs to the slice of its PDU
 *    session S-NSSAI; re-associating a UE is not supported.
 *  Errors are returned as RIC CONTROL FAILURE (cause RIC-request
 *  control-message-invalid) with a diagnostic string in the control outcome.
 *
 * Indication: the APPLIED policy table of all configured slices (sid 0..N-1)
 * with cumulative per-slice DL/UL bytes/PRBs, in both the DL and the UL list,
 * plus one UE->slice entry per connected UE (slice of its first data DRB).
 *
 * Threading: called from the E2 agent thread; only the thread-safe
 * slice-control API is used (never SL_info / UE_info directly).
 */

#include "ran_func_slice.h"
#include "openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_slice_ctrl.h"
#include "common/utils/LOG/log.h"
#include "../../flexric/src/util/time_now_us.h"
#include <assert.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define E2_SLICE_MOD_ID 0
#define E2_SLICE_MAX_UES 64
#define E2_SLICE_ID(sst, sd) ((((uint32_t)(sst)) << 24) | ((uint32_t)(sd)&0xffffffu))
#define E2_SLICE_SST(id) ((uint8_t)((id) >> 24))
#define E2_SLICE_SD(id) ((uint32_t)(id)&0xffffffu)

static char *dup_str(const char *s, uint32_t *len)
{
  *len = strlen(s);
  char *p = malloc(*len + 1); /* NUL kept for %s users; len excludes it */
  AssertFatal(p != NULL, "out of memory\n");
  memcpy(p, s, *len + 1);
  return p;
}

static void fill_slice_list(ul_dl_slice_conf_t *c, const nr_slice_ctrl_table_t *t, const char *sched_name)
{
  c->sched_name = dup_str(sched_name, &c->len_sched_name);
  c->len_slices = t->num_slices;
  c->slices = t->num_slices > 0 ? calloc(t->num_slices, sizeof(fr_slice_t)) : NULL;
  for (int i = 0; i < t->num_slices; i++) {
    const nr_slice_ctrl_entry_t *e = &t->slice[i];
    fr_slice_t *s = &c->slices[i];
    char label[32];
    if (e->sid == 0) {
      s->id = 0;
      snprintf(label, sizeof(label), "default");
    } else {
      s->id = E2_SLICE_ID(e->policy.sst, e->policy.sd);
      if (e->policy.sd == NR_SLICE_CTRL_SD_NONE)
        snprintf(label, sizeof(label), "sst%d-sdnone", e->policy.sst);
      else
        snprintf(label, sizeof(label), "sst%d-sd%u", e->policy.sst, e->policy.sd);
    }
    s->label = dup_str(label, &s->len_label);
    s->sched = dup_str(e->active ? "active" : "pooled", &s->len_sched);
    s->params.type = SLICE_ALG_SM_V0_RATIO;
    ratio_slice_t *r = &s->params.u.ratio;
    r->min_ratio = e->policy.min_ratio;
    r->dedicated_ratio = e->policy.dedicated_ratio;
    r->max_ratio = e->policy.max_ratio;
    r->dl_bytes = e->dl_bytes;
    r->dl_prbs = e->dl_prbs;
    r->ul_bytes = e->ul_bytes;
    r->ul_prbs = e->ul_prbs;
  }
}

bool read_slice_sm(void *data)
{
  assert(data != NULL);
  slice_ind_data_t *slice = (slice_ind_data_t *)data;
  slice_ind_msg_t *msg = &slice->msg;

  nr_slice_ctrl_table_t t;
  if (nr_slice_ctrl_get(E2_SLICE_MOD_ID, &t) != NR_SLICE_CTRL_OK)
    return false; /* MAC / slicing not initialised yet: no indication */

  fill_slice_list(&msg->slice_conf.dl, &t, "tdm-ratio");
  fill_slice_list(&msg->slice_conf.ul, &t, "ul-hard-iso-ratio");

  nr_slice_ctrl_ue_t ues[E2_SLICE_MAX_UES];
  const int n = nr_slice_ctrl_get_ues(E2_SLICE_MOD_ID, ues, sizeof(ues) / sizeof(ues[0]));
  ue_slice_conf_t *uc = &msg->ue_slice_conf;
  uc->len_ue_slice = n > 0 ? n : 0;
  uc->ues = n > 0 ? calloc(n, sizeof(ue_slice_assoc_t)) : NULL;
  for (int i = 0; i < n; i++) {
    uint32_t id = 0; /* not mapped to a configured slice -> default slice */
    for (int d = 0; d < ues[i].num_drb; d++) {
      if (ues[i].drb[d].sid > 0) {
        id = E2_SLICE_ID(ues[i].drb[d].sst, ues[i].drb[d].sd);
        break;
      }
    }
    uc->ues[i].rnti = ues[i].rnti;
    uc->ues[i].dl_id = id;
    uc->ues[i].ul_id = id;
  }
  msg->tstamp = time_now_us();
  return true;
}

void read_slice_setup_sm(void *data)
{
  /* Not called by the SLICE SM agent (its RAN function definition is a fixed
   * string). Kept as a no-op: the former assert would abort the gNB. */
  (void)data;
}

/* ---------------------------------------------------------------- control */

static sm_ag_if_ans_t ctrl_answer(bool ok, const char *fmt, ...) __attribute__((format(printf, 2, 3)));
static sm_ag_if_ans_t ctrl_answer(bool ok, const char *fmt, ...)
{
  char buf[256];
  va_list ap;
  va_start(ap, fmt);
  vsnprintf(buf, sizeof(buf), fmt, ap);
  va_end(ap);
  if (ok)
    LOG_I(NR_MAC, "[SLICE-SM] control OK: %s\n", buf);
  else
    LOG_W(NR_MAC, "[SLICE-SM] control REJECTED: %s\n", buf);

  sm_ag_if_ans_t ans = {.type = CTRL_OUTCOME_SM_AG_IF_ANS_V0};
  ans.ctrl_out.type = SLICE_AGENT_IF_CTRL_ANS_V0;
  ans.ctrl_out.slice.ans = ok ? SLICE_CTRL_OUT_OK : SLICE_CTRL_OUT_ERROR;
  /* freed by the SM with free_slice_ctrl_out() (len_diag > 0 => free) */
  ans.ctrl_out.slice.diagnostic = dup_str(buf, &ans.ctrl_out.slice.len_diag);
  return ans;
}

static const char *api_err(int rc)
{
  return nr_slice_ctrl_strerror(rc);
}

/* E2 slice id -> (sst, sd); returns false for the default slice / invalid ids */
static bool id_to_snssai(uint32_t id, uint8_t *sst, uint32_t *sd)
{
  *sst = E2_SLICE_SST(id);
  *sd = E2_SLICE_SD(id);
  return *sst != 0;
}

static sm_ag_if_ans_t ctrl_add_mod(const slice_conf_t *conf)
{
  const ul_dl_slice_conf_t *dl = &conf->dl;
  const ul_dl_slice_conf_t *ul = &conf->ul;
  if (dl->len_slices == 0)
    return ctrl_answer(false, "ADD_MOD with an empty DL slice list (the DL list is authoritative)");
  if (dl->len_slices > NR_SLICE_CTRL_MAX_SLICES - 1)
    return ctrl_answer(false, "ADD_MOD with %u slices (max %d)", dl->len_slices, NR_SLICE_CTRL_MAX_SLICES - 1);

  nr_slice_ctrl_policy_t p[NR_SLICE_CTRL_MAX_SLICES];
  for (uint32_t i = 0; i < dl->len_slices; i++) {
    const fr_slice_t *s = &dl->slices[i];
    if (s->params.type != SLICE_ALG_SM_V0_RATIO)
      return ctrl_answer(false, "slice id 0x%08x: parameter type %d not supported (only SLICE_ALG_SM_V0_RATIO=%d)", s->id, s->params.type, SLICE_ALG_SM_V0_RATIO);
    if (!id_to_snssai(s->id, &p[i].sst, &p[i].sd))
      return ctrl_answer(false, "slice id 0x%08x: invalid (sst 0 / default slice cannot be changed)", s->id);
    for (uint32_t j = 0; j < i; j++)
      if (dl->slices[j].id == s->id)
        return ctrl_answer(false, "slice id 0x%08x listed twice", s->id);
    const ratio_slice_t *r = &s->params.u.ratio;
    p[i].max_ratio = r->max_ratio;
    /* max 0 => park in the pool (deactivate) */
    p[i].min_ratio = r->max_ratio == 0 ? 0 : r->min_ratio;
    p[i].dedicated_ratio = r->max_ratio == 0 ? 0 : r->dedicated_ratio;
  }
  /* UL: empty, or identical to DL */
  if (ul->len_slices > 0) {
    if (ul->len_slices != dl->len_slices)
      return ctrl_answer(false, "UL slice list must be empty or identical to the DL list (one policy drives DL and UL)");
    for (uint32_t i = 0; i < ul->len_slices; i++) {
      const fr_slice_t *u = &ul->slices[i];
      const fr_slice_t *d = &dl->slices[i];
      if (u->id != d->id || u->params.type != SLICE_ALG_SM_V0_RATIO || u->params.u.ratio.min_ratio != d->params.u.ratio.min_ratio
          || u->params.u.ratio.dedicated_ratio != d->params.u.ratio.dedicated_ratio || u->params.u.ratio.max_ratio != d->params.u.ratio.max_ratio)
        return ctrl_answer(false, "UL slice list must be empty or identical to the DL list (mismatch at UL entry %u)", i);
    }
  }

  const int rc = nr_slice_ctrl_set_policy(E2_SLICE_MOD_ID, p, dl->len_slices);
  if (rc == NR_SLICE_CTRL_ENOENT) {
    /* name the offending S-NSSAI */
    nr_slice_ctrl_table_t t;
    if (nr_slice_ctrl_get(E2_SLICE_MOD_ID, &t) == NR_SLICE_CTRL_OK) {
      for (uint32_t i = 0; i < dl->len_slices; i++) {
        bool found = false;
        for (int s = 1; s < t.num_slices; s++)
          found |= t.slice[s].policy.sst == p[i].sst && t.slice[s].policy.sd == p[i].sd;
        if (!found)
          return ctrl_answer(false,
                             "E%d %s: S-NSSAI sst %d sd 0x%06x (id 0x%08x) is not in the pre-provisioned pool; runtime slice creation is not supported",
                             rc, api_err(rc), p[i].sst, p[i].sd, dl->slices[i].id);
      }
    }
  }
  if (rc != NR_SLICE_CTRL_OK)
    return ctrl_answer(false, "E%d %s", rc, api_err(rc));

  char buf[200];
  int o = snprintf(buf, sizeof(buf), "staged %u slice(s), applied at the next slot:", dl->len_slices);
  for (uint32_t i = 0; i < dl->len_slices && o < (int)sizeof(buf); i++)
    o += snprintf(buf + o, sizeof(buf) - o, " %d/0x%06x=%d/%d/%d", p[i].sst, p[i].sd, p[i].min_ratio, p[i].dedicated_ratio, p[i].max_ratio);
  return ctrl_answer(true, "%s", buf);
}

static sm_ag_if_ans_t ctrl_del(const del_slice_conf_t *del)
{
  nr_slice_ctrl_policy_t p[NR_SLICE_CTRL_MAX_SLICES];
  int n = 0;
  for (int pass = 0; pass < 2; pass++) {
    const uint32_t len = pass == 0 ? del->len_dl : del->len_ul;
    const uint32_t *ids = pass == 0 ? del->dl : del->ul;
    for (uint32_t i = 0; i < len; i++) {
      uint8_t sst;
      uint32_t sd;
      if (!id_to_snssai(ids[i], &sst, &sd))
        return ctrl_answer(false, "DEL slice id 0x%08x: invalid (default slice cannot be deactivated)", ids[i]);
      bool dup = false;
      for (int j = 0; j < n; j++)
        dup |= p[j].sst == sst && p[j].sd == sd;
      if (dup)
        continue;
      if (n >= NR_SLICE_CTRL_MAX_SLICES - 1)
        return ctrl_answer(false, "DEL with too many slices");
      p[n++] = (nr_slice_ctrl_policy_t){.sst = sst, .sd = sd};
    }
  }
  if (n == 0)
    return ctrl_answer(false, "DEL with an empty slice list");
  const int rc = nr_slice_ctrl_set_policy(E2_SLICE_MOD_ID, p, n);
  if (rc != NR_SLICE_CTRL_OK)
    return ctrl_answer(false, "E%d %s (DEL of %d slice(s))", rc, api_err(rc), n);
  return ctrl_answer(true, "deactivated (pooled) %d slice(s), applied at the next slot", n);
}

sm_ag_if_ans_t write_ctrl_slice_sm(void const *data)
{
  assert(data != NULL);
  slice_ctrl_req_data_t const *slice_req_ctrl = (slice_ctrl_req_data_t const *)data;
  slice_ctrl_msg_t const *msg = &slice_req_ctrl->msg;

  switch (msg->type) {
    case SLICE_CTRL_SM_V0_ADD:
      return ctrl_add_mod(&msg->u.add_mod_slice);
    case SLICE_CTRL_SM_V0_DEL:
      return ctrl_del(&msg->u.del_slice);
    case SLICE_CTRL_SM_V0_UE_SLICE_ASSOC:
      return ctrl_answer(false,
                         "ASSOC_UE_SLICE not supported: a UE's DRB is served by the slice of its PDU session S-NSSAI "
                         "(establish a PDU session on that S-NSSAI instead)");
    default:
      return ctrl_answer(false, "unknown SLICE control message type %d", msg->type);
  }
}
