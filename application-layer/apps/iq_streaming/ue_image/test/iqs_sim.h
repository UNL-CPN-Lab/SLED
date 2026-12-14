/* iqs_sim.h - standalone harness for the iqsnap ring (no OAI): a synthetic UE_thread plus a glue mock shaped like
 * IQSNAP_SPEC_v1.0 section 7.3 (iqsnap_on_slot), driving the unmodified iqsnap_ring.h / iqsnap_ring.c.
 * Shared by test_ring.c and mock_writer.c. Header-only; include exactly once per program.
 *
 * Synthetic numerology (spec F25): mu=1, 106 PRB, -E: 20 slots/frame, 23040 samples/slot, first symbol 1668,
 * 46080 samples/subframe, 460800/frame. Device tick of slot sample 0 advances by len = 23040 - iq_shift.
 * Payload pattern (what a reader can verify): the 32-bit little-endian word of antenna a at device tick t is
 *     sim_sample(t, a) = ((uint32_t)t * 2654435761u) ^ (a * 0x9E3779B9u)
 * i.e. I = low 16 bits, Q = high 16 bits (ci16_le). Sample i of an entry has tick t0_ticks + i. */
#ifndef IQS_SIM_H
#define IQS_SIM_H
#define _GNU_SOURCE
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include "iqsnap_ring.h"

bool iqsnap_enabled = false;              /* the glue global (nr-ue-iqsnap.c) */

#define SIM_SPF    20u
#define SIM_SPSF   2u
#define SIM_SLOT   23040u
#define SIM_FIRST  1668u
#define SIM_SPSUBF 46080u
#define SIM_SPFRM  460800u
#define SIM_OFDM   1536u
#define SIM_DEV_RFSIM 103u                /* placeholder dev_type for the mock RF fill */

static inline uint32_t sim_sample(int64_t t, uint32_t a) { return ((uint32_t)t * 2654435761u) ^ (a * 0x9E3779B9u); }

typedef struct {
  uint32_t *rxdata[IQSNAP_MAX_ANT];       /* 2*samples_per_frame + ofdm_symbol_size samples each (F5) */
  void *rxp[IQSNAP_MAX_ANT];
  uint32_t nb_rx;
  int64_t tick;                           /* device tick of the next slot's sample 0 */
  int64_t abs_slot;                       /* absolute_slot of the last slot */
  int64_t first_ts;
  int64_t wall_ns;                        /* synthetic CLOCK_REALTIME (or real when realtime=1) */
  bool cfg, fill, realtime;
  int first_after_sync;                   /* 1 for the next slot only */
  uint64_t calls;
} sim_ue_t;

static void sim_init(sim_ue_t *u, uint32_t nb_rx)
{
  memset(u, 0, sizeof *u);
  u->nb_rx = nb_rx;
  for (uint32_t a = 0; a < nb_rx; a++) {
    u->rxdata[a] = aligned_alloc(32, (2u * SIM_SPFRM + SIM_OFDM) * 4u);
    if (!u->rxdata[a]) { perror("aligned_alloc"); exit(2); }
    memset(u->rxdata[a], 0xEE, (2u * SIM_SPFRM + SIM_OFDM) * 4u);
  }
  u->tick = 1000000;                      /* arbitrary device origin */
  u->first_ts = 123456789;
  u->wall_ns = INT64_C(1790000000000000000);
  u->cfg = true; u->fill = true; u->first_after_sync = 1;
  u->abs_slot = -1;                       /* first synced slot is abs_slot 0 (slot 0, frame 0) */
}

static void sim_free(sim_ue_t *u)
{
  for (uint32_t a = 0; a < u->nb_rx; a++) free(u->rxdata[a]);
}

/* geometry as iqsnap_init fills it (8.1 step 4) for the synthetic numerology and the spec 9 defaults */
static void sim_geom(iqsnap_geom_t *g, const char *path)
{
  memset(g, 0, sizeof *g);
  g->path = path; g->file_mode = 0644; g->file_gid = -1; g->require_mlock = true; g->sigbus_guard = false;
  g->n_entries = 8; g->n_ant = 1; g->nparts = 2; g->start_slot = 0; g->frame_mod = 2; g->frame_rem = 0;
  g->period_ms = 1000; g->dur_ms = 1; g->req_min_gap_ms = 100; g->pause_lease_ms = 5000;
  g->slots_per_frame = SIM_SPF; g->slots_per_subframe = SIM_SPSF; g->samples_per_subframe = SIM_SPSUBF;
  g->samples_per_frame = SIM_SPFRM; g->max_slot_samples = SIM_SLOT;
  for (uint32_t s = 0; s < SIM_SPF; s++) g->slot_len[s] = SIM_SLOT;
  g->sample_rate_hz = SIM_SPSUBF * 1000.0; g->numerology = 1; g->threequarter_fs = 1; g->ofdm_symbol_size = SIM_OFDM;
  g->nb_prefix_samples0 = 132; g->nb_prefix_samples = 108; g->first_sym_samp = SIM_FIRST; g->n_rb_dl = 106;
  g->first_carrier_offset = 900; g->ssb_start_subcarrier = 0; g->nb_antennas_rx = 1; g->ue_mod_id = 0; g->cont_fo_comp = 0;
  g->max_file_bytes = (uint64_t)64 << 20;
  snprintf(g->image, sizeof g->image, "%s", "standalone-test");
  snprintf(g->provenance, sizeof g->provenance, "%s", "-;UL_OWNER_OCCUPANCY=unset;DL_PDU_GUARD=unset");
}
static inline void sim_set_dur(iqsnap_geom_t *g, uint32_t dur_ms) { g->dur_ms = dur_ms; g->nparts = dur_ms * SIM_SPSF; }

