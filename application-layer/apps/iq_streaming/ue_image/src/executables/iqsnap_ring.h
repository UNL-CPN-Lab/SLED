#ifndef IQSNAP_RING_H
#define IQSNAP_RING_H
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>
#include "iqsnap_abi.h"
#include "nr-ue-iqsnap.h"            /* iqsnap_slot_in_t, iqsnap_enabled */
#if defined(__x86_64__)
#define IQSNAP_TSC()    __builtin_ia32_rdtsc()
#define IQSNAP_SFENCE() __builtin_ia32_sfence()
#else
#define IQSNAP_TSC()    0ULL
#define IQSNAP_SFENCE() __atomic_thread_fence(__ATOMIC_SEQ_CST)
#endif
#define IQS_AI __attribute__((always_inline)) static inline
#define IQ_ST(p, v)  __atomic_store_n((p), (v), __ATOMIC_RELAXED)
#define IQ_REL(p, v) __atomic_store_n((p), (v), __ATOMIC_RELEASE)
#define IQ_LD(p)     __atomic_load_n((p), __ATOMIC_RELAXED)
#define IQS_SKEW_NS  UINT64_C(1000000000)  /* pause lease: tolerate a pauser clock up to 1 s ahead */
enum { IQS_E_OK = 0, IQS_E_CFG_RANGE, IQS_E_SIDELINK, IQS_E_PATH, IQS_E_SIZE, IQS_E_NO_DIR, IQS_E_NOT_TMPFS,
       IQS_E_CONTAINER_SHM, IQS_E_DIR_PERMS, IQS_E_DIR_LOCK, IQS_E_NOT_REGULAR, IQS_E_RING_LOCKED, IQS_E_CREATE, IQS_E_LOCK,
       IQS_E_FALLOCATE, IQS_E_MMAP, IQS_E_MLOCK, IQS_E_RENAME, IQS_E_GUARD };
typedef struct iqsnap_geom {         /* filled by the glue at init */
  const char *path; uint32_t file_mode; int32_t file_gid; bool require_mlock, sigbus_guard;
  uint32_t n_entries, n_ant, nparts, start_slot, frame_mod, frame_rem, period_ms, dur_ms, req_min_gap_ms, pause_lease_ms;
  uint32_t slots_per_frame, slots_per_subframe, samples_per_subframe, samples_per_frame, max_slot_samples;
  uint32_t slot_len[IQSNAP_MAX_SLOTS];            /* get_samples_per_slot(s, fp) */
  double   sample_rate_hz;
  uint32_t numerology, threequarter_fs, ofdm_symbol_size, nb_prefix_samples0, nb_prefix_samples, first_sym_samp, n_rb_dl,
           first_carrier_offset, ssb_start_subcarrier, nb_antennas_rx, ue_mod_id, cont_fo_comp;
  uint64_t max_file_bytes;
  char     image[64], provenance[128];            /* printable ASCII, NUL-terminated */
} iqsnap_geom_t;
typedef struct {
  /* constant after iqsnap_ring_create() */
  uint8_t *base; size_t size; int fd; iqsnap_hdr_t *h; const iqsnap_ctl_t *ctl; uint8_t *entries;
  uint64_t stride, ant_bytes, instance_id;        /* instance_id: private copy for the identity check */
  uint32_t n, n_ant, nparts, spf, start_slot, frame_mod, frame_rem, cap_samples;
  uint32_t slot_len[IQSNAP_MAX_SLOTS]; int64_t period_ticks, tol_ticks, req_gap_ticks, pause_lease_ns; /* all int64 (8.2) */
  /* UE_thread-only state (main touches it only after the join; mark_exit reads 'detached' atomically) */
  bool have_prev, active, req_ever, fresh_epoch, detached;
  int64_t prev_abs, prev_ticks, next_due, last_req_ticks; uint32_t prev_len, hb_pause;
  uint64_t next_n, cap_n, cap_req, served, epoch, hb, hb_seq, cap_tsc;
  iqsnap_entry_hdr_t *e; uint32_t slot_i, off, eflags;
  uint64_t c_started, c_ok, c_aborted, c_defer, c_disc, c_clip, c_shift, c_geom, c_ident, tsc_max, tsc_sum;
} iqsnap_ring_t;
enum { IQS_ACT_NONE = 0, IQS_ACT_COPY = 1, IQS_ACT_OPENED = 2 };

