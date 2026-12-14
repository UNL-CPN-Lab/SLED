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

/*! \file       gNB_scheduler_dlsch.c
 * \brief       procedures related to gNB for the DLSCH transport channel
 * \author      Guido Casati
 * \date        2019
 * \email:      guido.casati@iis.fraunhofe.de
 * \version     1.0
 * @ingroup     _mac

 */

#include "common/utils/nr/nr_common.h"
/*MAC*/
#include "NR_MAC_COMMON/nr_mac.h"
#include "NR_MAC_gNB/nr_mac_gNB.h"
#include "multi_pdsch_worker.h"
#include "gNB_scheduler_interue_slice.h"
#include "gNB_scheduler_slice_ctrl.h"
#include "LAYER2/NR_MAC_gNB/mac_proto.h"
#include "openair2/LAYER2/nr_rlc/nr_rlc_oai_api.h"

/*TAG*/
#include "NR_TAG-Id.h"

/*Softmodem params*/
#include "executables/softmodem-common.h"
#include <json-c/json.h>
#include "../../../nfapi/oai_integration/vendor_ext.h"
#include "LAYER2/NR_MAC_COMMON/nr_ul_slice_tag.h"

////////////////////////////////////////////////////////
/////* DLSCH MAC PDU generation (6.1.2 TS 38.321) */////
////////////////////////////////////////////////////////
/* Slicing scheduler version - bump on every code change */
#define SLICING_VERSION "v8.8.0-dyn"

#define OCTET 8
#define WORD 32
//#define SIZE_OF_POINTER sizeof (void *)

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

int get_dl_tda(const gNB_MAC_INST *nrmac, int slot)
{
  /* we assume that this function is mutex-protected from outside */
  const frame_structure_t *fs = &nrmac->frame_structure;

  // Use special TDA in case of CSI-RS
  if (nrmac->UE_info.sched_csirs > 0)
    return 1;

  if (fs->frame_type == TDD) {
    int s = get_slot_idx_in_period(slot, fs);
    // if there is a mixed slot where we can transmit DL
    const tdd_bitmap_t *tdd_slot_bitmap = fs->period_cfg.tdd_slot_bitmap;
    if (tdd_slot_bitmap[s].num_dl_symbols > 1 && is_mixed_slot(s, fs)) {
      return 2;
    }
  }
  return 0; // if FDD or not mixed slot in TDD, for now use default TDA
}

/* v8.8.0 UL TDM: per-grant UL slice tag CEs (see nr_ul_slice_tag.h and
 * nr_ul_tdm_commit() in gNB_scheduler_ulsch.c) */
void nr_ul_tag_expire(gNB_MAC_INST *mac, NR_UE_sched_ctrl_t *sc, frame_t frame, slot_t slot);

static bool nr_ul_tag_unsent(const NR_UE_sched_ctrl_t *sc)
{
  for (int i = 0; i < sc->ul_tag_n; i++)
    if (sc->ul_tag[i].sent == 0)
      return true;
  return false;
}

/* write every pending tag whose PUSCH is still far enough ahead (each tag is
 * repeated in every PDSCH until it expires); returns bytes written */
static int nr_write_ul_tag_ces(gNB_MAC_INST *mac, NR_UE_sched_ctrl_t *sc, uint8_t *buf, int avail, frame_t frame, slot_t slot)
{
  nr_ul_tag_expire(mac, sc, frame, slot);
  int w = 0;
  for (int i = 0; i < sc->ul_tag_n; i++) {
    if (avail - w < (int)(1 + sizeof(NR_MAC_CE_UL_GRANT_SLICE_TAG)))
      break;
    NR_MAC_SUBHEADER_FIXED *h = (NR_MAC_SUBHEADER_FIXED *)(buf + w);
    h->R = 0;
    h->LCID = DL_SCH_LCID_UL_GRANT_SLICE_TAG;
    w++;
    NR_MAC_CE_UL_GRANT_SLICE_TAG *ce = (NR_MAC_CE_UL_GRANT_SLICE_TAG *)(buf + w);
    ce->SID = sc->ul_tag[i].sid;
    ce->LCID = sc->ul_tag[i].lcid;
    ce->KEY_HI = sc->ul_tag[i].key >> 8;
    ce->KEY_LO = sc->ul_tag[i].key & 0xff;
    ce->EPOCH = sc->ul_tag[i].epoch;
    w += sizeof(*ce);
    if (sc->ul_tag[i].sent < 255)
      sc->ul_tag[i].sent++;
  }
  return w;
}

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

  // DRX command subheader (MAC CE size 0)
  if (drx_cmd != 255) {
    mac_pdu_ptr->R = 0;
    mac_pdu_ptr->LCID = DL_SCH_LCID_DRX;
    //last_size = 1;
    mac_pdu_ptr++;
  }

  // Timing Advance subheader
  /* This was done only when timing_advance_cmd != 31
  // now TA is always send when ta_timer resets regardless of its value
  // this is done to avoid issues with the timeAlignmentTimer which is
  // supposed to monitor if the UE received TA or not */
  if (ue_sched_ctl->ta_apply) {
    mac_pdu_ptr->R = 0;
    mac_pdu_ptr->LCID = DL_SCH_LCID_TA_COMMAND;
    //last_size = 1;
    mac_pdu_ptr++;
    // TA MAC CE (1 octet)
    timing_advance_cmd = ue_sched_ctl->ta_update;
    AssertFatal(timing_advance_cmd < 64, "timing_advance_cmd %d > 63\n", timing_advance_cmd);
    ((NR_MAC_CE_TA *) ce_ptr)->TA_COMMAND = timing_advance_cmd;    //(timing_advance_cmd+31)&0x3f;

    tag_id = gNB->tag->tag_Id;
    ((NR_MAC_CE_TA *) ce_ptr)->TAGID = tag_id;

    LOG_D(NR_MAC, "NR MAC CE timing advance command = %d (%d) TAG ID = %d\n", timing_advance_cmd, ((NR_MAC_CE_TA *) ce_ptr)->TA_COMMAND, tag_id);
    mac_ce_size = sizeof(NR_MAC_CE_TA);
    // Copying  bytes for MAC CEs to the mac pdu pointer
    memcpy((void *) mac_pdu_ptr, (void *) ce_ptr, mac_ce_size);
    ce_ptr += mac_ce_size;
    mac_pdu_ptr += (unsigned char) mac_ce_size;
  }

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
    mac_pdu_ptr->R = 0;
    mac_pdu_ptr->LCID = DL_SCH_LCID_CON_RES_ID;
    mac_pdu_ptr++;
    //last_size = 1;
    // contention resolution identity MAC ce has a fixed 48 bit size
    // this contains the UL CCCH SDU. If UL CCCH SDU is longer than 48 bits,
    // it contains the first 48 bits of the UL CCCH SDU
    LOG_D(NR_MAC,
          "[gNB ][RAPROC] Generate contention resolution msg: %x.%x.%x.%x.%x.%x\n",
          ue_cont_res_id[0],
          ue_cont_res_id[1],
          ue_cont_res_id[2],
          ue_cont_res_id[3],
          ue_cont_res_id[4],
          ue_cont_res_id[5]);
    // Copying bytes (6 octects) to CEs pointer
    mac_ce_size = 6;
    memcpy(ce_ptr, ue_cont_res_id, mac_ce_size);
    // Copying bytes for MAC CEs to mac pdu pointer
    memcpy((void *) mac_pdu_ptr, (void *) ce_ptr, mac_ce_size);
    ce_ptr += mac_ce_size;
    mac_pdu_ptr += (unsigned char) mac_ce_size;
  }

  //TS 38.321 Sec 6.1.3.15 TCI State indication for UE Specific PDCCH MAC CE SubPDU generation
  if (ue_sched_ctl->UE_mac_ce_ctrl.tci_state_ind.is_scheduled) {
    //filling subheader
    mac_pdu_ptr->R = 0;
    mac_pdu_ptr->LCID = DL_SCH_LCID_TCI_STATE_IND_UE_SPEC_PDCCH;
    mac_pdu_ptr++;
    //Creating the instance of CE structure
    const tciStateInd_t *tcisi = &ue_sched_ctl->UE_mac_ce_ctrl.tci_state_ind;
    NR_TCI_PDCCH  nr_UESpec_TCI_StateInd_PDCCH = {
      .CoresetId1 = (tcisi->coresetId & 0xF) >> 1,
      .ServingCellId = 0, // TODO this is likely ServingCellIndex, see 38.331
      .TciStateId = tcisi->tciStateId & 0x7F,
      .CoresetId2 = tcisi->coresetId & 0x1,
    };
    LOG_I(NR_MAC, "NR MAC CE TCI state indication for UE Specific PDCCH = %d \n", nr_UESpec_TCI_StateInd_PDCCH.TciStateId);
    mac_ce_size = sizeof(NR_TCI_PDCCH);
    // Copying  bytes for MAC CEs to the mac pdu pointer
    memcpy((void *) mac_pdu_ptr, (void *)&nr_UESpec_TCI_StateInd_PDCCH, mac_ce_size);
    //incrementing the PDU pointer
    mac_pdu_ptr += (unsigned char) mac_ce_size;
  }

  //TS 38.321 Sec 6.1.3.16, SP CSI reporting on PUCCH Activation/Deactivation MAC CE
  if (ue_sched_ctl->UE_mac_ce_ctrl.SP_CSI_reporting_pucch.is_scheduled) {
    //filling the subheader
    mac_pdu_ptr->R = 0;
    mac_pdu_ptr->LCID = DL_SCH_LCID_SP_CSI_REP_PUCCH_ACT;
    mac_pdu_ptr++;
    //creating the instance of CE structure
    NR_PUCCH_CSI_REPORTING nr_PUCCH_CSI_reportingActDeact;
    //filling the CE structure
    nr_PUCCH_CSI_reportingActDeact.BWP_Id = (ue_sched_ctl->UE_mac_ce_ctrl.SP_CSI_reporting_pucch.bwpId) & 0x3; //extracting LSB 2 bibs
    nr_PUCCH_CSI_reportingActDeact.ServingCellId = (ue_sched_ctl->UE_mac_ce_ctrl.SP_CSI_reporting_pucch.servingCellId) & 0x1F; //extracting LSB 5 bits
    nr_PUCCH_CSI_reportingActDeact.S0 = ue_sched_ctl->UE_mac_ce_ctrl.SP_CSI_reporting_pucch.s0tos3_actDeact[0];
    nr_PUCCH_CSI_reportingActDeact.S1 = ue_sched_ctl->UE_mac_ce_ctrl.SP_CSI_reporting_pucch.s0tos3_actDeact[1];
    nr_PUCCH_CSI_reportingActDeact.S2 = ue_sched_ctl->UE_mac_ce_ctrl.SP_CSI_reporting_pucch.s0tos3_actDeact[2];
    nr_PUCCH_CSI_reportingActDeact.S3 = ue_sched_ctl->UE_mac_ce_ctrl.SP_CSI_reporting_pucch.s0tos3_actDeact[3];
    nr_PUCCH_CSI_reportingActDeact.R2 = 0;
    mac_ce_size = sizeof(NR_PUCCH_CSI_REPORTING);
    // Copying MAC CE data to the mac pdu pointer
    memcpy((void *) mac_pdu_ptr, (void *)&nr_PUCCH_CSI_reportingActDeact, mac_ce_size);
    //incrementing the PDU pointer
    mac_pdu_ptr += (unsigned char) mac_ce_size;
  }

  //TS 38.321 Sec 6.1.3.14, TCI State activation/deactivation for UE Specific PDSCH MAC CE
  if (ue_sched_ctl->UE_mac_ce_ctrl.pdsch_TCI_States_ActDeact.is_scheduled) {
    //Computing the number of octects to be allocated for Flexible array member
    //of MAC CE structure
    uint8_t num_octects = (ue_sched_ctl->UE_mac_ce_ctrl.pdsch_TCI_States_ActDeact.highestTciStateActivated) / 8 + 1; //Calculating the number of octects for allocating the memory
    //filling the subheader
    ((NR_MAC_SUBHEADER_SHORT *) mac_pdu_ptr)->R = 0;
    ((NR_MAC_SUBHEADER_SHORT *) mac_pdu_ptr)->F = 0;
    ((NR_MAC_SUBHEADER_SHORT *) mac_pdu_ptr)->LCID = DL_SCH_LCID_TCI_STATE_ACT_UE_SPEC_PDSCH;
    ((NR_MAC_SUBHEADER_SHORT *) mac_pdu_ptr)->L = sizeof(NR_TCI_PDSCH_APERIODIC_CSI) + num_octects * sizeof(uint8_t);
    last_size = 2;
    //Incrementing the PDU pointer
    mac_pdu_ptr += last_size;
    //allocating memory for CE Structure
    NR_TCI_PDSCH_APERIODIC_CSI *nr_UESpec_TCI_StateInd_PDSCH = (NR_TCI_PDSCH_APERIODIC_CSI *)malloc(sizeof(NR_TCI_PDSCH_APERIODIC_CSI) + num_octects * sizeof(uint8_t));
    //initializing to zero
    memset((void *)nr_UESpec_TCI_StateInd_PDSCH, 0, sizeof(NR_TCI_PDSCH_APERIODIC_CSI) + num_octects * sizeof(uint8_t));
    //filling the CE Structure
    nr_UESpec_TCI_StateInd_PDSCH->BWP_Id = (ue_sched_ctl->UE_mac_ce_ctrl.pdsch_TCI_States_ActDeact.bwpId) & 0x3; //extracting LSB 2 Bits
    nr_UESpec_TCI_StateInd_PDSCH->ServingCellId = (ue_sched_ctl->UE_mac_ce_ctrl.pdsch_TCI_States_ActDeact.servingCellId) & 0x1F; //extracting LSB 5 bits

    for(i = 0; i < (num_octects * 8); i++) {
      if(ue_sched_ctl->UE_mac_ce_ctrl.pdsch_TCI_States_ActDeact.tciStateActDeact[i])
        nr_UESpec_TCI_StateInd_PDSCH->T[i / 8] = nr_UESpec_TCI_StateInd_PDSCH->T[i / 8] | (1 << (i % 8));
    }

    mac_ce_size = sizeof(NR_TCI_PDSCH_APERIODIC_CSI) + num_octects * sizeof(uint8_t);
    //Copying  bytes for MAC CEs to the mac pdu pointer
    memcpy((void *) mac_pdu_ptr, (void *)nr_UESpec_TCI_StateInd_PDSCH, mac_ce_size);
    //incrementing the mac pdu pointer
    mac_pdu_ptr += (unsigned char) mac_ce_size;
    //freeing the allocated memory
    free(nr_UESpec_TCI_StateInd_PDSCH);
  }

  //TS38.321 Sec 6.1.3.13 Aperiodic CSI Trigger State Subselection MAC CE
  if (ue_sched_ctl->UE_mac_ce_ctrl.aperi_CSI_trigger.is_scheduled) {
    //Computing the number of octects to be allocated for Flexible array member
    //of MAC CE structure
    uint8_t num_octects = (ue_sched_ctl->UE_mac_ce_ctrl.aperi_CSI_trigger.highestTriggerStateSelected) / 8 + 1; //Calculating the number of octects for allocating the memory
    //filling the subheader
    ((NR_MAC_SUBHEADER_SHORT *) mac_pdu_ptr)->R = 0;
    ((NR_MAC_SUBHEADER_SHORT *) mac_pdu_ptr)->F = 0;
    ((NR_MAC_SUBHEADER_SHORT *) mac_pdu_ptr)->LCID = DL_SCH_LCID_APERIODIC_CSI_TRI_STATE_SUBSEL;
    ((NR_MAC_SUBHEADER_SHORT *) mac_pdu_ptr)->L = sizeof(NR_TCI_PDSCH_APERIODIC_CSI) + num_octects * sizeof(uint8_t);
    last_size = 2;
    //Incrementing the PDU pointer
    mac_pdu_ptr += last_size;
    //allocating memory for CE structure
    NR_TCI_PDSCH_APERIODIC_CSI *nr_Aperiodic_CSI_Trigger = (NR_TCI_PDSCH_APERIODIC_CSI *)malloc(sizeof(NR_TCI_PDSCH_APERIODIC_CSI) + num_octects * sizeof(uint8_t));
    //initializing to zero
    memset((void *)nr_Aperiodic_CSI_Trigger, 0, sizeof(NR_TCI_PDSCH_APERIODIC_CSI) + num_octects * sizeof(uint8_t));
    //filling the CE Structure
    nr_Aperiodic_CSI_Trigger->BWP_Id = (ue_sched_ctl->UE_mac_ce_ctrl.aperi_CSI_trigger.bwpId) & 0x3; //extracting LSB 2 bits
    nr_Aperiodic_CSI_Trigger->ServingCellId = (ue_sched_ctl->UE_mac_ce_ctrl.aperi_CSI_trigger.servingCellId) & 0x1F; //extracting LSB 5 bits
    nr_Aperiodic_CSI_Trigger->R = 0;

    for(i = 0; i < (num_octects * 8); i++) {
      if(ue_sched_ctl->UE_mac_ce_ctrl.aperi_CSI_trigger.triggerStateSelection[i])
        nr_Aperiodic_CSI_Trigger->T[i / 8] = nr_Aperiodic_CSI_Trigger->T[i / 8] | (1 << (i % 8));
    }

    mac_ce_size = sizeof(NR_TCI_PDSCH_APERIODIC_CSI) + num_octects * sizeof(uint8_t);
    // Copying  bytes for MAC CEs to the mac pdu pointer
    memcpy((void *) mac_pdu_ptr, (void *)nr_Aperiodic_CSI_Trigger, mac_ce_size);
    //incrementing the mac pdu pointer
    mac_pdu_ptr += (unsigned char) mac_ce_size;
    //freeing the allocated memory
    free(nr_Aperiodic_CSI_Trigger);
  }

  if (ue_sched_ctl->UE_mac_ce_ctrl.sp_zp_csi_rs.is_scheduled) {
    ((NR_MAC_SUBHEADER_FIXED *) mac_pdu_ptr)->R = 0;
    ((NR_MAC_SUBHEADER_FIXED *) mac_pdu_ptr)->LCID = DL_SCH_LCID_SP_ZP_CSI_RS_RES_SET_ACT;
    mac_pdu_ptr++;
    ((NR_MAC_CE_SP_ZP_CSI_RS_RES_SET *) mac_pdu_ptr)->A_D = ue_sched_ctl->UE_mac_ce_ctrl.sp_zp_csi_rs.act_deact;
    ((NR_MAC_CE_SP_ZP_CSI_RS_RES_SET *) mac_pdu_ptr)->CELLID = ue_sched_ctl->UE_mac_ce_ctrl.sp_zp_csi_rs.serv_cell_id & 0x1F; //5 bits
    ((NR_MAC_CE_SP_ZP_CSI_RS_RES_SET *) mac_pdu_ptr)->BWPID = ue_sched_ctl->UE_mac_ce_ctrl.sp_zp_csi_rs.bwpid & 0x3; //2 bits
    ((NR_MAC_CE_SP_ZP_CSI_RS_RES_SET *) mac_pdu_ptr)->CSIRS_RSC_ID = ue_sched_ctl->UE_mac_ce_ctrl.sp_zp_csi_rs.rsc_id & 0xF; //4 bits
    ((NR_MAC_CE_SP_ZP_CSI_RS_RES_SET *) mac_pdu_ptr)->R = 0;
    LOG_D(NR_MAC, "NR MAC CE of ZP CSIRS Serv cell ID = %d BWPID= %d Rsc set ID = %d\n", ue_sched_ctl->UE_mac_ce_ctrl.sp_zp_csi_rs.serv_cell_id, ue_sched_ctl->UE_mac_ce_ctrl.sp_zp_csi_rs.bwpid,
          ue_sched_ctl->UE_mac_ce_ctrl.sp_zp_csi_rs.rsc_id);
    mac_ce_size = sizeof(NR_MAC_CE_SP_ZP_CSI_RS_RES_SET);
    mac_pdu_ptr += (unsigned char) mac_ce_size;
  }

  if (ue_sched_ctl->UE_mac_ce_ctrl.csi_im.is_scheduled) {
    mac_pdu_ptr->R = 0;
    mac_pdu_ptr->LCID = DL_SCH_LCID_SP_CSI_RS_CSI_IM_RES_SET_ACT;
    mac_pdu_ptr++;
    CSI_RS_CSI_IM_ACT_DEACT_MAC_CE csi_rs_im_act_deact_ce;
    csi_rs_im_act_deact_ce.A_D = ue_sched_ctl->UE_mac_ce_ctrl.csi_im.act_deact;
    csi_rs_im_act_deact_ce.SCID = ue_sched_ctl->UE_mac_ce_ctrl.csi_im.serv_cellid & 0x3F;//gNB_PHY -> ssb_pdu.ssb_pdu_rel15.PhysCellId;
    csi_rs_im_act_deact_ce.BWP_ID = ue_sched_ctl->UE_mac_ce_ctrl.csi_im.bwp_id;
    csi_rs_im_act_deact_ce.R1 = 0;
    csi_rs_im_act_deact_ce.IM = ue_sched_ctl->UE_mac_ce_ctrl.csi_im.im;// IF set CSI IM Rsc id will presesent else CSI IM RSC ID is abscent
    csi_rs_im_act_deact_ce.SP_CSI_RSID = ue_sched_ctl->UE_mac_ce_ctrl.csi_im.nzp_csi_rsc_id;

    if ( csi_rs_im_act_deact_ce.IM ) { //is_scheduled if IM is 1 else this field will not present
      csi_rs_im_act_deact_ce.R2 = 0;
      csi_rs_im_act_deact_ce.SP_CSI_IMID = ue_sched_ctl->UE_mac_ce_ctrl.csi_im.csi_im_rsc_id;
      mac_ce_size = sizeof ( csi_rs_im_act_deact_ce ) - sizeof ( csi_rs_im_act_deact_ce.TCI_STATE );
    } else {
      mac_ce_size = sizeof ( csi_rs_im_act_deact_ce ) - sizeof ( csi_rs_im_act_deact_ce.TCI_STATE ) - 1;
    }

    memcpy ((void *) mac_pdu_ptr, (void *) & ( csi_rs_im_act_deact_ce), mac_ce_size);
    mac_pdu_ptr += (unsigned char) mac_ce_size;

    if (csi_rs_im_act_deact_ce.A_D ) { //Following IE is_scheduled only if A/D is 1
      mac_ce_size = sizeof ( struct TCI_S);

      for ( i = 0; i < ue_sched_ctl->UE_mac_ce_ctrl.csi_im.nb_tci_resource_set_id; i++) {
        csi_rs_im_act_deact_ce.TCI_STATE.R = 0;
        csi_rs_im_act_deact_ce.TCI_STATE.TCI_STATE_ID = ue_sched_ctl->UE_mac_ce_ctrl.csi_im.tci_state_id [i] & 0x7F;
        memcpy ((void *) mac_pdu_ptr, (void *) & (csi_rs_im_act_deact_ce.TCI_STATE), mac_ce_size);
        mac_pdu_ptr += (unsigned char) mac_ce_size;
      }
    }
  }

  // compute final offset
  offset = ((unsigned char *) mac_pdu_ptr - mac_pdu);
  //printf("Offset %d \n", ((unsigned char *) mac_pdu_ptr - mac_pdu));
  return offset;
}

