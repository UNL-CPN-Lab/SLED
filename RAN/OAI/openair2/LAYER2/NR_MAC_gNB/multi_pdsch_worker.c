// SPDX-License-Identifier: BSD-3-Clause
// Multi-PDSCH worker thread (v7.0.0).
#define _GNU_SOURCE
#include <pthread.h>
#include <sched.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <errno.h>
#include <time.h>

#include "common/utils/LOG/log.h"
#include "nr_mac_gNB.h"
#include "multi_pdsch_worker.h"

/* Sanity: blob sizes in the public header must hold the real types. */
_Static_assert(sizeof(((multi_pdsch_job_t *)0)->sched_pdsch_2_blob)
               >= sizeof(NR_sched_pdsch_t),
               "sched_pdsch_2_blob too small");
_Static_assert(sizeof(((multi_pdsch_job_t *)0)->sched_pdcch_2_blob)
               >= sizeof(NR_sched_pdcch_t),
               "sched_pdcch_2_blob too small");

/* Forward decl into gNB_scheduler_dlsch.c for the staged compute path. */
extern void post_process_dlsch_into(gNB_MAC_INST *nr_mac,
                                    NR_UE_info_t *UE,
                                    NR_sched_pdsch_t *sched_pdsch,
                                    post_process_pdsch_t *pdsch,
                                    post_process_target_t *target,
                                    int slice_id_override);

static void *multi_pdsch_worker_thread(void *arg);

int multi_pdsch_worker_init(gNB_MAC_INST *mac)
{
  if (mac->multi_pdsch_job != NULL) return 0;

  multi_pdsch_job_t *job = (multi_pdsch_job_t *)calloc(1, sizeof(*job));
  if (!job) {
    LOG_E(NR_MAC, "[Multi-PDSCH] calloc failed for job\n");
    return -1;
  }

  pthread_mutex_init(&job->mu, NULL);
  pthread_cond_init(&job->go_cv, NULL);
  pthread_cond_init(&job->done_cv, NULL);
  job->shutdown = false;
  job->running  = false;
  job->valid    = false;
  job->done     = false;

  mac->multi_pdsch_job = job;

  if (pthread_create(&job->tid, NULL, multi_pdsch_worker_thread, mac) != 0) {
    LOG_E(NR_MAC, "[Multi-PDSCH] pthread_create failed: %s\n", strerror(errno));
    free(job);
    mac->multi_pdsch_job = NULL;
    return -1;
  }

  /* Affinity: pin to last logical CPU unless overridden. */
  long cpu = sysconf(_SC_NPROCESSORS_ONLN) - 1;
  const char *env = getenv("MULTI_PDSCH_WORKER_CPU");
  if (env) cpu = strtol(env, NULL, 10);
  if (cpu >= 0) {
    cpu_set_t cs;
    CPU_ZERO(&cs);
    CPU_SET((int)cpu, &cs);
    int rc = pthread_setaffinity_np(job->tid, sizeof(cs), &cs);
    if (rc != 0)
      LOG_W(NR_MAC, "[Multi-PDSCH] pthread_setaffinity_np(cpu=%ld) failed rc=%d\n", cpu, rc);
    else
      LOG_I(NR_MAC, "[Multi-PDSCH] worker pinned to CPU %ld\n", cpu);
  }

  /* Wait for worker to enter its loop before returning. */
  pthread_mutex_lock(&job->mu);
  while (!job->running)
    pthread_cond_wait(&job->done_cv, &job->mu);
  pthread_mutex_unlock(&job->mu);

  LOG_I(NR_MAC, "[Multi-PDSCH] worker initialised (job @ %p)\n", (void*)job);
  return 0;
}

void multi_pdsch_worker_stop(gNB_MAC_INST *mac)
{
  multi_pdsch_job_t *job = mac->multi_pdsch_job;
  if (!job) return;

  pthread_mutex_lock(&job->mu);
  job->shutdown = true;
  pthread_cond_broadcast(&job->go_cv);
  pthread_mutex_unlock(&job->mu);

  /* 1s join timeout, then force */
  struct timespec ts;
  clock_gettime(CLOCK_REALTIME, &ts);
  ts.tv_sec += 1;
  int rc = pthread_timedjoin_np(job->tid, NULL, &ts);
  if (rc == ETIMEDOUT) {
    LOG_W(NR_MAC, "[Multi-PDSCH] worker did not exit in 1s; cancelling\n");
    pthread_cancel(job->tid);
    pthread_join(job->tid, NULL);
  }

  pthread_cond_destroy(&job->go_cv);
  pthread_cond_destroy(&job->done_cv);
  pthread_mutex_destroy(&job->mu);
  free(job);
  mac->multi_pdsch_job = NULL;
}

bool multi_pdsch_worker_busy(gNB_MAC_INST *mac)
{
  multi_pdsch_job_t *job = mac->multi_pdsch_job;
  if (!job) return false;
  pthread_mutex_lock(&job->mu);
  bool busy = job->valid && !job->done;
  pthread_mutex_unlock(&job->mu);
  return busy;
}

void multi_pdsch_worker_submit(gNB_MAC_INST *mac)
{
  multi_pdsch_job_t *job = mac->multi_pdsch_job;
  if (!job) return;   /* Defensive: callers that forget to init don't crash. */
  pthread_mutex_lock(&job->mu);
  job->valid = true;
  job->done  = false;
  job->success = false;
  pthread_cond_signal(&job->go_cv);
  pthread_mutex_unlock(&job->mu);
  __atomic_fetch_add(&mac->multi_pdsch_stats.submitted, 1, __ATOMIC_RELAXED);
}

