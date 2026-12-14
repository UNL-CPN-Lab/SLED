// SPDX-License-Identifier: BSD-3-Clause
// Multi-PDSCH worker thread (v7.0.0) — offload 2nd PDSCH compute from MAC main.
//
// See docs/superpowers/specs/2026-04-27-multi-pdsch-timing-design.md for design.
#ifndef __NR_MAC_GNB_MULTI_PDSCH_WORKER_H__
#define __NR_MAC_GNB_MULTI_PDSCH_WORKER_H__

#include <pthread.h>
#include <stdbool.h>
#include <stdint.h>

#include "nfapi/oai_integration/vendor_ext.h"
#include "nfapi_nr_interface_scf.h"

#define MULTI_PDSCH_MAX_TB_BYTES        65536
#define MULTI_PDSCH_WORKER_TIMEOUT_US   200

struct gNB_MAC_INST_s;
struct NR_UE_info;
struct NR_sched_pdsch;
struct NR_ControlResourceSet;
struct NR_SearchSpace;
struct post_process_pdsch_s;

typedef enum {
  TARGET_LIVE   = 0,
  TARGET_STAGED = 1,
} post_process_target_kind_t;

typedef struct post_process_target_s {
  post_process_target_kind_t kind;

  /* TARGET_LIVE: write into existing FAPI buffers at pre-reserved slot indices.
   * Types match post_process_pdsch_t fields; B3/C1 access these as
   * target->dl_req->dl_tti_pdu_list[...] / target->tx_req->pdu_list[...] */
  nfapi_nr_dl_tti_request_body_t *dl_req;
  nfapi_nr_tx_data_request_t     *tx_req;

  /* TARGET_STAGED: write into worker's scratch buffers (job-owned) */
  nfapi_nr_dl_tti_request_pdu_t  *out_pdcch;
  nfapi_nr_dl_tti_request_pdu_t  *out_pdsch;
  nfapi_nr_pdu_t                 *out_tx;

  /* Slot indices used by TARGET_LIVE; ignored by TARGET_STAGED */
  int pdcch_slot;
  int pdsch_slot;
  int tx_slot;
  int pdu_index;

  /* TARGET_STAGED only — override sched_ctrl reads in post_process_dlsch_into
   * so the worker doesn't race with main-thread modifications to sched_ctrl
   * when computing P2 in parallel with P1. Set for STAGED, NULL/-1 for LIVE. */
  struct NR_ControlResourceSet *override_coreset;
  struct NR_SearchSpace        *override_search_space;
  void                         *override_sched_pdcch;  /* NR_sched_pdcch_t* */
  int                           override_cce_index;    /* -1 means use sched_ctrl */

} post_process_target_t;

typedef struct multi_pdsch_job_s {
  pthread_mutex_t   mu;
  pthread_cond_t    go_cv;     // main → worker
  pthread_cond_t    done_cv;   // worker → main
  pthread_t         tid;
  bool              running;
  bool              valid;
  bool              done;
  bool              success;
  bool              shutdown;

  /* Inputs (read-only from worker after submit) */
  struct gNB_MAC_INST_s     *mac;
  struct NR_UE_info         *UE;
  struct post_process_pdsch_s *pp_pdsch;
  /* By-value snapshot of NR_sched_pdsch_t passed to the worker.
   * Stored as a blob to keep this header free of NR_sched_pdsch_t's
   * heavy include chain. multi_pdsch_worker.c (Task A3) compile-asserts
   * this is at least sizeof(NR_sched_pdsch_t). */
  uint8_t                    sched_pdsch_2_blob[256] __attribute__((aligned(8)));
  struct NR_ControlResourceSet *coreset_2;
  struct NR_SearchSpace        *ss_2;
  /* By-value snapshot of NR_sched_pdcch_t (precomputed at submit time).
   * See multi_pdsch_worker.c for the corresponding _Static_assert. */
  uint8_t                       sched_pdcch_2_blob[128] __attribute__((aligned(8)));
  int                           cce_index_2;
  int                           aggregation_2;
  int                           slice_for_this_sched_2;
  int                           p2_pdcch_slot;
  int                           p2_pdsch_slot;
  int                           p2_tx_slot;
  int                           p2_pdu_index;

  /* Outputs (worker writes; main reads after join) */
  nfapi_nr_dl_tti_request_pdu_t  staged_pdcch;
  nfapi_nr_dl_tti_request_pdu_t  staged_pdsch;
  nfapi_nr_pdu_t                 staged_tx;
  uint8_t                        staged_tb_buf[MULTI_PDSCH_MAX_TB_BYTES];
  uint32_t                       staged_tb_size;
} multi_pdsch_job_t;

/* Lifecycle */
int  multi_pdsch_worker_init(struct gNB_MAC_INST_s *mac);
void multi_pdsch_worker_stop(struct gNB_MAC_INST_s *mac);

/* Submit / join — called from pf_dl per slot */
bool multi_pdsch_worker_busy(struct gNB_MAC_INST_s *mac);
void multi_pdsch_worker_submit(struct gNB_MAC_INST_s *mac);
bool multi_pdsch_worker_join(struct gNB_MAC_INST_s *mac, int timeout_us);

#endif /* __NR_MAC_GNB_MULTI_PDSCH_WORKER_H__ */