/* Slice pool (dynamic slicing): a configured slice with max_ratio 0 is
 * inactive. Its DRBs get no data scheduling; only RLC control PDUs (AM STATUS)
 * pass, so parked AM bearers do not hit max-retx / RLF. */
static inline bool nr_slice_lcid_gated(const gNB_MAC_INST *mac, const NR_UE_sched_ctrl_t *sc, int lcid)
{
  if (mac->dl_num_slice <= 1 || lcid < 4)
    return false;
  const int sid = sc->dl_sl_info[lcid].sid;
  return sid > 0 && sid <= MAX_NUM_SLICE && mac->SL_info.list[sid] && mac->SL_info.list[sid]->spolicy.max_ratio == 0;
}

static uint32_t update_dlsch_buffer(const gNB_MAC_INST *mac, frame_t frame, slot_t slot, NR_UE_info_t *UE)
{
  NR_UE_sched_ctrl_t *sched_ctrl = &UE->UE_sched_ctrl;
  sched_ctrl->num_total_bytes = 0;
  sched_ctrl->dl_pdus_total = 0;

  /* loop over all activated logical channels */
  for (int i = 0; i < seq_arr_size(&sched_ctrl->lc_config); ++i) {
    const nr_lc_config_t *c = seq_arr_at(&sched_ctrl->lc_config, i);
    const int lcid = c->lcid;
    const uint16_t rnti = UE->rnti;
    LOG_D(NR_MAC, "UE %x: LCID %d\n", rnti, lcid);
    memset(&sched_ctrl->rlc_status[lcid], 0, sizeof(sched_ctrl->rlc_status[lcid]));
    if (c->suspended)
      continue;
    if (lcid == DL_SCH_LCID_DTCH && nr_timer_is_active(&sched_ctrl->transm_interrupt))
      continue;
    sched_ctrl->rlc_status[lcid] = nr_mac_rlc_status_ind(rnti, frame, lcid);
    if (sched_ctrl->rlc_status[lcid].bytes_in_buffer > 0 && nr_slice_lcid_gated(mac, sched_ctrl, lcid))
      sched_ctrl->rlc_status[lcid].bytes_in_buffer = nr_mac_rlc_ctrl_bytes(rnti, lcid);

    if (sched_ctrl->rlc_status[lcid].bytes_in_buffer == 0)
      continue;

    sched_ctrl->dl_pdus_total += sched_ctrl->rlc_status[lcid].pdus_in_buffer;
    sched_ctrl->num_total_bytes += sched_ctrl->rlc_status[lcid].bytes_in_buffer;
    LOG_D(MAC,
          "%4d.%2d UE %04x LCID %d status: %d bytes, total buffer %d bytes %d PDUs\n",
          frame,
          slot,
          UE->rnti,
          lcid,
          sched_ctrl->rlc_status[lcid].bytes_in_buffer,
          sched_ctrl->num_total_bytes,
          sched_ctrl->dl_pdus_total);
  }
  return sched_ctrl->num_total_bytes;
}

void finish_nr_dl_harq(NR_UE_sched_ctrl_t *sched_ctrl, int harq_pid)
{
  NR_UE_harq_t *harq = &sched_ctrl->harq_processes[harq_pid];

  harq->ndi ^= 1;
  harq->round = 0;

  add_tail_nr_list(&sched_ctrl->available_dl_harq, harq_pid);
}

void abort_nr_dl_harq(NR_UE_info_t* UE, int8_t harq_pid)
{
  /* already mutex protected through handle_dl_harq() */
  NR_UE_sched_ctrl_t *sched_ctrl = &UE->UE_sched_ctrl;

  finish_nr_dl_harq(sched_ctrl, harq_pid);
  UE->mac_stats.dl.errors++;
}