/* the glue, shaped like 7.3 iqsnap_on_slot (single writer, identity check first, slot table, no OAI types) */
static void sim_on_slot(sim_ue_t *u, iqsnap_ring_t *r, const iqsnap_slot_in_t *in)
{
  if (!iqs_still_ours(r)) return;
  const int64_t wall_ns = (int64_t)in->now->tv_sec * 1000000000LL + in->now->tv_nsec;
  if ((uint32_t)in->slot >= r->spf || (int32_t)r->slot_len[in->slot] - in->iq_shift <= 0) { iqs_geom_skip(r, wall_ns); return; }
  const int64_t ticks = in->rx_timestamp - in->first_sym_samp;
  const uint32_t len = (uint32_t)((int32_t)r->slot_len[in->slot] - in->iq_shift);
  const int act = iqs_tick(r, in, ticks, wall_ns, len, u->first_ts, u->cfg);
  if (act == IQS_ACT_NONE) return;
  if (act == IQS_ACT_OPENED) {            /* mock of iqs_fill_rf */
    iqsnap_entry_hdr_t *e = r->e;
    e->dev_type = SIM_DEV_RFSIM; e->rxshift = 0; e->first_ts = u->first_ts; e->card = 0;
    e->sample_rate_hz = SIM_SPSUBF * 1000.0; e->dl_carrier_hz = 5508.30e6; e->rx_center_hz = 5508.30e6;
    e->tune_offset_hz = 25e6; e->rx_gain_requested_db = 95; e->rx_gain_offset_db = 77; e->rx_gain_applied_db = 18;
    e->cont_fo_hz = 0; e->dl_doppler_hz = 0; e->sync_cfo_hz = -1234; e->rx_total_gain_db = 60; e->nid_cell = 0;
  }
  const void *src[IQSNAP_MAX_ANT];
  for (uint32_t a = 0; a < r->n_ant; a++) src[a] = (const uint32_t *)in->rxp[a] - in->first_sym_samp;
  iqs_copy(r, in, ticks, wall_ns, len, src, u->cfg);
}

static inline uint32_t sim_slot_type(uint32_t slot) { const uint32_t k = slot % 10; return k < 5 ? 1u : (k == 5 ? 3u : 2u); }

/* one synced UE_thread iteration: abs_slot++, fill [slot_ts, slot_ts+len) with the pattern, call the hook after
   "dispatch" exactly as the nr-ue.c hunk does. shift applies only on the last slot (nr-ue.c:948-956). */
static void sim_slot(sim_ue_t *u, iqsnap_ring_t *r, int32_t shift_if_last)
{
  u->abs_slot++;
  const uint32_t slot = (uint32_t)(u->abs_slot % SIM_SPF);
  const int32_t s = (slot == SIM_SPF - 1) ? shift_if_last : 0;
  const uint32_t len = (uint32_t)((int32_t)SIM_SLOT - s);
  const uint32_t slot_ts = slot * SIM_SLOT;
  if (u->fill)
    for (uint32_t a = 0; a < u->nb_rx; a++)
      for (uint32_t i = 0; i < len; i++) u->rxdata[a][slot_ts + i] = sim_sample(u->tick + i, a);
  for (uint32_t a = 0; a < u->nb_rx; a++) u->rxp[a] = &u->rxdata[a][SIM_FIRST + slot_ts];
  if (u->realtime) { struct timespec t; clock_gettime(CLOCK_REALTIME, &t); u->wall_ns = (int64_t)t.tv_sec * 1000000000LL + t.tv_nsec; }
  const struct timespec now = {.tv_sec = u->wall_ns / 1000000000LL, .tv_nsec = u->wall_ns % 1000000000LL};
  const iqsnap_slot_in_t in = {.abs_slot = u->abs_slot, .rx_timestamp = u->tick + SIM_FIRST, .now = &now, .rxp = u->rxp,
                               .hfn = (int32_t)((u->abs_slot / SIM_SPF) / 1024), .frame = (int32_t)((u->abs_slot / SIM_SPF) % 1024),
                               .slot = (int32_t)slot, .rx_slot_type = (int32_t)(u->cfg ? sim_slot_type(slot) : 1u),
                               .first_sym_samp = SIM_FIRST, .read_block_size = (int32_t)len - (int32_t)SIM_FIRST,
                               .iq_shift = s, .first_after_sync = u->first_after_sync};
  if (__builtin_expect(iqsnap_enabled, 0)) { u->calls++; sim_on_slot(u, r, &in); }   /* the nr-ue.c call-site guard */
  u->first_after_sync = 0;
  u->tick += len;
  if (!u->realtime) u->wall_ns += 500000;
}