/* every call, first: is page 0 still the file this UE created? Three relaxed loads of UE-owned words and a
   compare; no syscall. Catches a truncation already refilled to the same size (D-13), which never reaches the guard.
   hb_seq also catches a refill from a saved copy of this same instance (its hb_seq is stale). */
IQS_AI bool iqs_still_ours(iqsnap_ring_t *r)
{
  const iqsnap_hdr_t *h = r->h;
  if (__builtin_expect(IQ_LD(&h->magic) == IQSNAP_MAGIC_U64 && IQ_LD(&h->instance_id) == r->instance_id
                       && IQ_LD(&h->hb_seq) == r->hb_seq, 1))
    return true;
  __atomic_store_n(&iqsnap_enabled, false, __ATOMIC_RELAXED);   /* never touch the ring again */
  __atomic_store_n(&r->detached, true, __ATOMIC_RELAXED);
  r->active = false; r->c_ident++;                              /* an open entry is abandoned (stays odd) */
  return false;
}
IQS_AI void iqs_publish(iqsnap_ring_t *r, uint32_t status, int64_t wall_ns)
{
  iqsnap_entry_hdr_t *e = r->e;
  __atomic_signal_fence(__ATOMIC_SEQ_CST);                      /* see a guard fire earlier in this call (same thread) */
  if (!__atomic_load_n(&iqsnap_enabled, __ATOMIC_RELAXED)) { r->active = false; return; } /* guard/identity fired: never publish */
  e->status = status; e->nsamps = r->off; e->nslots = r->slot_i; e->wall_ns_last = wall_ns; e->flags = r->eflags;
  IQSNAP_SFENCE();                                  /* drains non-temporal memcpy stores, if any */
  __atomic_thread_fence(__ATOMIC_RELEASE);
  IQ_REL(&e->seq, 2 * r->cap_n + 2);
  r->next_n = r->cap_n + 1;
  IQ_REL(&r->h->pub_count, r->next_n);
  if (status == IQSNAP_ENTRY_OK) {
    IQ_ST(&r->h->captures_ok, ++r->c_ok);
    if (r->cap_req) { r->served = r->cap_req; IQ_REL(&r->h->req_ack, r->cap_req); } /* served == completed */
  } else {
    IQ_ST(&r->h->captures_aborted, ++r->c_aborted);
  }
  r->active = false;
}
IQS_AI void iqs_open(iqsnap_ring_t *r, const iqsnap_slot_in_t *in, int64_t ticks, int64_t wall_ns, bool per, bool rq, uint64_t req)
{
  const uint64_t n = r->next_n;
  iqsnap_entry_hdr_t *e = (iqsnap_entry_hdr_t *)(r->entries + (n % r->n) * r->stride);
  IQ_ST(&e->seq, 2 * n + 1);
  IQSNAP_SFENCE();                                  /* odd seq visible before any NT payload store (6.1) */
  __atomic_thread_fence(__ATOMIC_RELEASE);          /* compiler barrier: odd seq before any entry store */
  r->eflags = (per ? IQSNAP_F_PERIODIC : 0u) | (rq ? IQSNAP_F_REQUESTED : 0u) | (r->fresh_epoch ? IQSNAP_F_FIRST_IN_EPOCH : 0u);
  e->pub_index = n; e->status = IQSNAP_ENTRY_WRITING; e->flags = r->eflags; e->req_id = rq ? req : 0;
  e->nsamps = 0; e->nslots = 0; e->n_ant = r->n_ant; e->epoch = r->epoch;
  e->first_hfn = (uint32_t)in->hfn; e->first_frame = (uint32_t)in->frame; e->first_slot = (uint32_t)in->slot;
  e->t0_ticks = ticks; e->wall_ns_first = wall_ns; e->wall_ns_last = wall_ns; e->copy_tsc = 0; e->tsc_first = 0;
  if (per) r->next_due = ticks + r->period_ticks;
  r->cap_req = rq ? req : 0;
  if (rq) { r->req_ever = true; r->last_req_ticks = ticks; IQ_REL(&r->h->req_accepted, req); }
  r->fresh_epoch = false; r->active = true; r->e = e; r->cap_n = n; r->slot_i = 0; r->off = 0; r->cap_tsc = 0;
  IQ_ST(&r->h->captures_started, ++r->c_started);
}
IQS_AI void iqs_geom_skip(iqsnap_ring_t *r, int64_t wall_ns)   /* defensive; cannot happen with validated geometry */
{
  IQ_ST(&r->h->geom_skips, ++r->c_geom);
  if (r->active) iqs_publish(r, IQSNAP_ENTRY_ABORTED_GEOM, wall_ns);
  r->have_prev = false;
}
/* every synced slot: continuity, heartbeat, start decision */
IQS_AI int iqs_tick(iqsnap_ring_t *r, const iqsnap_slot_in_t *in, int64_t ticks, int64_t wall_ns, uint32_t len, int64_t first_ts, bool cfg)
{
  iqsnap_hdr_t *h = r->h;
  const bool contig = r->have_prev && !in->first_after_sync && in->abs_slot == r->prev_abs + 1
                      && ticks == r->prev_ticks + (int64_t)r->prev_len;           /* zero tolerance */
  if (!contig) {
    if (r->have_prev) {
      IQ_ST(&h->last_disc_tick_delta, ticks - (r->prev_ticks + (int64_t)r->prev_len));
      IQ_ST(&h->last_disc_abs_delta, in->abs_slot - r->prev_abs);
    }
    IQ_ST(&h->epoch, ++r->epoch); IQ_ST(&h->discont_events, ++r->c_disc);
    r->fresh_epoch = true;
    if (r->active) iqs_publish(r, IQSNAP_ENTRY_ABORTED_DISCONT, wall_ns);
  }
  r->have_prev = true; r->prev_abs = in->abs_slot; r->prev_ticks = ticks; r->prev_len = len;
  if (in->iq_shift) IQ_ST(&h->shift_frames, ++r->c_shift);
  IQ_ST(&h->hb_seq, ++r->hb_seq);                   /* odd */
  __atomic_thread_fence(__ATOMIC_RELEASE);
  IQ_ST(&h->hb_slots, ++r->hb); IQ_ST(&h->hb_ticks, ticks); IQ_ST(&h->hb_wall_ns, wall_ns); IQ_ST(&h->hb_abs_slot, in->abs_slot);
  IQ_ST(&h->hb_hfn, (uint32_t)in->hfn); IQ_ST(&h->hb_frame, (uint32_t)in->frame); IQ_ST(&h->hb_slot, (uint32_t)in->slot);
  IQ_ST(&h->hb_flags, (cfg ? IQSNAP_HB_CFG_RECEIVED : 0u) | r->hb_pause); IQ_ST(&h->hb_first_ts, first_ts);
  IQ_REL(&h->hb_seq, ++r->hb_seq);                  /* even */
  if (r->active) {
    if ((uint32_t)in->slot != r->e->first_slot + r->slot_i) { iqs_geom_skip(r, wall_ns); return IQS_ACT_NONE; }
    return IQS_ACT_COPY;
  }
  if ((uint32_t)in->slot != r->start_slot || ((uint32_t)in->frame % r->frame_mod) != r->frame_rem) return IQS_ACT_NONE;
  /* host words on page 1: loaded and compared only. Pause is a lease (13.6); unsigned arithmetic, no overflow UB. */
  const uint32_t pause_raw = IQ_LD(&r->ctl->host_pause);
  const int64_t  pause_hb  = IQ_LD(&r->ctl->pause_hb_ns);
  const bool leased = (uint64_t)wall_ns - (uint64_t)pause_hb + IQS_SKEW_NS <= (uint64_t)r->pause_lease_ns + IQS_SKEW_NS;
  const uint32_t pause = leased ? pause_raw : 0u;
  r->hb_pause = ((pause > 2u ? 2u : pause) << IQSNAP_HB_PAUSE_SHIFT) | ((pause_raw && !leased) ? IQSNAP_HB_PAUSE_EXPIRED : 0u);
  const uint64_t req = IQ_LD(&r->ctl->req_seq);
  const bool per = pause == 0 && r->period_ticks > 0 && ticks - r->next_due >= -r->tol_ticks;
  bool rq = false;
  if (pause < 2 && req != r->served) {
    if (!r->req_ever || ticks - r->last_req_ticks >= r->req_gap_ticks - r->tol_ticks) rq = true;
    else IQ_ST(&h->n_req_deferred, ++r->c_defer);
  }
  if (!per && !rq) return IQS_ACT_NONE;
  iqs_open(r, in, ticks, wall_ns, per, rq, req);
  return IQS_ACT_OPENED;
}
IQS_AI void iqs_copy(iqsnap_ring_t *r, const iqsnap_slot_in_t *in, int64_t ticks, int64_t wall_ns, uint32_t len,
                     const void *const *src, bool cfg)
{
  iqsnap_entry_hdr_t *e = r->e;
  iqsnap_slot_desc_t *d = &e->slots[r->slot_i];
  const bool last = (uint32_t)in->slot == r->spf - 1;
  uint8_t sf = (cfg ? IQSNAP_SF_CFG_RECEIVED : 0) | (last ? IQSNAP_SF_LAST_SLOT : 0) | (in->iq_shift ? IQSNAP_SF_SHIFTED : 0);
  uint32_t n = len;
  const uint32_t room = r->cap_samples - r->off;
  if (n > room) { n = room; sf |= IQSNAP_SF_CLIPPED; IQ_ST(&r->h->clipped_slots, ++r->c_clip); }
  uint8_t *dst = (uint8_t *)e + IQSNAP_ENTRY_HDR_SIZE + (size_t)r->off * 4u;
  const uint64_t t0 = IQSNAP_TSC();
  for (uint32_t a = 0; a < r->n_ant; a++)
    memcpy(dst + (size_t)a * r->ant_bytes, src[a], (size_t)n * 4u);
  const uint64_t dt = IQSNAP_TSC() - t0;
  d->ticks = ticks; d->abs_slot = in->abs_slot; d->wall_ns = wall_ns; d->frame = (uint32_t)in->frame; d->hfn = (uint32_t)in->hfn;
  d->slot = (uint16_t)in->slot; d->rx_slot_type = (uint8_t)in->rx_slot_type; d->sflags = sf; d->iq_shift = in->iq_shift;
  d->len = n; d->offset = r->off; d->read_block_size = in->read_block_size; d->rsv = 0; d->copy_tsc = dt;
  r->eflags |= (cfg ? 0u : IQSNAP_F_CFG_PENDING) | (in->iq_shift ? IQSNAP_F_SHIFTED : 0u)
               | ((sf & IQSNAP_SF_CLIPPED) ? IQSNAP_F_CLIPPED : 0u) | (last ? IQSNAP_F_LAST_SLOT : 0u);
  e->flags = r->eflags;
  if (r->slot_i == 0) e->tsc_first = t0;
  r->cap_tsc += dt; e->copy_tsc = r->cap_tsc; e->wall_ns_last = wall_ns;
  if (dt > r->tsc_max) { r->tsc_max = dt; IQ_ST(&r->h->copy_tsc_max, dt); }
  r->tsc_sum += dt; IQ_ST(&r->h->copy_tsc_sum, r->tsc_sum);
  r->off += n; r->slot_i++;
  if (r->slot_i == r->nparts || (sf & IQSNAP_SF_CLIPPED)) iqs_publish(r, IQSNAP_ENTRY_OK, wall_ns);
}
/* cold, iqsnap_ring.c */
int iqsnap_ring_create(iqsnap_ring_t *r, const iqsnap_geom_t *g, char *err, size_t errlen); /* IQS_E_*; r zeroed on failure */
const char *iqsnap_err_name(int code);
int iqsnap_guard_fired(void);
int iqsnap_guard_pages(void);        /* pages remapped by the guard so far */
#endif