bwp_info_t get_pdsch_bwp_start_size(gNB_MAC_INST *nr_mac, NR_UE_info_t *UE)
{
  bwp_info_t bwp_info;
  if (!UE) {
    bwp_info.bwpStart = nr_mac->cset0_bwp_start;
    bwp_info.bwpSize = nr_mac->cset0_bwp_size;
    return bwp_info;
  }
  NR_UE_DL_BWP_t *dl_bwp = &UE->current_DL_BWP;
  NR_UE_sched_ctrl_t *sched_ctrl = &UE->UE_sched_ctrl;
  // 3GPP TS 38.214 Section 5.1.2.2 Resource allocation in frequency domain
  // For a PDSCH scheduled with a DCI format 1_0 in any type of PDCCH common search space, regardless of which bandwidth part is the
  // active bandwidth part, RB numbering starts from the lowest RB of the CORESET in which the DCI was received; otherwise RB
  // numbering starts from the lowest RB in the determined downlink bandwidth part.
  //
  // 3GPP TS 38.214 Section 5.1.2.2.2 Downlink resource allocation type 1
  // In downlink resource allocation of type 1, the resource block assignment information indicates to a scheduled UE a set of
  // contiguously allocated non-interleaved or interleaved virtual resource blocks within the active bandwidth part of size   PRBs
  // except for the case when DCI format 1_0 is decoded in any common search space in which case the size of CORESET 0 shall be
  // used if CORESET 0 is configured for the cell and the size of initial DL bandwidth part shall be used if CORESET 0 is not
  // configured for the cell.
  if (dl_bwp->dci_format == NR_DL_DCI_FORMAT_1_0
      && sched_ctrl->search_space->searchSpaceType
      && sched_ctrl->search_space->searchSpaceType->present == NR_SearchSpace__searchSpaceType_PR_common) {
    if (sched_ctrl->coreset->controlResourceSetId == 0) {
      bwp_info.bwpStart = nr_mac->cset0_bwp_start;
    } else {
      int additional_offset = (dl_bwp->BWPStart + 5) / 6 * 6 - dl_bwp->BWPStart;
      bwp_info.bwpStart = dl_bwp->BWPStart + sched_ctrl->sched_pdcch.rb_start + additional_offset;
    }
    if (nr_mac->cset0_bwp_size > 0) {
      bwp_info.bwpSize = min(dl_bwp->BWPSize, nr_mac->cset0_bwp_size);
    } else {
      bwp_info.bwpSize = min(dl_bwp->BWPSize, UE->sc_info.initial_dl_BWPSize);
    }
  } else {
    bwp_info.bwpSize = dl_bwp->BWPSize;
    bwp_info.bwpStart = dl_bwp->BWPStart;
  }
  return bwp_info;
}

static bool allocate_dl_retransmission(gNB_MAC_INST *nr_mac,
                                       post_process_pdsch_t *pp_pdsch,
                                       int *n_rb_sched,
                                       NR_UE_info_t *UE,
                                       int beam_idx,
                                       int current_harq_pid)
{
  frame_t frame = pp_pdsch->frame;
  slot_t slot = pp_pdsch->slot;
  int CC_id = 0;

  const NR_ServingCellConfigCommon_t *scc = nr_mac->common_channels->ServingCellConfigCommon;
  NR_UE_sched_ctrl_t *sched_ctrl = &UE->UE_sched_ctrl;
  NR_UE_DL_BWP_t *dl_bwp = &UE->current_DL_BWP;
  NR_UE_UL_BWP_t *ul_bwp = &UE->current_UL_BWP;
  NR_sched_pdsch_t new_sched = sched_ctrl->harq_processes[current_harq_pid].sched_pdsch;
  int layers = get_dl_nrOfLayers(sched_ctrl, dl_bwp->dci_format);
  int pm_index = get_pm_index(nr_mac, UE, dl_bwp->dci_format, layers, nr_mac->radio_config.pdsch_AntennaPorts.XP);

  // If the RI changed between current rtx and a previous transmission
  // we need to verify if it is not decreased
  // othwise it wouldn't be possible to transmit the same TBS
  layers = (layers < new_sched.nrOfLayers) ? layers : new_sched.nrOfLayers;
  pm_index = (layers < new_sched.nrOfLayers) ? pm_index : new_sched.pm_index;

  const int coresetid = sched_ctrl->coreset->controlResourceSetId;
  const int tda = get_dl_tda(nr_mac, slot);
  AssertFatal(tda >= 0,"Unable to find PDSCH time domain allocation in list\n");

  /* Check first whether the old TDA can be reused
  * this helps allocate retransmission when TDA changes (e.g. new nrOfSymbols > old nrOfSymbols) */
  NR_tda_info_t temp_tda = get_dl_tda_info(dl_bwp,
                                           sched_ctrl->search_space->searchSpaceType->present,
                                           tda,
                                           scc->dmrs_TypeA_Position,
                                           1,
                                           TYPE_C_RNTI_,
                                           coresetid,
                                           false);
  if (!temp_tda.valid_tda)
    return false;

  bool reuse_old_tda = (new_sched.tda_info.startSymbolIndex == temp_tda.startSymbolIndex) && (new_sched.tda_info.nrOfSymbols <= temp_tda.nrOfSymbols);
  LOG_D(NR_MAC, "[UE %x] %s old TDA, %s number of layers\n",
        UE->rnti,
        reuse_old_tda ? "reuse" : "do not reuse",
        layers == new_sched.nrOfLayers ? "same" : "different");

  uint16_t *rballoc_mask = nr_mac->common_channels[CC_id].vrb_map[beam_idx];

  bwp_info_t bwp_info = get_pdsch_bwp_start_size(nr_mac, UE);
  int rbStart = bwp_info.bwpStart;
  int rbStop = bwp_info.bwpStart + bwp_info.bwpSize - 1;
  int rbSize = 0;

  if (reuse_old_tda && layers == new_sched.nrOfLayers) {
    /* Check that there are enough resources for retransmission */
    while (rbSize < new_sched.rbSize) {
      rbStart += rbSize; /* last iteration rbSize was not enough, skip it */
      rbSize = 0;

      const uint16_t slbitmap = SL_to_bitmap(new_sched.tda_info.startSymbolIndex, new_sched.tda_info.nrOfSymbols);
      while (rbStart < rbStop && (rballoc_mask[rbStart] & slbitmap))
        rbStart++;

      if (rbStart >= rbStop) {
        LOG_D(NR_MAC, "[UE %04x][%4d.%2d] could not allocate DL retransmission: no resources\n", UE->rnti, frame, slot);
        return false;
      }

      while (rbStart + rbSize <= rbStop && !(rballoc_mask[rbStart + rbSize] & slbitmap) && rbSize < new_sched.rbSize)
        rbSize++;
      DevAssert(rbSize > 0);
    }
  } else {
    /* the retransmission will use a different time domain allocation, check
     * that we have enough resources */
    NR_pdsch_dmrs_t temp_dmrs = get_dl_dmrs_params(scc, dl_bwp, &temp_tda, layers);

    const uint16_t slbitmap = SL_to_bitmap(temp_tda.startSymbolIndex, temp_tda.nrOfSymbols);
    while (rbStart < rbStop && (rballoc_mask[rbStart] & slbitmap))
      rbStart++;

    if (rbStart >= rbStop) {
      LOG_D(NR_MAC, "[UE %04x][%4d.%2d] could not allocate DL retransmission: no resources\n", UE->rnti, frame, slot);
      return false;
    }

    while (rbStart + rbSize <= rbStop && !(rballoc_mask[rbStart + rbSize] & slbitmap))
      rbSize++;
    DevAssert(rbSize > 0);

    uint32_t new_tbs;
    uint16_t new_rbSize;
    bool success = nr_find_nb_rb(new_sched.Qm,
                                 new_sched.R,
                                 1, // no transform precoding for DL
                                 layers,
                                 temp_tda.nrOfSymbols,
                                 temp_dmrs.N_PRB_DMRS * temp_dmrs.N_DMRS_SLOT,
                                 new_sched.tb_size,
                                 1, /* minimum of 1RB: need to find exact TBS, don't preclude any number */
                                 rbSize,
                                 &new_tbs,
                                 &new_rbSize);

    if (!success || new_tbs != new_sched.tb_size) {
      LOG_D(NR_MAC, "[UE %04x][%4d.%2d] allocation of DL retransmission failed: new TBS %d of new TDA does not match old TBS %d\n",
            UE->rnti,
            frame,
            slot,
            new_tbs,
            new_sched.tb_size);
      return false; /* the maximum TBsize we might have is smaller than what we need */
    }

    /* we can allocate it. Overwrite the time_domain_allocation, the number
     * of RBs, and the new TB size. The rest is done below */
    new_sched.tb_size = new_tbs;
    new_sched.rbSize = new_rbSize;
    new_sched.time_domain_allocation = tda;
    new_sched.nrOfLayers = layers;
    new_sched.pm_index = pm_index;
    new_sched.dmrs_parms = temp_dmrs;
    new_sched.tda_info = temp_tda;
  }

  /* Find a free CCE */
  int CCEIndex = get_cce_index(nr_mac,
                               CC_id,
                               slot,
                               UE->rnti,
                               &sched_ctrl->aggregation_level,
                               beam_idx,
                               sched_ctrl->search_space,
                               sched_ctrl->coreset,
                               &sched_ctrl->sched_pdcch,
                               sched_ctrl->pdcch_cl_adjust);
  if (CCEIndex<0) {
    sched_ctrl->dl_cce_fail++;
    LOG_D(NR_MAC, "[UE %04x][%4d.%2d] could not find free CCE for DL DCI retransmission\n", UE->rnti, frame, slot);
    return false;
  }

  /* Find PUCCH occasion: if it fails, undo CCE allocation (undoing PUCCH
   * allocation after CCE alloc fail would be more complex) */

  int alloc = -1;
  if (!get_FeedbackDisabled(UE->sc_info.downlinkHARQ_FeedbackDisabled_r17, current_harq_pid)) {
    int r_pucch = nr_get_pucch_resource(sched_ctrl->coreset, ul_bwp->pucch_Config, CCEIndex);
    alloc = nr_acknack_scheduling(nr_mac, UE, frame, slot, UE->UE_beam_index, r_pucch, 0);
    if (alloc < 0) {
      LOG_D(NR_MAC, "[UE %04x][%4d.%2d] could not find PUCCH for DL DCI retransmission\n", UE->rnti, frame, slot);
      return false;
    }
  }

  sched_ctrl->cce_index = CCEIndex;
  fill_pdcch_vrb_map(nr_mac, CC_id, &sched_ctrl->sched_pdcch, CCEIndex, sched_ctrl->aggregation_level, beam_idx);

  new_sched.rbStart = rbStart - bwp_info.bwpStart;
  new_sched.pucch_allocation = alloc;
  new_sched.bwp_info = bwp_info;

  post_process_dlsch(nr_mac, pp_pdsch, UE, &new_sched);

  /* retransmissions: directly allocate */
  *n_rb_sched -= new_sched.rbSize;

  for (int rb = rbStart; rb < new_sched.rbSize; rb++)
    rballoc_mask[rb] |= SL_to_bitmap(new_sched.tda_info.startSymbolIndex, new_sched.tda_info.nrOfSymbols);

  return true;
}

static void ack_reconfig(gNB_MAC_INST *mac, NR_UE_info_t *UE)
{
  if (!UE->reconfigCellGroup) {
    LOG_W(NR_MAC, "Received ACK for RRCReconfiguration, but nothing to apply!\n");
    return;
  }
  ASN_STRUCT_FREE(asn_DEF_NR_CellGroupConfig, UE->CellGroup);
  UE->CellGroup = UE->reconfigCellGroup;
  UE->reconfigCellGroup = NULL;
  NR_ServingCellConfigCommon_t *scc = mac->common_channels[0].ServingCellConfigCommon;
  /* clean BWP structures */
  clean_bwp_structures(UE->CellGroup->spCellConfig);
  configure_UE_BWP(mac, scc, UE, false, NR_SearchSpace__searchSpaceType_PR_common, -1, -1);
}

static bool dlsch_to_schedule(const NR_UE_sched_ctrl_t *sched_ctrl, int frame)
{
  /* Check DL buffer, TA to be sent and  beam switch needed*/
  if (sched_ctrl->num_total_bytes > 0)
    return true;
  if (sched_ctrl->ta_apply == true)
    return true;
  if (sched_ctrl->ul_slice_hint_pending >= 0)
    return true;
  if (nr_ul_tag_unsent(sched_ctrl)) // v8.8.0: UL grant slice tag not yet sent
    return true;
  if (sched_ctrl->UE_mac_ce_ctrl.tci_state_ind.is_scheduled)
    return true;
  // if none of the condition for dlsch to be scheduled are met
  return false;
}

typedef struct UEsched_s {
  float coef;
  NR_UE_info_t * UE;
  int selected_mcs;
  int sid;          // INTER_UE_SLICE_SCHED: slice the UE competes in
  float slice_prio; // INTER_UE_SLICE_SCHED: slice deficit, 0 when off
} UEsched_t;

static interue_slice_t interue_dl;
void nr_interue_slice_reset_dl(void)
{
  memset(interue_dl.credit, 0, sizeof(interue_dl.credit));
}
bool interue_ns_policy = false;
int interue_ns_ratio[256] = {[0 ... 255] = -1};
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