/* go live as iqsnap_init step 6 does */
static int sim_create(iqsnap_ring_t *r, const iqsnap_geom_t *g, char *err, size_t n)
{
  const int rc = iqsnap_ring_create(r, g, err, n);
  if (rc == IQS_E_OK) __atomic_store_n(&iqsnap_enabled, true, __ATOMIC_RELAXED);
  return rc;
}

/* reader per spec 6.2 / 13.4 (C version used by the tests): never waits on an odd entry */
typedef struct { uint64_t cur, ok, lost, torn, corrupt, inconsistent, aborted, passes, last_t0; } rd_t;
__attribute__((unused)) static void rd_pass(const uint8_t *base, rd_t *st, uint8_t *buf, bool verify)
{
  const iqsnap_hdr_t *h = (const iqsnap_hdr_t *)(const void *)base;
  const uint64_t N = h->n_entries, stride = h->entry_stride, ant_bytes = (uint64_t)h->cap_samples * 4u;
  const uint64_t pub = __atomic_load_n(&h->pub_count, __ATOMIC_ACQUIRE);
  st->passes++;
  if (pub - st->cur > N) { st->lost += pub - N - st->cur; st->cur = pub - N; }
  while (st->cur < pub) {
    const uint64_t k = st->cur;
    const uint8_t *e = base + IQSNAP_ENTRIES_OFF + (k % N) * stride;
    const iqsnap_entry_hdr_t *eh = (const iqsnap_entry_hdr_t *)(const void *)e;
    const uint64_t s1 = __atomic_load_n(&eh->seq, __ATOMIC_ACQUIRE);
    if (s1 != 2 * k + 2) { st->lost++; st->cur++; continue; }
    memcpy(buf, e, IQSNAP_ENTRY_HDR_SIZE);
    const iqsnap_entry_hdr_t *c = (const iqsnap_entry_hdr_t *)(const void *)buf;
    uint32_t ns = c->nsamps, na = c->n_ant;
    if (ns > h->cap_samples) ns = h->cap_samples;
    if (na > h->n_ant) na = h->n_ant;
    for (uint32_t a = 0; a < na; a++) memcpy(buf + IQSNAP_ENTRY_HDR_SIZE + a * ant_bytes, e + IQSNAP_ENTRY_HDR_SIZE + a * ant_bytes, (size_t)ns * 4u);
    __atomic_thread_fence(__ATOMIC_ACQUIRE);
    const uint64_t s2 = __atomic_load_n(&eh->seq, __ATOMIC_RELAXED);
    if (s2 != s1) { st->torn++; st->cur++; continue; }
    bool sane = c->pub_index == k && c->nslots <= h->slots_per_entry && c->nsamps <= h->cap_samples && c->n_ant == h->n_ant;
    uint64_t sum = 0;
    for (uint32_t i = 0; sane && i < c->nslots; i++) {
      sane = c->slots[i].offset == sum && c->slots[i].ticks == c->t0_ticks + (int64_t)c->slots[i].offset;
      sum += c->slots[i].len;
    }
    if (!sane || sum != c->nsamps) { st->corrupt++; st->cur++; continue; }
    if (c->status == IQSNAP_ENTRY_OK) {
      if (verify)
        for (uint32_t a = 0; a < na; a++) {
          const uint32_t *d = (const uint32_t *)(const void *)(buf + IQSNAP_ENTRY_HDR_SIZE + a * ant_bytes);
          for (uint32_t i = 0; i < ns; i++)
            if (d[i] != sim_sample(c->t0_ticks + i, a)) { st->inconsistent++; a = na; break; }
        }
      st->ok++; st->last_t0 = (uint64_t)c->t0_ticks;
    } else {
      st->aborted++;
    }
    st->cur++;
  }
}
#endif