bool multi_pdsch_worker_join(gNB_MAC_INST *mac, int timeout_us)
{
  multi_pdsch_job_t *job = mac->multi_pdsch_job;
  struct timespec deadline;
  clock_gettime(CLOCK_REALTIME, &deadline);
  deadline.tv_nsec += (long)timeout_us * 1000L;
  while (deadline.tv_nsec >= 1000000000L) {
    deadline.tv_nsec -= 1000000000L;
    deadline.tv_sec  += 1;
  }

  pthread_mutex_lock(&job->mu);
  int rc = 0;
  while (!job->done && rc == 0)
    rc = pthread_cond_timedwait(&job->done_cv, &job->mu, &deadline);
  bool ok = job->done && job->success;
  bool was_done = job->done;
  bool was_success = job->success;
  pthread_mutex_unlock(&job->mu);

  if (!was_done) {
    __atomic_fetch_add(&mac->multi_pdsch_stats.timeout, 1, __ATOMIC_RELAXED);
  } else if (!was_success) {
    __atomic_fetch_add(&mac->multi_pdsch_stats.rlc_empty, 1, __ATOMIC_RELAXED);
  } else {
    __atomic_fetch_add(&mac->multi_pdsch_stats.committed, 1, __ATOMIC_RELAXED);
  }
  return ok;
}

static bool run_multi_pdsch_worker_iter(multi_pdsch_job_t *job)
{
  /* WARNING — design hazard tracked through C2/C3:
   * post_process_dlsch_into below mutates shared state on UE/sched_ctrl:
   *   - sched_ctrl->available_dl_harq, feedback_dl_harq lists
   *   - harq->is_waiting, feedback_frame, feedback_slot, ndi
   *   - sched_ctrl->tpc1, UE_mac_ce_ctrl.tci_state_ind
   *   - UE->mac_stats.dl.rounds[], mac_stats.dl.used_prb_aggregate
   *
   * Tasks C2/C3 mitigate by:
   *   (a) main thread pre-pops the HARQ PID before submit so the worker's
   *       remove_nr_list call is a no-op
   *   (b) HARQ feedback registration is moved to commit_staged_pdsch
   *   (c) stats counters use __atomic_fetch_add (benign skew acceptable)
   *
   * Until those land, the gate in pf_dl (Task C3) MUST remain off — i.e.,
   * mac->multi_pdsch_enable defaults false. multi_pdsch_worker_submit must
   * not be called by any code path before C2+C3 are merged.
   */
  if (!job->mac || !job->UE) return false;

  /* Reset scratch buffers — worker writes only to its own staging area. */
  memset(&job->staged_pdcch, 0, sizeof(job->staged_pdcch));
  memset(&job->staged_pdsch, 0, sizeof(job->staged_pdsch));
  memset(&job->staged_tx,    0, sizeof(job->staged_tx));

  post_process_target_t target = {
    .kind        = TARGET_STAGED,
    .out_pdcch   = &job->staged_pdcch,
    .out_pdsch   = &job->staged_pdsch,
    .out_tx      = &job->staged_tx,
    .pdcch_slot  = -1,
    .pdsch_slot  = -1,
    .tx_slot     = -1,
    .pdu_index   = job->p2_pdu_index,
    /* Override sched_ctrl reads so we don't race with the main thread
     * running P1 in parallel. */
    .override_coreset      = job->coreset_2,
    .override_search_space = job->ss_2,
    .override_sched_pdcch  = (void *)job->sched_pdcch_2_blob,
    .override_cce_index    = job->cce_index_2,
  };

  /* Recover the snapshotted sched_pdsch_2 from the blob. The actual blob
   * is sized >= sizeof(NR_sched_pdsch_t) and the layout is preserved by
   * memcpy at submit time (Task C3). */
  NR_sched_pdsch_t *sp2 = (NR_sched_pdsch_t *)job->sched_pdsch_2_blob;

  post_process_dlsch_into(job->mac, job->UE, sp2,
                          (post_process_pdsch_t *)job->pp_pdsch, &target,
                          job->slice_for_this_sched_2);

  /* Capture TB size from sp2 for any later consumer (e.g. logging). */
  job->staged_tb_size = sp2->tb_size;

  /* RLC may have been empty; treat zero-rb as benign failure. */
  if (sp2->rbSize == 0 || sp2->tb_size == 0) {
    return false;
  }
  return true;
}

static void *multi_pdsch_worker_thread(void *arg)
{
  gNB_MAC_INST *mac = (gNB_MAC_INST *)arg;
  multi_pdsch_job_t *job = mac->multi_pdsch_job;

  pthread_mutex_lock(&job->mu);
  job->running = true;
  pthread_cond_signal(&job->done_cv);  /* notify init waiter */
  pthread_mutex_unlock(&job->mu);

  while (1) {
    pthread_mutex_lock(&job->mu);
    while (!job->valid && !job->shutdown)
      pthread_cond_wait(&job->go_cv, &job->mu);
    if (job->shutdown) {
      pthread_mutex_unlock(&job->mu);
      break;
    }
    pthread_mutex_unlock(&job->mu);

    /* === Run staged compute (Task C1) === */
    bool success = run_multi_pdsch_worker_iter(job);

    pthread_mutex_lock(&job->mu);
    job->success = success;
    job->done    = true;
    job->valid   = false;
    pthread_cond_signal(&job->done_cv);
    pthread_mutex_unlock(&job->mu);
  }
  return NULL;
}