// Update slice policies from JSON config file
void nr_update_slice_policy(module_id_t module_id)
{
  gNB_MAC_INST *mac = RC.nrmac[module_id];
  NR_Slices_t *SL_info = &mac->SL_info;
  struct json_object *s_obj, *s_array, *s_array_obj;
  uint8_t sst;
  uint32_t sd;
  int min_ratio, max_ratio, dedicated_ratio;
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

    // Sanity checks (max_ratio 0 = pooled/inactive slice, see gNB_scheduler_slice_ctrl.h)
    if (min_ratio < 0 || min_ratio > 100 || max_ratio < 0 || max_ratio > 100 || dedicated_ratio < 0 || dedicated_ratio > 100) {
      LOG_W(NR_MAC, "Slice (SST=%d SD=0x%x): ratio out of 0..100 (min=%d max=%d ded=%d), entry ignored\n",
            sst, sd, min_ratio, max_ratio, dedicated_ratio);
      continue;
    }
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

  /* Optional level-1 network-slice policy for INTER_UE_SLICE_SCHED, keyed by
   * SST: "nsPolicyRatio": [{"sst": 1, "max_ratio": 70}, ...]. Ignored by
   * everything else, so old policy files and flag-off behaviour are unchanged. */
  struct json_object *ns_array;
  if (json_object_object_get_ex(s_obj, "nsPolicyRatio", &ns_array) && json_object_get_type(ns_array) == json_type_array) {
    for (int i = 0; i < json_object_array_length(ns_array); i++) {
      struct json_object *o = json_object_array_get_idx(ns_array, i), *sst_obj, *max_obj;
      if (!json_object_object_get_ex(o, "sst", &sst_obj) || !json_object_object_get_ex(o, "max_ratio", &max_obj))
        continue;
      const int ns_sst = json_object_get_int(sst_obj);
      const int ns_max = json_object_get_int(max_obj);
      if (ns_sst < 0 || ns_sst > 255 || ns_max < 0 || ns_max > 100)
        continue;
      interue_ns_ratio[ns_sst] = ns_max;
      interue_ns_policy = true;
      LOG_I(NR_MAC, "Network slice (level 1, SST=%d): max=%d%%\n", ns_sst, ns_max);
    }
  }

  // Validate total ratios (same check as the runtime API, nr_slice_ctrl_*)
  const int sums_rc = nr_slice_ctrl_check_sums(mac);
  if (sums_rc != NR_SLICE_CTRL_OK) {
    LOG_W(NR_MAC, "Slice policy: %s, resetting min/dedicated ratios to 0\n", nr_slice_ctrl_strerror(sums_rc));
    SL_iterator(SL_info->list, SL) {
      SL->spolicy.min_ratio = 0;
      SL->spolicy.dedicated_ratio = 0;
    }
  }

  json_object_put(s_obj);  // Free JSON object
  LOG_I(NR_MAC, "Slice policy update complete\n");
}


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


static int comparator(const void *p, const void *q)
{
  const UEsched_t *pp = p;
  const UEsched_t *qq = q;
  /* inter-UE slice deficit first (all 0 when INTER_UE_SLICE_SCHED is off) */
  if (pp->slice_prio < qq->slice_prio)
    return 1;
  else if (pp->slice_prio > qq->slice_prio)
    return -1;
  if (pp->coef < qq->coef)
    return 1;
  else if (pp->coef > qq->coef)
    return -1;
  return 0;
}

/* v8.7.0 TDM: apply the smooth-WRR credit update for the slice picked in
 * nr_dlsch_preprocessor() -- but only once a new-transmission PDSCH has really
 * been scheduled for it in this slot. The preprocessor runs on every DL slot
 * (incl. the mixed slot), yet in the 7D/1S/2U pattern ~2 of the 8 DL slots per
 * TDD period carry no PDSCH (the PUCCH F0 HARQ-ACK occasions are full, see
 * nr_acknack_scheduling(); also HARQ retx, CCE failure, no free HARQ pid).
 * Debiting on those slots made the SWRR pick sequence (period sum_w/gcd = 20
 * for 7 slices) alias with the fixed dead-slot positions, so particular pick
 * positions -- and therefore particular slices -- were dropped systematically.
 * Advancing the WRR only on served slots makes shares exact over the slots
 * that actually carry data. */
static void nr_dl_tdm_commit(gNB_MAC_INST *mac, NR_UE_sched_ctrl_t *sc, int rbSize)
{
  const uint32_t mask = sc->dl_tdm_competing;
  const int picked = sc->slice_for_this_sched;
  sc->dl_tdm_competing = 0;
  if (mask == 0 || picked <= 0 || picked > MAX_NUM_SLICE || !(mask & (1u << picked)) || rbSize <= 0)
    return;
  /* Charge in PRBs actually used: equal to slot counting when every PDSCH is
   * full-BWP (backlogged), and a slice that only fills part of the BWP is not
   * charged for PRBs it left unused. Separate credit sets per slot class
   * (normal / mixed) keep each slice's share of the short mixed-slot PDSCH
   * proportional too, so PRB and byte shares both follow max_ratio. */
  int32_t *cr = sc->dl_slice_credits[sc->dl_tdm_class & 1];
  for (int sid = 1; sid <= MAX_NUM_SLICE; sid++) {
    if (!(mask & (1u << sid)) || !mac->SL_info.list[sid])
      continue;
    cr[sid] += mac->SL_info.list[sid]->spolicy.max_ratio * rbSize;
  }
  cr[picked] -= sc->dl_tdm_competing_sum * rbSize;
}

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

  /* INTER_UE_SLICE_SCHED: order UEs by slice deficit, then PF */
  interue_slice_t *iu = interue_slice_mode() && mac->dl_num_slice > 1 ? &interue_dl : NULL;
  const int slot_rbs = n_rb_sched[0];
  if (iu)
    interue_slice_begin(iu);

  /* Loop UE_info->list to check retransmission */
  UE_iterator(UE_list, UE) {
    NR_UE_sched_ctrl_t *sched_ctrl = &UE->UE_sched_ctrl;
    NR_UE_DL_BWP_t *current_BWP = &UE->current_DL_BWP;

    if (!nr_mac_ue_is_active(UE))
      continue;

    NR_mac_dir_stats_t *stats = &UE->mac_stats.dl;
    /* get the PID of a HARQ process awaiting retrnasmission, or -1 otherwise */
    int harq_pid = sched_ctrl->retrans_dl_harq.head;

    /* Calculate Throughput */
    const float a = 0.01f;
    const uint32_t b = stats->current_bytes;
    UE->dl_thr_ue = (1 - a) * UE->dl_thr_ue + a * b;

    stats->current_bytes = 0;
    stats->current_rbs = 0;

    /* Check if this UE should get TA. If we add the CE, ta_apply will be reset */
    if (frame == sched_ctrl->ta_frame)
      sched_ctrl->ta_apply = true;

    int total_rem_ues = 0;
    for (int i = 0; i < num_beams; i++)
      total_rem_ues += remainUEs[i];
    if (total_rem_ues == 0)
      continue;

    /* retransmission */
    if (harq_pid >= 0) {
      NR_beam_alloc_t beam = beam_allocation_procedure(&mac->beam_info, frame, slot, UE->UE_beam_index, slots_per_frame);
      bool sch_ret = beam.idx >= 0;
      /* Allocate retransmission */
      if (sch_ret) {
        const int rb_before = n_rb_sched[beam.idx];
        sch_ret = allocate_dl_retransmission(mac, pp_pdsch, &n_rb_sched[beam.idx], UE, beam.idx, harq_pid);
        if (iu && sch_ret) {
          const int sid = interue_ue_group(mac, sched_ctrl, true);
          interue_slice_mark(iu, sid);
          interue_slice_account(iu, sid, rb_before - n_rb_sched[beam.idx]);
        }
      }
      if (!sch_ret) {
        LOG_D(NR_MAC, "[UE %04x][%4d.%2d] DL retransmission could not be allocated\n", UE->rnti, frame, slot);
        reset_beam_status(&mac->beam_info, frame, slot, UE->UE_beam_index, slots_per_frame, beam.new_beam);
        continue;
      }
      /* reduce max_num_ue once we are sure UE can be allocated, i.e., has CCE */
      remainUEs[beam.idx]--;

    } else {
      /* a slice with buffered data competes even while its UE waits for HARQ */
      if (iu && sched_ctrl->num_total_bytes > 0)
        interue_slice_mark(iu, interue_ue_group(mac, sched_ctrl, true));

      /* skip this UE if there are no free HARQ processes. This can happen e.g.
       * if the UE disconnected in L2sim, in which case the gNB is not notified
       * (this can be considered a design flaw) */
      if (sched_ctrl->available_dl_harq.head < 0) {
        LOG_D(NR_MAC, "[UE %04x][%4d.%2d] UE has no free DL HARQ process, skipping\n",
              UE->rnti,
              frame,
              slot);
        continue;
      }

      update_dlsch_buffer(mac, pp_pdsch->frame, pp_pdsch->slot, UE);
      nr_ul_tag_expire(mac, sched_ctrl, pp_pdsch->frame, pp_pdsch->slot);

      if (!dlsch_to_schedule(sched_ctrl, frame))
        continue;

      /* Calculate coeff */
      const NR_bler_options_t *bo = &mac->dl_bler;
      const int max_mcs_table = current_BWP->mcsTableIdx == 1 ? 27 : 28;
      const int max_mcs = min(sched_ctrl->dl_max_mcs, max_mcs_table);
      int selected_mcs;
      if (bo->harq_round_max == 1) {
        int new_mcs = min(bo->max_mcs, max_mcs);
        selected_mcs = max(bo->min_mcs, new_mcs);
        sched_ctrl->dl_bler_stats.mcs = selected_mcs;
      } else
        selected_mcs = get_mcs_from_bler(bo, stats, &sched_ctrl->dl_bler_stats, max_mcs, frame);
      int l = get_dl_nrOfLayers(sched_ctrl, current_BWP->dci_format);
      const uint8_t Qm = nr_get_Qm_dl(selected_mcs, current_BWP->mcsTableIdx);
      const uint16_t R = nr_get_code_rate_dl(selected_mcs, current_BWP->mcsTableIdx);
      uint32_t tbs = nr_compute_tbs(Qm,
                                    R,
                                    1, /* rbSize */
                                    10, /* hypothetical number of slots */
                                    0, /* N_PRB_DMRS * N_DMRS_SLOT */
                                    0 /* N_PRB_oh, 0 for initialBWP */,
                                    0 /* tb_scaling */,
                                    l) >> 3;
      float coeff_ue = (float) tbs / UE->dl_thr_ue;
      LOG_D(NR_MAC, "[UE %04x][%4d.%2d] b %d, thr_ue %f, tbs %d, coeff_ue %f\n",
            UE->rnti,
            frame,
            slot,
            b,
            UE->dl_thr_ue,
            tbs,
            coeff_ue);
      /* Create UE_sched list for UEs eligible for new transmission*/
      UE_sched[numUE].coef = coeff_ue;
      UE_sched[numUE].UE = UE;
      UE_sched[numUE].selected_mcs = selected_mcs;
      if (iu) {
        UE_sched[numUE].sid = interue_ue_group(mac, sched_ctrl, true);
        UE_sched[numUE].slice_prio = interue_slice_prio(iu, UE_sched[numUE].sid);
      }
      numUE++;
    }
  }

  if (iu && (numUE > 0 || interue_slice_any_used(iu)))
    iu->opportunity = true;
  qsort(UE_sched, numUE, sizeof(UEsched_t), comparator);
  UEsched_t *iterator = UE_sched;

  const int min_rbSize = 5;

  /* Loop UE_sched to find max coeff and allocate transmission */
  while (iterator->UE != NULL) {

    NR_UE_sched_ctrl_t *sched_ctrl = &iterator->UE->UE_sched_ctrl;
    const uint16_t rnti = iterator->UE->rnti;
    LOG_D(NR_MAC, "[UE %04x] slice_for_this_sched=%d before alloc\n", rnti, sched_ctrl->slice_for_this_sched);

    NR_UE_DL_BWP_t *dl_bwp = &iterator->UE->current_DL_BWP;
    NR_UE_UL_BWP_t *ul_bwp = &iterator->UE->current_UL_BWP;

    if (sched_ctrl->available_dl_harq.head < 0) {
      LOG_D(NR_MAC, "[UE %04x][%4d.%2d] UE has no free DL HARQ process, skipping\n",
            iterator->UE->rnti,
            frame,
            slot);
      iterator++;
      continue;
    }

    /* INTER_UE_SLICE_SCHED=2: slice over its hard cap waits */
    if (iu && !interue_slice_may_send(iu, iterator->sid)) {
      iterator++;
      continue;
    }

    NR_beam_alloc_t beam = beam_allocation_procedure(&mac->beam_info, frame, slot, iterator->UE->UE_beam_index, slots_per_frame);

    if (beam.idx < 0) {
      // no available beam
      iterator++;
      continue;
    }
    const int rb_before = n_rb_sched[beam.idx];
    if (remainUEs[beam.idx] == 0 || n_rb_sched[beam.idx] < min_rbSize) {
      reset_beam_status(&mac->beam_info, frame, slot, iterator->UE->UE_beam_index, slots_per_frame, beam.new_beam);
      iterator++;
      continue;
    }

    /* MCS has been set above */
    int tda = get_dl_tda(mac, slot);
    AssertFatal(tda >= 0,"Unable to find PDSCH time domain allocation in list\n");

    const int coresetid = sched_ctrl->coreset->controlResourceSetId;
    NR_tda_info_t tda_info = get_dl_tda_info(dl_bwp,
                                            sched_ctrl->search_space->searchSpaceType->present,
                                            tda,
                                            scc->dmrs_TypeA_Position,
                                            1,
                                            TYPE_C_RNTI_,
                                            coresetid,
                                            false);
    AssertFatal(tda_info.valid_tda, "Invalid TDA from get_dl_tda_info\n");

    const uint16_t slbitmap = SL_to_bitmap(tda_info.startSymbolIndex, tda_info.nrOfSymbols);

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

    if (max_rbSize < min_rbSize) {
      LOG_D(NR_MAC,
            "(%d.%d) Cannot schedule RNTI %04x, rbStart %d, rbSize %d, rbStop %d\n",
            frame,
            slot,
            rnti,
            rbStart,
            max_rbSize,
            rbStop);
      reset_beam_status(&mac->beam_info, frame, slot, iterator->UE->UE_beam_index, slots_per_frame, beam.new_beam);
      iterator++;
      continue;
    }

    int CCEIndex = get_cce_index(mac,
                                 CC_id,
                                 slot,
                                 iterator->UE->rnti,
                                 &sched_ctrl->aggregation_level,
                                 beam.idx,
                                 sched_ctrl->search_space,
                                 sched_ctrl->coreset,
                                 &sched_ctrl->sched_pdcch,
                                 sched_ctrl->pdcch_cl_adjust);
    if (CCEIndex < 0) {
      sched_ctrl->dl_cce_fail++;
      LOG_D(NR_MAC, "[UE %04x][%4d.%2d] could not find free CCE for DL DCI\n", rnti, frame, slot);
      reset_beam_status(&mac->beam_info, frame, slot, iterator->UE->UE_beam_index, slots_per_frame, beam.new_beam);
      iterator++;
      continue;
    }

    /* Find PUCCH occasion: if it fails, undo CCE allocation (undoing PUCCH
    * allocation after CCE alloc fail would be more complex) */

    int alloc = -1;
    if (!get_FeedbackDisabled(iterator->UE->sc_info.downlinkHARQ_FeedbackDisabled_r17, sched_ctrl->available_dl_harq.head)) {
      int r_pucch = nr_get_pucch_resource(sched_ctrl->coreset, ul_bwp->pucch_Config, CCEIndex);
      alloc = nr_acknack_scheduling(mac, iterator->UE, frame, slot, iterator->UE->UE_beam_index, r_pucch, 0);
      if (alloc < 0) {
        LOG_D(NR_MAC, "[UE %04x][%4d.%2d] could not find PUCCH for DL DCI\n", rnti, frame, slot);
        reset_beam_status(&mac->beam_info, frame, slot, iterator->UE->UE_beam_index, slots_per_frame, beam.new_beam);
        iterator++;
        continue;
      }
    }

    sched_ctrl->cce_index = CCEIndex;
    fill_pdcch_vrb_map(mac, CC_id, &sched_ctrl->sched_pdcch, CCEIndex, sched_ctrl->aggregation_level, beam.idx);

    int l = get_dl_nrOfLayers(sched_ctrl, dl_bwp->dci_format);
    NR_sched_pdsch_t sched_pdsch = {
      // rbSize below
      .rbStart = rbStart,
      .mcs = iterator->selected_mcs,
      .R = nr_get_code_rate_dl(iterator->selected_mcs, dl_bwp->mcsTableIdx),
      .Qm = nr_get_Qm_dl(iterator->selected_mcs, dl_bwp->mcsTableIdx),
      // tb_size below
      .dl_harq_pid = sched_ctrl->available_dl_harq.head,
      .pucch_allocation = alloc,
      .pm_index = get_pm_index(mac, iterator->UE, dl_bwp->dci_format, l, mac->radio_config.pdsch_AntennaPorts.XP),
      .nrOfLayers = l,
      .bwp_info = bwp_info,
      .dmrs_parms = get_dl_dmrs_params(scc, dl_bwp, &tda_info, l),
      .time_domain_allocation = tda,
      .tda_info = tda_info,
    };

    sched_pdsch.action = NULL;
    int srb1 = 1;
    /* everything that's only 3 bytes is an ack. To be safe, use a bit more. */
    if (iterator->UE->reconfigCellGroup && sched_ctrl->rlc_status[srb1].bytes_in_buffer > 10)
      sched_pdsch.action = ack_reconfig;

    // Fix me: currently, the RLC does not give us the total number of PDUs
    // awaiting. Therefore, for the time being, we put a fixed overhead of 12
    // (for 4 PDUs) and optionally + 2 for TA. Once RLC gives the number of
    // PDUs, we replace with 3 * numPDUs
    const int oh = 3 * 4 + (sched_ctrl->ta_apply ? 2 : 0) + (sched_ctrl->ul_slice_hint_pending >= 0 ? 4 : 0)
                   + sched_ctrl->ul_tag_n * (1 + sizeof(NR_MAC_CE_UL_GRANT_SLICE_TAG));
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

    /* Multi-PDSCH gate. By design (line 1548 in nr_dlsch_preprocessor), P1
     * runs in byte-budget mode (slice_for_this_sched == -2) carrying mixed
     * slice content, and P2 is a per-slice "bonus". Requiring per-slice mode
     * here would never let the gate fire.
     *
     * Defensive guards in place:
     *  - Drop the SL_info.list fallback (picked stale empty slices).
     *  - Require avail_slice_list[k].bytes > 0 on the chosen slice.
     *  - Skip if any LCID < 4 has buffered data (RRC corruption risk).
     *  - HARQ list ops are skipped on the worker thread (race with main). */
    if (mac->multi_pdsch_enable
        && mac->dl_num_slice > 1
        && sched_ctrl->num_slice_d > 1
        && sched_ctrl->available_dl_harq.head >= 0
        && n_rb_sched[beam.idx] >= min_rbSize
        && !multi_pdsch_worker_busy(mac)) {

      /* Pick next active data slice — must be different from P1's slice AND
       * have actual buffered data bytes. The previous fallback that walked
       * mac->SL_info.list picked slices with zero bytes, causing PDSCH 2 to
       * be filled with empty/stale content (UE then mis-decoded both PDSCHs
       * and dropped). Only consider entries in avail_slice_list with bytes>0. */
      int next_sid = -1;
      uint32_t next_sid_bytes = 0;
      for (int k = 0; k < sched_ctrl->num_slice_d; k++) {
        int sid = sched_ctrl->avail_slice_list[k].sid;
        if (sid > 0 && sid != sched_ctrl->slice_for_this_sched
            && sched_ctrl->avail_slice_list[k].bytes > 0
            && !(sid <= MAX_NUM_SLICE && mac->SL_info.list[sid] && mac->SL_info.list[sid]->spolicy.max_ratio == 0)) {
          next_sid = sid;
          next_sid_bytes = sched_ctrl->avail_slice_list[k].bytes;
          break;
        }
      }

      /* Also require no control-plane (SRB) data is buffered.
       * During attach / RRC-reconfig, SRB1/2/3 (LCID < 4) may have bytes; if
       * we trigger multi-PDSCH then, control bytes get split across two
       * PDSCHs and UE-side decode breaks the connection (RNTI churn). */
      bool srb_has_data = false;
      for (int lc = 0; lc < seq_arr_size(&sched_ctrl->lc_config); ++lc) {
        const nr_lc_config_t *c = seq_arr_at(&sched_ctrl->lc_config, lc);
        if (c->lcid < 4 && sched_ctrl->rlc_status[c->lcid].bytes_in_buffer > 0) {
          srb_has_data = true;
          break;
        }
      }
      if (srb_has_data) next_sid = -1;

      if (next_sid > 0) {
        (void)next_sid_bytes;  /* may be useful for adaptive sizing later */
        /* Find a contiguous free PRB range right after PDSCH 1. */
        int rbStart2 = sched_pdsch.rbStart + sched_pdsch.rbSize;
        while (rbStart2 < rbStop && (rballoc_mask[rbStart2 + bwp_start] & slbitmap))
          rbStart2++;
        uint16_t max_rbSize2 = 0;
        while (rbStart2 + max_rbSize2 <= rbStop && !(rballoc_mask[rbStart2 + max_rbSize2 + bwp_start] & slbitmap))
          max_rbSize2++;

        if (max_rbSize2 >= min_rbSize) {
          NR_SearchSpace_t        *ss2 = sched_ctrl->search_space_2 ? sched_ctrl->search_space_2 : sched_ctrl->search_space;
          NR_ControlResourceSet_t *cs2 = sched_ctrl->coreset_2      ? sched_ctrl->coreset_2      : sched_ctrl->coreset;
          int agg2 = sched_ctrl->aggregation_level;
          int CCEIndex2 = get_cce_index(mac, CC_id, slot, rnti, &agg2, beam.idx,
                                        ss2, cs2, &sched_ctrl->sched_pdcch, sched_ctrl->pdcch_cl_adjust);
          if (CCEIndex2 >= 0 && CCEIndex2 != CCEIndex) {
            int r_pucch2 = nr_get_pucch_resource(sched_ctrl->coreset, ul_bwp->pucch_Config, CCEIndex2);
            int alloc2   = nr_acknack_scheduling(mac, iterator->UE, frame, slot,
                                                 iterator->UE->UE_beam_index, r_pucch2, 0);
            if (alloc2 >= 0) {
              fill_pdcch_vrb_map(mac, CC_id, &sched_ctrl->sched_pdcch, CCEIndex2,
                                 sched_ctrl->aggregation_level, beam.idx);

              /* === Pre-reserve shared counters === */
              multi_pdsch_job_t *job = mac->multi_pdsch_job;

              NR_sched_pdsch_t sched_pdsch2 = {
                .rbStart      = rbStart2,
                .mcs          = iterator->selected_mcs,
                .R            = sched_pdsch.R,
                .Qm           = sched_pdsch.Qm,
                .pucch_allocation = alloc2,
                .pm_index     = sched_pdsch.pm_index,
                .nrOfLayers   = sched_pdsch.nrOfLayers,
                .bwp_info     = bwp_info,
                .dmrs_parms   = sched_pdsch.dmrs_parms,
                .time_domain_allocation = tda,
                .tda_info     = tda_info,
              };
              sched_pdsch2.action = NULL;
              nr_find_nb_rb(sched_pdsch2.Qm, sched_pdsch2.R, 1, sched_pdsch2.nrOfLayers,
                            tda_info.nrOfSymbols,
                            sched_pdsch2.dmrs_parms.N_PRB_DMRS * sched_pdsch2.dmrs_parms.N_DMRS_SLOT,
                            sched_ctrl->num_total_bytes, min_rbSize, max_rbSize2,
                            &sched_pdsch2.tb_size, &sched_pdsch2.rbSize);

              /* P1 uses head (already set at line ~1237: sched_pdsch.dl_harq_pid =
               * available_dl_harq.head). For P2 we pop the SECOND entry — pop head
               * (which is P1's pid), reserve P2's pid (the new head), then push
               * P1's pid back to the front so P1's post_process_dlsch can remove
               * it normally. We need at least 2 HARQ pids. */
              int p1_harq = sched_ctrl->available_dl_harq.head;
              if (p1_harq < 0 || sched_ctrl->available_dl_harq.next[p1_harq] < 0) {
                __atomic_fetch_add(&mac->multi_pdsch_stats.busy_skip, 1, __ATOMIC_RELAXED);
              } else {
                remove_front_nr_list(&sched_ctrl->available_dl_harq); /* pop P1's */
                int p2_harq = sched_ctrl->available_dl_harq.head;     /* now P2's */
                remove_front_nr_list(&sched_ctrl->available_dl_harq); /* pop P2's */
                add_front_nr_list(&sched_ctrl->available_dl_harq, p1_harq); /* push P1 back */
                sched_pdsch2.dl_harq_pid = p2_harq;
                sched_ctrl->harq_processes[p2_harq].sched_pdsch = sched_pdsch2;

                /* Reserve 2 dl_tti slots, 1 tx_req slot, 1 pdu_index. */
                int p2_pdcch_slot = pp_pdsch->dl_req->nPDUs++;
                int p2_pdsch_slot = pp_pdsch->dl_req->nPDUs++;
                int p2_tx_slot    = pp_pdsch->TX_req->Number_of_PDUs++;
                int p2_pdu_index  = mac->pdu_index[CC_id]++;

                /* Snapshot inputs into job. */
                job->mac      = mac;
                job->UE       = iterator->UE;
                job->pp_pdsch = (struct post_process_pdsch_s *)pp_pdsch;
                memcpy(job->sched_pdsch_2_blob, &sched_pdsch2, sizeof(sched_pdsch2));
                job->coreset_2 = cs2;
                job->ss_2      = ss2;
                memcpy(job->sched_pdcch_2_blob, &sched_ctrl->sched_pdcch_2, sizeof(NR_sched_pdcch_t));
                job->cce_index_2          = CCEIndex2;
                job->aggregation_2        = agg2;
                job->slice_for_this_sched_2 = next_sid;
                job->p2_pdcch_slot        = p2_pdcch_slot;
                job->p2_pdsch_slot        = p2_pdsch_slot;
                job->p2_tx_slot           = p2_tx_slot;
                job->p2_pdu_index         = p2_pdu_index;

                /* Mark P2's PRBs reserved in the mask. */
                n_rb_sched[beam.idx] -= sched_pdsch2.rbSize;
                for (int rb = 0; rb < sched_pdsch2.rbSize; rb++)
                  rballoc_mask[rb + sched_pdsch2.rbStart + bwp_start] |= slbitmap;

                /* Pre-allocate transport block buffer for P2's HARQ. */
                uint8_t *tb_buf = allocate_transportBlock_buffer(
                    &sched_ctrl->harq_processes[p2_harq].transportBlock,
                    sched_pdsch2.tb_size);
                (void)tb_buf;

                /* Worker uses snapshot pointers stored in the job (override_*)
                 * — no need to swap sched_ctrl. Worker can run in parallel
                 * with the main thread's P1 compute. */
                multi_pdsch_worker_submit(mac);

                /* === Main thread runs P1 normally (in parallel with worker P2) === */
                post_process_dlsch(mac, pp_pdsch, iterator->UE, &sched_pdsch);
                n_rb_sched[beam.idx] -= sched_pdsch.rbSize;
                for (int rb = 0; rb < sched_pdsch.rbSize; rb++)
                  rballoc_mask[rb + sched_pdsch.rbStart + bwp_start] |= slbitmap;

                /* === Join worker, then commit or rollback === */
                bool ok = multi_pdsch_worker_join(mac, MULTI_PDSCH_WORKER_TIMEOUT_US);
                if (!ok && multi_pdsch_worker_busy(mac)) {
                  /* Race avoidance: worker still mid-compute holding nothing.
                   * If main returned now, sched_lock would release at the
                   * outer scheduler (gNB_scheduler.c:264) while worker is
                   * still running, and worker's nr_write_ce_dlsch_pdu()
                   * trylock-sched_lock assertion would fire.
                   * Wait it out — accept a one-slot delay over a crash. */
                  ok = multi_pdsch_worker_join(mac, 5000);  /* 5ms extended */
                  AssertFatal(ok || !multi_pdsch_worker_busy(mac),
                              "[Multi-PDSCH] worker stuck >5ms — bug in worker compute path");
                  if (!ok)
                    __atomic_fetch_add(&mac->multi_pdsch_stats.timeout, 1, __ATOMIC_RELAXED);
                }
                if (ok) {
                  commit_staged_pdsch(pp_pdsch, job, sched_ctrl, mac);
                  if (mac->multi_pdsch_debug)
                    LOG_I(NR_MAC, "[UE %04x][%d.%d] Multi-PDSCH OK: P1 s=%d rb=%d-%d | P2 s=%d rb=%d-%d\n",
                          rnti, frame, slot,
                          sched_ctrl->avail_slice_list[0].sid,
                          sched_pdsch.rbStart, sched_pdsch.rbStart + sched_pdsch.rbSize,
                          next_sid,
                          sched_pdsch2.rbStart, sched_pdsch2.rbStart + sched_pdsch2.rbSize);
                } else {
                  rollback_multi_pdsch(pp_pdsch, job, sched_ctrl, mac, CC_id);
                  /* Clear the speculative mask reservation for P2. */
                  n_rb_sched[beam.idx] += sched_pdsch2.rbSize;
                  for (int rb = 0; rb < sched_pdsch2.rbSize; rb++)
                    rballoc_mask[rb + sched_pdsch2.rbStart + bwp_start] &= ~slbitmap;
                }

                /* P1 has been processed; signal the outer if to skip the legacy fallback. */
                mp_done = true;
              }
            }
          }
        }
      }
    }

    if (!mp_done) {
      post_process_dlsch(mac, pp_pdsch, iterator->UE, &sched_pdsch);

      /* transmissions: directly allocate */
      n_rb_sched[beam.idx] -= sched_pdsch.rbSize;

      for (int rb = 0; rb < sched_pdsch.rbSize; rb++)
        rballoc_mask[rb + sched_pdsch.rbStart + bwp_start] |= slbitmap;
    }

    if (iu)
      interue_slice_account(iu, iterator->sid, rb_before - n_rb_sched[beam.idx]);
    /* v8.7.0: new-tx PDSCH scheduled for the TDM-picked slice -> advance WRR.
     * TDM charges the PRBs used; FDM_ROUND_ROBIN (PRB range pinned per slice)
     * keeps charging one full slot per pick, as before. */
    nr_dl_tdm_commit(mac, sched_ctrl, tdm_rr ? sched_pdsch.rbSize : bwp_info.bwpSize);
    remainUEs[beam.idx]--;
    iterator++;
  }
  if (iu)
    interue_slice_end(iu, mac, slot_rbs, "DL");
}

static void nr_dlsch_preprocessor(gNB_MAC_INST *mac, post_process_pdsch_t *pp_pdsch)
{
  NR_UEs_t *UE_info = &mac->UE_info;

  if (UE_info->connected_ue_list[0] == NULL)
    return;

  NR_ServingCellConfigCommon_t *scc = mac->common_channels[0].ServingCellConfigCommon;
  int bw = scc->downlinkConfigCommon->frequencyInfoDL->scs_SpecificCarrierList.list.array[0]->carrierBandwidth;
  int num_beams = mac->beam_info.beam_allocation ? mac->beam_info.beams_per_period : 1;
  int n_rb_sched[num_beams];
  for (int i = 0; i < num_beams; i++)
    n_rb_sched[i] = bw;

  int average_agg_level = 4; // TODO find a better estimation
  int max_sched_ues = bw / (average_agg_level * NR_NB_REG_PER_CCE);

  // FAPI cannot handle more than MAX_DCI_CORESET DCIs
  max_sched_ues = min(max_sched_ues, MAX_DCI_CORESET);

  // Slice-aware scheduling
  if (mac->dl_num_slice > 1) {
    LOG_D(NR_MAC, "=== FREQ-DOMAIN SLICE SCHEDULING: dl_num_slice=%d ===\n", mac->dl_num_slice);
    UE_iterator(UE_info->connected_ue_list, UE) {
      update_dlsch_buffer(mac, pp_pdsch->frame, pp_pdsch->slot, UE);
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
        /* Credit-based weighted selection (smooth weighted round robin).
         * v8.7.0: the pick here is only tentative; credits move in
         * nr_dl_tdm_commit() (pf_dl) once a PDSCH is really scheduled for
         * the picked slice, charged per PRB and per slot class. */
        int n_active = sc->num_slice_d;
        int picked = 0;
        uint32_t competing_out = 0;
        int32_t competing_sum_out = 0;
        /* v8.7.0: slot class -- the TDD mixed slot (short PDSCH, TDA 2) has
         * its own credit set; everything else is class 0 */
        const uint8_t cls = get_dl_tda(mac, pp_pdsch->slot) == 2 ? 1 : 0;
        const int32_t *cr = sc->dl_slice_credits[cls];
        /* expected charge of this slot (full BWP) for the SWRR look-ahead */
        const int32_t nrb_est = UE2->current_DL_BWP.BWPSize > 0 ? UE2->current_DL_BWP.BWPSize : 1;
        if (n_active == 1) {
          int sid = sc->avail_slice_list[0].sid;
          if (sid > 0 && sc->avail_slice_list[0].bytes > 0 && !(mac->SL_info.list[sid] && mac->SL_info.list[sid]->spolicy.max_ratio == 0))
            picked = sid;
        } else if (n_active > 1) {
          int best_sid = -1;
          int32_t best_credit = INT32_MIN;
          int32_t sum_active = 0; // v8.6.0: sum of competing slices' ratios
          uint32_t competing = 0;
          for (int k = 0; k < n_active; k++) {
            int sid = sc->avail_slice_list[k].sid;
            if (sid <= 0 || sid > MAX_NUM_SLICE) continue;
            if (sc->avail_slice_list[k].bytes == 0) continue;
            int ratio = 100;
            if (mac->SL_info.list[sid]) ratio = mac->SL_info.list[sid]->spolicy.max_ratio;
            if (ratio == 0)
              continue; // pooled/inactive slice: no credit, never picked
            /* v8.7.0: tentative credit only; the update (credit += ratio for
             * every competitor, winner -= sum) is applied by nr_dl_tdm_commit()
             * in pf_dl() once a PDSCH is actually scheduled for the winner. */
            const int32_t cand = cr[sid] + ratio * nrb_est;
            competing |= 1u << sid;
            sum_active += ratio;
            if (cand > best_credit) {
              best_credit = cand;
              best_sid = sid;
            }
          }
          if (best_sid > 0) {
            picked = best_sid;
            /* v8.6.0: debit the sum of the competing ratios (smooth weighted
             * round robin) instead of a fixed 100: identical when the
             * competing ratios sum to 100, and still exactly proportional
             * when they don't (idle or pooled slice, runtime ratios not
             * summing to 100). With 100, 10:30 alone gave ~40:60. */
            competing_out = competing;
            competing_sum_out = sum_active;
          }
        }
        sc->slice_for_this_sched = picked;
        sc->dl_tdm_competing = competing_out;
        sc->dl_tdm_competing_sum = competing_sum_out;
        sc->dl_tdm_class = cls;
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
                  n_active > 0 && sc->avail_slice_list[0].sid > 0 ? cr[sc->avail_slice_list[0].sid] : 0,
                  n_active > 1 && sc->avail_slice_list[1].sid > 0 ? cr[sc->avail_slice_list[1].sid] : 0,
                  n_active > 2 && sc->avail_slice_list[2].sid > 0 ? cr[sc->avail_slice_list[2].sid] : 0);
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
nr_pp_impl_dl nr_init_dlsch_preprocessor(int CC_id)
{
  return nr_dlsch_preprocessor;
}

nfapi_nr_dl_tti_pdsch_pdu_rel15_t *prepare_pdsch_pdu(nfapi_nr_dl_tti_request_pdu_t *dl_tti_pdsch_pdu,
                                                     const gNB_MAC_INST *mac,
                                                     const NR_UE_info_t *UE,
                                                     const NR_sched_pdsch_t *sched_pdsch,
                                                     const NR_PDSCH_Config_t *pdsch_Config,
                                                     bool is_sib1,
                                                     int harq_round,
                                                     int rnti,
                                                     int beam_index,
                                                     int nl_tbslbrm,
                                                     int pdu_index)
{
  const NR_UE_DL_BWP_t *dl_bwp = UE ? &UE->current_DL_BWP : NULL;
  const NR_ServingCellConfigCommon_t *scc = mac->common_channels[0].ServingCellConfigCommon;
  nfapi_nr_dl_tti_pdsch_pdu_rel15_t *pdsch_pdu = &dl_tti_pdsch_pdu->pdsch_pdu.pdsch_pdu_rel15;
  pdsch_pdu->pduBitmap = 0;
  pdsch_pdu->rnti = rnti;
  pdsch_pdu->pduIndex = pdu_index;
  pdsch_pdu->BWPSize  = sched_pdsch->bwp_info.bwpSize;
  pdsch_pdu->BWPStart = sched_pdsch->bwp_info.bwpStart;
  pdsch_pdu->SubcarrierSpacing = dl_bwp ? dl_bwp->scs : *scc->ssbSubcarrierSpacing;
  pdsch_pdu->CyclicPrefix = dl_bwp && dl_bwp->cyclicprefix ? *dl_bwp->cyclicprefix : 0;
  // Codeword information
  pdsch_pdu->NrOfCodewords = 1;
  pdsch_pdu->targetCodeRate[0] = sched_pdsch->R;
  pdsch_pdu->qamModOrder[0] = sched_pdsch->Qm;
  pdsch_pdu->mcsIndex[0] = sched_pdsch->mcs;
  pdsch_pdu->mcsTable[0] = dl_bwp ? dl_bwp->mcsTableIdx : 0;
  pdsch_pdu->rvIndex[0] = nr_get_rv(harq_round % 4);
  pdsch_pdu->TBSize[0] = sched_pdsch->tb_size;
  pdsch_pdu->dataScramblingId = pdsch_Config && pdsch_Config->dataScramblingIdentityPDSCH ? *pdsch_Config->dataScramblingIdentityPDSCH : *scc->physCellId;
  pdsch_pdu->nrOfLayers = sched_pdsch->nrOfLayers;
  pdsch_pdu->transmissionScheme = 0;
  pdsch_pdu->refPoint = is_sib1;
  // DMRS
  const NR_pdsch_dmrs_t *dmrs_parms = &sched_pdsch->dmrs_parms;
  pdsch_pdu->dlDmrsSymbPos = dmrs_parms->dl_dmrs_symb_pos;
  pdsch_pdu->dmrsConfigType = dmrs_parms->dmrsConfigType;
  pdsch_pdu->SCID = dmrs_parms->n_scid;
  pdsch_pdu->dlDmrsScramblingId = dmrs_parms->scrambling_id;
  pdsch_pdu->numDmrsCdmGrpsNoData = dmrs_parms->numDmrsCdmGrpsNoData;
  pdsch_pdu->dmrsPorts = (1 << sched_pdsch->nrOfLayers) - 1;  // FIXME with a better implementation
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
  const NR_tda_info_t *tda_info = &sched_pdsch->tda_info;
  pdsch_pdu->StartSymbolIndex = tda_info->startSymbolIndex;
  pdsch_pdu->NrOfSymbols = tda_info->nrOfSymbols;
  /* Check and validate PTRS values */
  if (dmrs_parms->phaseTrackingRS) {
    bool valid_ptrs_setup = set_dl_ptrs_values(dmrs_parms->phaseTrackingRS,
                                               pdsch_pdu->rbSize,
                                               pdsch_pdu->mcsIndex[0],
                                               pdsch_pdu->mcsTable[0],
                                               &pdsch_pdu->PTRSFreqDensity,
                                               &pdsch_pdu->PTRSTimeDensity,
                                               &pdsch_pdu->PTRSPortIndex,
                                               &pdsch_pdu->nEpreRatioOfPDSCHToPTRS,
                                               &pdsch_pdu->PTRSReOffset,
                                               pdsch_pdu->NrOfSymbols);
    if (valid_ptrs_setup)
      pdsch_pdu->pduBitmap |= 0x1; // Bit 0: pdschPtrs - Indicates PTRS included (FR2)
  }
  int dl_bw_tbslbrm = UE ? UE->sc_info.dl_bw_tbslbrm : sched_pdsch->bwp_info.bwpSize;
  pdsch_pdu->maintenance_parms_v3.tbSizeLbrmBytes = nr_compute_tbslbrm(pdsch_pdu->mcsTable[0], dl_bw_tbslbrm, nl_tbslbrm);
  pdsch_pdu->maintenance_parms_v3.ldpcBaseGraph = get_BG(sched_pdsch->tb_size << 3, sched_pdsch->R);
  // Precoding and beamforming
  pdsch_pdu->precodingAndBeamforming.num_prgs = 1;
  pdsch_pdu->precodingAndBeamforming.prg_size = pdsch_pdu->rbSize;
  pdsch_pdu->precodingAndBeamforming.dig_bf_interfaces = 1;
  pdsch_pdu->precodingAndBeamforming.prgs_list[0].pm_idx = sched_pdsch->pm_index; 
  pdsch_pdu->precodingAndBeamforming.prgs_list[0].dig_bf_interface_list[0].beam_idx = beam_index;
  return pdsch_pdu;
}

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

  const NR_ServingCellConfigCommon_t *scc = nr_mac->common_channels[CC_id].ServingCellConfigCommon;
  NR_UE_sched_ctrl_t *sched_ctrl = &UE->UE_sched_ctrl;
  NR_UE_DL_BWP_t *current_BWP = &UE->current_DL_BWP;

  const rnti_t rnti = UE->rnti;

  /* POST processing */
  const uint8_t nrOfLayers = sched_pdsch->nrOfLayers;
  const uint32_t TBS = sched_pdsch->tb_size;
  int8_t current_harq_pid = sched_pdsch->dl_harq_pid;

  if (current_harq_pid < 0) {
    /* PP has not selected a specific HARQ Process, get a new one */
    current_harq_pid = sched_ctrl->available_dl_harq.head;
    AssertFatal(current_harq_pid >= 0,
                "no free HARQ process available for UE %04x\n",
                UE->rnti);
    remove_front_nr_list(&sched_ctrl->available_dl_harq);
    sched_pdsch->dl_harq_pid = current_harq_pid;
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
  LOG_D(NR_MAC,
        "%4d.%2d [DLSCH/PDSCH/PUCCH] RNTI %04x DCI L %d start %3d RBs %3d startSymbol %2d nb_symbol %2d dmrspos %x MCS %2d nrOfLayers %d TBS %4d HARQ PID %2d round %d RV %d NDI %d dl_data_to_ULACK %d (%d.%d) PUCCH allocation %d TPC %d\n",
        frame,
        slot,
        rnti,
        sched_ctrl->aggregation_level,
        sched_pdsch->rbStart,
        sched_pdsch->rbSize,
        tda_info->startSymbolIndex,
        tda_info->nrOfSymbols,
        dmrs_parms->dl_dmrs_symb_pos,
        sched_pdsch->mcs,
        nrOfLayers,
        TBS,
        current_harq_pid,
        harq->round,
        nr_get_rv(harq->round % 4),
        harq->ndi,
        pucch ? pucch->timing_indicator : 0,
        pucch ? pucch->frame : 0,
        pucch ? pucch->ul_slot : 0,
        sched_pdsch->pucch_allocation,
        sched_ctrl->tpc1);
  DevAssert(sched_pdsch->rbSize > 0);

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

  /* PDCCH PDU: look up cached entry per CC/BWP/CORESET, or create it.
   * STAGED target writes to scratch; LIVE target uses cache + dl_req. */
  nfapi_nr_dl_tti_pdcch_pdu_rel15_t *pdcch_pdu = NULL;
  nfapi_nr_dl_tti_request_pdu_t     *dl_tti_pdcch_pdu = NULL;

  if (target->kind == TARGET_STAGED) {
    /* Worker path: never use the shared pdcch_pdu_idx cache. */
    dl_tti_pdcch_pdu = target->out_pdcch;
    memset(dl_tti_pdcch_pdu, 0, sizeof(nfapi_nr_dl_tti_request_pdu_t));
    dl_tti_pdcch_pdu->PDUType = NFAPI_NR_DL_TTI_PDCCH_PDU_TYPE;
    dl_tti_pdcch_pdu->PDUSize = (uint8_t)(2+sizeof(nfapi_nr_dl_tti_pdcch_pdu));
    pdcch_pdu = &dl_tti_pdcch_pdu->pdcch_pdu.pdcch_pdu_rel15;
    nr_configure_pdcch(pdcch_pdu, eff_coreset, eff_sched_pdcch);
    /* No cache write — main thread will install via commit_staged_pdsch. */
  } else {
    /* LIVE path: existing behaviour with optional pre-reserved slot index. */
    pdcch_pdu = nr_mac->pdcch_pdu_idx[CC_id][coresetid];
    if (!pdcch_pdu) {
      LOG_D(NR_MAC, "creating pdcch pdu, pdcch_pdu = NULL. \n");
      if (target->pdcch_slot >= 0) {
        dl_tti_pdcch_pdu = &target->dl_req->dl_tti_pdu_list[target->pdcch_slot];
      } else {
        dl_tti_pdcch_pdu = &pdsch->dl_req->dl_tti_pdu_list[pdsch->dl_req->nPDUs];
        pdsch->dl_req->nPDUs += 1;
      }
      memset(dl_tti_pdcch_pdu, 0, sizeof(nfapi_nr_dl_tti_request_pdu_t));
      dl_tti_pdcch_pdu->PDUType = NFAPI_NR_DL_TTI_PDCCH_PDU_TYPE;
      dl_tti_pdcch_pdu->PDUSize = (uint8_t)(2+sizeof(nfapi_nr_dl_tti_pdcch_pdu));
      pdcch_pdu = &dl_tti_pdcch_pdu->pdcch_pdu.pdcch_pdu_rel15;
      LOG_D(NR_MAC,"Trying to configure DL pdcch for UE %04x, bwp %d, cs %d\n", UE->rnti, bwp_id, coresetid);
      NR_ControlResourceSet_t *coreset = sched_ctrl->coreset;
      nr_configure_pdcch(pdcch_pdu, coreset, &sched_ctrl->sched_pdcch);
      nr_mac->pdcch_pdu_idx[CC_id][coresetid] = pdcch_pdu;
    }
  }

  nfapi_nr_dl_tti_request_pdu_t *dl_tti_pdsch_pdu;
  if (target->kind == TARGET_STAGED) {
    dl_tti_pdsch_pdu = target->out_pdsch;
  } else if (target->pdsch_slot >= 0) {
    dl_tti_pdsch_pdu = &target->dl_req->dl_tti_pdu_list[target->pdsch_slot];
  } else {
    dl_tti_pdsch_pdu = &pdsch->dl_req->dl_tti_pdu_list[pdsch->dl_req->nPDUs];
    pdsch->dl_req->nPDUs += 1;
  }
  memset(dl_tti_pdsch_pdu, 0, sizeof(nfapi_nr_dl_tti_request_pdu_t));
  dl_tti_pdsch_pdu->PDUType = NFAPI_NR_DL_TTI_PDSCH_PDU_TYPE;
  dl_tti_pdsch_pdu->PDUSize = (uint8_t)(2 + sizeof(nfapi_nr_dl_tti_pdsch_pdu));

  /* SCF222: PDU index incremented for each PDSCH PDU sent in TX control
   * message. This is used to associate control information to data and is
   * reset every slot. */
  const int pduindex = (target->pdu_index >= 0)
                         ? target->pdu_index
                         : nr_mac->pdu_index[CC_id]++;
  // TODO: verify the case where maxMIMO_Layers is NULL, in which case
  //       in principle maxMIMO_layers should be given by the maximum number of layers
  //       for PDSCH supported by the UE for the serving cell (5.4.2.1 of 38.212)
  long ue_supp_nl = ue_supported_dl_layers(scc, UE->capability);
  long maxMIMO_Layers = UE->sc_info.maxMIMO_Layers_PDSCH ? *UE->sc_info.maxMIMO_Layers_PDSCH : ue_supp_nl;
  if (maxMIMO_Layers < 1) {
    LOG_D(NR_MAC, "Both maxMIMO_Layers_PDSCH and UE supported layers are not present, defaulting to 1\n");
    maxMIMO_Layers = 1;
  }
  const int nl_tbslbrm = min(maxMIMO_Layers, 4);
  const uint16_t fapi_beam = convert_to_fapi_beam(UE->UE_beam_index, nr_mac->beam_info.beam_mode);
  nfapi_nr_dl_tti_pdsch_pdu_rel15_t *pdsch_pdu = prepare_pdsch_pdu(dl_tti_pdsch_pdu,
                                                                   nr_mac,
                                                                   UE,
                                                                   sched_pdsch,
                                                                   current_BWP->pdsch_Config,
                                                                   false,
                                                                   harq->round,
                                                                   rnti,
                                                                   fapi_beam,
                                                                   nl_tbslbrm,
                                                                   pduindex);


  LOG_D(NR_MAC,"Configuring DCI/PDCCH in %d.%d at CCE %d, rnti %x\n", frame,slot,eff_cce_index,rnti);
  /* Fill PDCCH DL DCI PDU */
  nfapi_nr_dl_dci_pdu_t *dci_pdu = prepare_dci_pdu(pdcch_pdu,
                                                   scc,
                                                   eff_ss,
                                                   eff_coreset,
                                                   sched_ctrl->aggregation_level,
                                                   eff_cce_index,
                                                   fapi_beam,
                                                   rnti);
  pdcch_pdu->numDlDci++;

  /* DCI payload */
  const int rnti_type = TYPE_C_RNTI_;
  dci_pdu_rel15_t dci_payload = prepare_dci_dl_payload(nr_mac,
                                                       UE,
                                                       rnti_type,
                                                       eff_ss->searchSpaceType->present,
                                                       pdsch_pdu,
                                                       sched_pdsch,
                                                       pucch,
                                                       current_harq_pid,
                                                       0,
                                                       false);

  // Reset TPC to 0 dB to not request new gain multiple times before computing new value for SNR
  /* TARGET_STAGED skips this write — main thread owns sched_ctrl->tpc1. */
  if (target->kind != TARGET_STAGED)
    sched_ctrl->tpc1 = 1;
  NR_PDSCH_Config_t *pdsch_Config = current_BWP->pdsch_Config;
  /* v8.1.0: accept Type 1, Type 0, OR dynamicSwitch. The actual allocation
   * type emitted per-PDSCH is in pdsch_pdu->resourceAlloc (0=Type0, 1=Type1).
   * The DCI freq_domain_assignment encoding branches on that field. */
  AssertFatal(pdsch_Config == NULL
              || pdsch_Config->resourceAllocation == NR_PDSCH_Config__resourceAllocation_resourceAllocationType1
              || pdsch_Config->resourceAllocation == NR_PDSCH_Config__resourceAllocation_resourceAllocationType0
              || pdsch_Config->resourceAllocation == NR_PDSCH_Config__resourceAllocation_dynamicSwitch,
              "Unknown resourceAllocation type %ld\n", pdsch_Config ? pdsch_Config->resourceAllocation : -1);

  LOG_D(NR_MAC,
        "%4d.%2d DCI type 1 payload: freq_alloc %d (%d,%d,%d), "
        "nrOfLayers %d, time_alloc %d, vrb to prb %d, mcs %d tb_scaling %d ndi %d rv %d tpc %d ti %d\n",
        frame,
        slot,
        dci_payload.frequency_domain_assignment.val,
        pdsch_pdu->rbStart,
        pdsch_pdu->rbSize,
        pdsch_pdu->BWPSize,
        pdsch_pdu->nrOfLayers,
        dci_payload.time_domain_assignment.val,
        dci_payload.vrb_to_prb_mapping.val,
        dci_payload.mcs,
        dci_payload.tb_scaling,
        dci_payload.ndi,
        dci_payload.rv,
        dci_payload.tpc,
        pucch ? pucch->timing_indicator : 0);

  fill_dci_pdu_rel15(&UE->sc_info,
                     current_BWP,
                     &UE->current_UL_BWP,
                     dci_pdu,
                     &dci_payload,
                     current_BWP->dci_format,
                     rnti_type,
                     eff_ss,
                     eff_coreset,
                     UE->pdsch_HARQ_ACK_Codebook,
                     nr_mac->cset0_bwp_size);

  LOG_D(NR_MAC,
        "coreset params: FreqDomainResource %llx, start_symbol %d  n_symb %d\n",
        (unsigned long long)pdcch_pdu->FreqDomainResource,
        pdcch_pdu->StartSymbolIndex,
        pdcch_pdu->DurationSymbols);

  if (harq->round != 0) { /* retransmission */
    /* we do not have to do anything, since we do not require to get data
     * from RLC or encode MAC CEs. The TX_req structure is filled below
     * or copy data to FAPI structures */
    LOG_D(NR_MAC,
          "%d.%2d DL retransmission RNTI %04x HARQ PID %d round %d NDI %d\n",
          frame,
          slot,
          rnti,
          current_harq_pid,
          harq->round,
          harq->ndi);
    if (!get_softmodem_params()->phy_test)
      AssertFatal(harq->sched_pdsch.tb_size == TBS,
                  "UE %04x mismatch between scheduled TBS and buffered TB for HARQ PID %d\n",
                  UE->rnti,
                  current_harq_pid);
    else if (harq->sched_pdsch.tb_size != TBS)
      LOG_E(NR_MAC,
            "Mismatch between scheduled TBS and buffered TB for HARQ PID %d. No RTX control in phy-test mode. "
            "Possible causes: presence of CSI-RS or DLSCH scheduled in the mixed slot.\n",
            current_harq_pid);
    T(T_GNB_MAC_RETRANSMISSION_DL_PDU_WITH_DATA, T_INT(module_id), T_INT(CC_id), T_INT(rnti),
      T_INT(frame), T_INT(slot), T_INT(current_harq_pid), T_INT(harq->round), T_BUFFER(harq->transportBlock.buf, TBS));
    UE->mac_stats.dl.total_rbs_retx += sched_pdsch->rbSize;
    nr_mac->mac_stats.dl.used_prb_aggregate += sched_pdsch->rbSize;
  } else { /* initial transmission */
    LOG_D(NR_MAC, "Initial HARQ transmission in %d.%d\n", frame, slot);
    // Flag HARQ process to start TCI timer at ACK
    harq->start_tci_timer = sched_ctrl->UE_mac_ce_ctrl.tci_state_ind.is_scheduled;
    uint8_t *buf = allocate_transportBlock_buffer(&harq->transportBlock, TBS);
    /* first, write all CEs that might be there */
    int written = nr_write_ce_dlsch_pdu(module_id,
                                        sched_ctrl,
                                        (unsigned char *)buf,
                                        255, // no drx
                                        NULL); // contention res id
    buf += written;
    /* v8.8.0: UL grant slice tags (keep >= 1 byte for the rest of the PDU) */
    if (sched_ctrl->ul_tag_n > 0 && target->kind != TARGET_STAGED) {
      const int tw = nr_write_ul_tag_ces(nr_mac, sched_ctrl, buf, (int)TBS - written - 1, frame, slot);
      buf += tw;
      written += tw;
    }
    uint8_t *bufEnd = buf + TBS - written;
    DevAssert(TBS > written);
    int dlsch_total_bytes = 0;
    /* next, get RLC data */
    start_meas(&nr_mac->rlc_data_req);
    int sdus = 0;

    /* v8.1.0: per-slice byte tally for this PDSCH (used for [TYPE0] log
     * showing actual slice→PRB placement after MAC PDU is assembled). */
    int slot_slice_bytes[MAX_NUM_SLICE + 1] = {0};
    uint32_t acct_slice_bytes[MAX_NUM_SLICE + 1] = {0}; // per-slice stats (nr_slice_ctrl_get)
    if (sched_ctrl->num_total_bytes > 0) {
      /* loop over all activated logical channels */
      for (int i = 0; i < seq_arr_size(&sched_ctrl->lc_config); ++i) {
        const nr_lc_config_t *c = seq_arr_at(&sched_ctrl->lc_config, i);
        const int lcid = c->lcid;

        if (sched_ctrl->rlc_status[lcid].bytes_in_buffer == 0)
          continue; // no data for this LC

        // === SLICE ENFORCEMENT (supports both byte-budget and per-slice modes) ===
        int16_t lcid_sid = (lcid >= 4) ? sched_ctrl->dl_sl_info[lcid].sid : 0;
        /* pooled slice: bytes_in_buffer is RLC control only (see update_dlsch_buffer);
         * it bypasses the slice filters and is fetched in one request below */
        const bool gated = nr_slice_lcid_gated(nr_mac, sched_ctrl, lcid);
        if (!gated && nr_mac->dl_num_slice > 1 && lcid >= 4 && lcid_sid > 0) {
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

        int lcid_bytes=0;
        while (bufEnd-buf > sizeof(NR_MAC_SUBHEADER_LONG) + 1 ) {
          // we do not know how much data we will get from RLC, i.e., whether it
          // will be longer than 256B or not. Therefore, reserve space for long header, then
          // fetch data, then fill real length
          NR_MAC_SUBHEADER_LONG *header = (NR_MAC_SUBHEADER_LONG *) buf;
          /* limit requested number of bytes to what preprocessor specified, or
           * such that TBS is full */
          rlc_buffer_occupancy_t ndata = min(sched_ctrl->rlc_status[lcid].bytes_in_buffer,
                                                   bufEnd-buf-sizeof(NR_MAC_SUBHEADER_LONG));
          // Cap ndata to remaining slice byte budget
          if (!gated && nr_mac->dl_num_slice > 1 && slice_id_override == -2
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
          LOG_D(NR_MAC,
                "%4d.%2d RNTI %04x: %d bytes from %s %d (ndata %d, remaining size %ld)\n",
                frame,
                slot,
                rnti,
                len,
                lcid < 4 ? "DCCH" : "DTCH",
                lcid,
                ndata,
                bufEnd-buf-sizeof(NR_MAC_SUBHEADER_LONG));

          if (len == 0)
            break;

          T(T_GNB_MAC_LCID_DL, T_INT(rnti), T_INT(frame), T_INT(slot), T_INT(lcid), T_INT(len * 8), T_INT(nr_rlc_tx_list_occupancy(rnti, lcid)));
          header->R = 0;
          header->F = 1;
          header->LCID = lcid;
          header->L = htons(len);
          buf += len+sizeof(NR_MAC_SUBHEADER_LONG);
          dlsch_total_bytes += len;
          lcid_bytes += len;
          sdus += 1;
          if (lcid >= 4 && lcid_sid >= 0 && lcid_sid <= MAX_NUM_SLICE)
            acct_slice_bytes[lcid_sid] += len;
          if (gated)
            break; // control PDU(s) only for a pooled slice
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

      if (dlsch_total_bytes > 0) {
        for (int s = 0; s <= MAX_NUM_SLICE; s++)
          if (acct_slice_bytes[s] > 0)
            nr_slice_ctrl_account_dl(nr_mac, s, acct_slice_bytes[s],
                                     (uint32_t)(((uint64_t)sched_pdsch->rbSize * acct_slice_bytes[s]) / dlsch_total_bytes));
      }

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
      /* we will need the large header, phy-test typically allocates all
       * resources and fills to the last byte below */
      LOG_D(NR_MAC, "Configuring DL_TX in %d.%d: TBS %d of random data\n", frame, slot, TBS);

      if (bufEnd-buf > sizeof(NR_MAC_SUBHEADER_LONG) ) {
        NR_MAC_SUBHEADER_LONG *header = (NR_MAC_SUBHEADER_LONG *) buf;
        // fill dlsch_buffer with random data
        header->R = 0;
        header->F = 1;
        header->LCID = DL_SCH_LCID_PADDING;
        buf += sizeof(NR_MAC_SUBHEADER_LONG);
        header->L = htons(bufEnd-buf);

        for (; ((intptr_t)buf) % 4; buf++)
          *buf = lrand48() & 0xff;
        for (; buf < bufEnd - 3; buf += 4) {
          uint32_t *buf32 = (uint32_t *)buf;
          *buf32 = lrand48();
        }
        for (; buf < bufEnd; buf++)
          *buf = lrand48() & 0xff;
        sdus +=1;
      }
    }

    stop_meas(&nr_mac->rlc_data_req);

    // Add padding header and zero rest out if there is space left
    if (bufEnd-buf > 0) {
      NR_MAC_SUBHEADER_FIXED *padding = (NR_MAC_SUBHEADER_FIXED *) buf;
      padding->R = 0;
      padding->LCID = DL_SCH_LCID_PADDING;
      buf += 1;
      memset(buf,0,bufEnd-buf);
      buf=bufEnd;
    }

    UE->mac_stats.dl.total_bytes += TBS;
    UE->mac_stats.dl.current_bytes = TBS;
    UE->mac_stats.dl.total_rbs += sched_pdsch->rbSize;
    UE->mac_stats.dl.num_mac_sdu += sdus;
    UE->mac_stats.dl.current_rbs = sched_pdsch->rbSize;
    UE->mac_stats.dl.total_sdu_bytes += dlsch_total_bytes;
    nr_mac->mac_stats.dl.used_prb_aggregate += sched_pdsch->rbSize;

    /* save retransmission information */
    harq->sched_pdsch = *sched_pdsch;
    /* save which time allocation has been used, to be used on
     * retransmissions */
    harq->sched_pdsch.time_domain_allocation = sched_pdsch->time_domain_allocation;

    // reset TCI state
    if (sched_ctrl->UE_mac_ce_ctrl.tci_state_ind.is_scheduled)
      sched_ctrl->UE_mac_ce_ctrl.tci_state_ind.is_scheduled = false;


    // ta command is sent, values are reset
    if (sched_ctrl->ta_apply) {
      sched_ctrl->ta_apply = false;
      sched_ctrl->ta_update = 31;
      sched_ctrl->ta_frame = (frame + 100) % MAX_FRAME_NUMBER;
      LOG_D(NR_MAC, "%d.%2d UE %04x TA scheduled, setting next TA frame to %d\n", frame, slot, UE->rnti, sched_ctrl->ta_frame);
    }

    // UL slice hint CE sent, clear pending flag
    if (sched_ctrl->ul_slice_hint_pending >= 0) {
      LOG_D(NR_MAC, "%d.%2d UE %04x slice hint CE sent (slice=%d)\n", frame, slot, UE->rnti, sched_ctrl->ul_slice_hint_pending);
      sched_ctrl->ul_slice_hint_pending = -1;
    }

    T(T_GNB_MAC_DL_PDU_WITH_DATA, T_INT(module_id), T_INT(CC_id), T_INT(rnti),
      T_INT(frame), T_INT(slot), T_INT(current_harq_pid), T_BUFFER(harq->transportBlock.buf, TBS));
    T(T_GNB_MAC_DL, T_INT(rnti), T_INT(frame), T_INT(slot), T_INT(sched_pdsch->mcs), T_INT(TBS));
  }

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

/* -------------------------------------------------------------------------
 * Multi-PDSCH post-join helpers (Task C2)
 *
 * commit_staged_pdsch  — called after a successful worker join: copies the
 *   worker's staged PDCCH/PDSCH/TX PDUs into the pre-reserved live slots,
 *   installs the CORESET 2 PDCCH pointer in the per-slot cache, registers
 *   HARQ feedback, and updates stats.
 *
 * rollback_multi_pdsch — called on join timeout or empty RLC: undoes the
 *   pre-reservation of P2 FAPI slots and pushes the unused HARQ PID back
 *   to the available list.
 *
 * Neither function has a caller yet; callers land in Task C3.
 * -------------------------------------------------------------------------*/

static void commit_staged_pdsch(post_process_pdsch_t *pp,
                                multi_pdsch_job_t    *job,
                                NR_UE_sched_ctrl_t   *sched_ctrl,
                                gNB_MAC_INST         *mac)
{
  /* Copy staged PDCCH PDU into pre-reserved live slot. */
  pp->dl_req->dl_tti_pdu_list[job->p2_pdcch_slot] = job->staged_pdcch;
  /* Copy staged PDSCH PDU into pre-reserved live slot. */
  pp->dl_req->dl_tti_pdu_list[job->p2_pdsch_slot] = job->staged_pdsch;
  /* Copy staged TX_req PDU into pre-reserved live slot. */
  pp->TX_req->pdu_list[job->p2_tx_slot] = job->staged_tx;

  /* Install the 2nd CORESET's PDCCH PDU into the cache so any subsequent
   * write within this slot finds it. */
  int CC_id = 0;
  int cs_id = job->coreset_2->controlResourceSetId;
  mac->pdcch_pdu_idx[CC_id][cs_id] =
      &pp->dl_req->dl_tti_pdu_list[job->p2_pdcch_slot].pdcch_pdu.pdcch_pdu_rel15;

  /* HARQ feedback list registration was deferred from the worker thread.
   * The PID was popped from available_dl_harq at submit time; now we
   * register it for ACK feedback. */
  NR_sched_pdsch_t *sp2 = (NR_sched_pdsch_t *)job->sched_pdsch_2_blob;
  int pid = sp2->dl_harq_pid;
  if (sp2->pucch_allocation >= 0) {
    NR_sched_pucch_t *pucch = &sched_ctrl->sched_pucch[sp2->pucch_allocation];
    add_tail_nr_list(&sched_ctrl->feedback_dl_harq, pid);
    sched_ctrl->harq_processes[pid].feedback_frame = pucch->frame;
    sched_ctrl->harq_processes[pid].feedback_slot  = pucch->ul_slot;
    sched_ctrl->harq_processes[pid].is_waiting     = true;
  }
  sched_ctrl->harq_processes[pid].round = 0;
  sched_ctrl->harq_processes[pid].ndi  ^= 1;

  /* Stats. */
  __atomic_fetch_add(&job->UE->mac_stats.dl.rounds[0], 1, __ATOMIC_RELAXED);
  __atomic_fetch_add(&mac->mac_stats.dl.used_prb_aggregate, sp2->rbSize, __ATOMIC_RELAXED);
}

static void rollback_multi_pdsch(post_process_pdsch_t *pp,
                                 multi_pdsch_job_t    *job,
                                 NR_UE_sched_ctrl_t   *sched_ctrl,
                                 gNB_MAC_INST         *mac,
                                 int                   CC_id)
{
  /* Counters: undo pre-reservation of P2 slots. */
  pp->dl_req->nPDUs           -= 2;
  pp->TX_req->Number_of_PDUs  -= 1;
  mac->pdu_index[CC_id]       -= 1;

  /* HARQ: push the unused PID back to the available list (front so it stays
   * head, matching the LIFO behavior of remove_front_nr_list). */
  NR_sched_pdsch_t *sp2 = (NR_sched_pdsch_t *)job->sched_pdsch_2_blob;
  add_front_nr_list(&sched_ctrl->available_dl_harq, sp2->dl_harq_pid);

  /* Defensive: pdcch_pdu_idx is reset per slot elsewhere; worker bypasses
   * the cache, so this slot index should already be NULL. */
  if (job->coreset_2)
    mac->pdcch_pdu_idx[CC_id][job->coreset_2->controlResourceSetId] = NULL;
}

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

  NR_ServingCellConfigCommon_t *scc = gNB_mac->common_channels[CC_id].ServingCellConfigCommon;
  int bw = scc->downlinkConfigCommon->frequencyInfoDL->scs_SpecificCarrierList.list.array[0]->carrierBandwidth;
  gNB_mac->mac_stats.dl.total_prb_aggregate += bw;

  nfapi_nr_dl_tti_request_body_t *dl_req = &DL_req->dl_tti_request_body;
  post_process_pdsch_t pdsch = { frame, slot, dl_req, TX_req };

  /* PREPROCESSOR */
  gNB_mac->pre_processor_dl(gNB_mac, &pdsch);
}
