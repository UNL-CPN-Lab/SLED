/* test_ring.c - standalone tests of the iqsnap ring writer (IQSNAP_SPEC_v1.0 rev 3, T1 subset) against the unmodified
 * src/executables/iqsnap_ring.{h,c}. Run through run_tests.sh, which provides a private user+mount namespace with a
 * root-owned (inside the namespace) tmpfs, as the spec's rev-3 session did. Plain gcc -O2, no OAI.
 *   test_ring TMPFS_DIR EXT_DIR [only]
 * TMPFS_DIR: tmpfs, uid 0 in the namespace, 0755. TMPFS_DIR/small must be a 1 MiB tmpfs (FALLOCATE case).
 * EXT_DIR: a directory on a non-tmpfs filesystem (NOT_TMPFS case). */
#include "iqs_sim.h"
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <signal.h>
#include <sys/file.h>
#include <sys/mman.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>

static const char *g_dir, *g_ext;
static int g_fail, g_pass;
#define CHECK(c, ...)                                                    \
  do {                                                                   \
    if (c) {                                                             \
      g_pass++;                                                          \
    } else {                                                             \
      g_fail++;                                                          \
      printf("    FAIL %s:%d: ", __func__, __LINE__);                    \
      printf(__VA_ARGS__);                                               \
      printf("\n");                                                      \
    }                                                                    \
  } while (0)
#define SECTION(name) printf("== %s\n", name)

static iqsnap_ring_t g_r;
static char g_err[256];
static uint8_t *g_buf;                    /* reader scratch, >= largest stride */

static void mkd(char *out, size_t n, const char *sub, mode_t mode)
{
  snprintf(out, n, "%s/%s", g_dir, sub);
  mkdir(out, 0755);
  chmod(out, mode);
}
static void ring_path(char *out, size_t n, const char *sub) { char d[256]; mkd(d, sizeof d, sub, 0755); snprintf(out, n, "%s/iqsnap.ring", d); }
static void ring_drop(iqsnap_ring_t *r)   /* test-only teardown (the UE never unmaps or closes) */
{
  if (r->base) { munmap(r->base, r->size); close(r->fd); }
  memset(r, 0, sizeof *r);
  iqsnap_enabled = false;
}
static int count_new_files(const char *dir)
{
  int n = 0;
  DIR *d = opendir(dir);
  if (!d) return -1;
  struct dirent *de;
  while ((de = readdir(d))) if (strstr(de->d_name, ".new.")) n++;
  closedir(d);
  return n;
}
static short getlk(int fd)
{
  struct flock fl = {.l_type = F_RDLCK, .l_whence = SEEK_SET};
  if (fcntl(fd, F_OFD_GETLK, &fl) < 0) return -1;
  return fl.l_type;
}
static iqsnap_ctl_t *ctl_of(iqsnap_ring_t *r) { return (iqsnap_ctl_t *)(void *)(r->base + IQSNAP_CTL_OFF); }
static const iqsnap_entry_hdr_t *entry_of(iqsnap_ring_t *r, uint64_t n) { return (const iqsnap_entry_hdr_t *)(const void *)(r->entries + (n % r->n) * r->stride); }
static void run_slots(sim_ue_t *u, iqsnap_ring_t *r, uint64_t n, int32_t shift) { for (uint64_t i = 0; i < n; i++) sim_slot(u, r, shift); }
static void run_to_slot(sim_ue_t *u, iqsnap_ring_t *r, uint32_t slot) { do sim_slot(u, r, 0); while ((uint32_t)(u->abs_slot % SIM_SPF) != slot); }
/* bounded: open a capture (fails the check instead of spinning) */
#define OPEN_CAPTURE(u, r)                                                                                       do {                                                                                                             int _n = 0;                                                                                                    while (!(r)->active && _n++ < 20000) sim_slot((u), (r), 0);                                                    CHECK((r)->active, "no capture opened within 20000 slots (enabled=%d served=%llu req=%llu pub=%llu)",                 (int)iqsnap_enabled, (unsigned long long)(r)->served, (unsigned long long)ctl_of(r)->req_seq,                 (unsigned long long)(r)->h->pub_count);                                                                } while (0)
static double now_s(void) { struct timespec t; clock_gettime(CLOCK_MONOTONIC, &t); return t.tv_sec + t.tv_nsec * 1e-9; }

/* mock of 7.3 iqsnap_close (minus LOG): abort-publish an open entry and set CLOSED, only if still ours */
static void sim_close(iqsnap_ring_t *r)
{
  if (!r->h) return;
  const bool ours = !r->detached && __atomic_load_n(&iqsnap_enabled, __ATOMIC_RELAXED) && iqs_still_ours(r);
  if (ours) {
    struct timespec ts; clock_gettime(CLOCK_REALTIME, &ts);
    if (r->active) iqs_publish(r, IQSNAP_ENTRY_ABORTED_SHUTDOWN, (int64_t)ts.tv_sec * 1000000000LL + ts.tv_nsec);
    __atomic_store_n(&r->h->state, (uint32_t)IQSNAP_STATE_CLOSED, __ATOMIC_RELEASE);
  }
  __atomic_store_n(&iqsnap_enabled, false, __ATOMIC_RELAXED);
}

/* ---------------- create + header + liveness ---------------- */
static void t_create(void)
{
  SECTION("create: geometry, header, file mode, OFD write lock, constants");
  char p[300], d[256]; ring_path(p, sizeof p, "create"); mkd(d, sizeof d, "create", 0755);
  iqsnap_geom_t g; sim_geom(&g, p);
  const int rc = sim_create(&g_r, &g, g_err, sizeof g_err);
  CHECK(rc == IQS_E_OK, "create rc=%s (%s) errno=%d", iqsnap_err_name(rc), g_err, errno);
  if (rc) return;
  struct stat st; stat(p, &st);
  CHECK(S_ISREG(st.st_mode) && st.st_size == 1581056, "size %lld", (long long)st.st_size);
  CHECK((st.st_mode & 07777) == 0644 && st.st_uid == 0, "mode %o uid %u", st.st_mode & 07777, st.st_uid);
  char lk[300]; snprintf(lk, sizeof lk, "%s/.iqsnap.lock", d);
  CHECK(stat(lk, &st) == 0 && S_ISREG(st.st_mode) && (st.st_mode & 0777) == 0600, ".iqsnap.lock mode %o", st.st_mode & 0777);
  CHECK(count_new_files(d) == 0, "temp file left behind");
  const iqsnap_hdr_t *h = g_r.h;
  CHECK(h->magic == IQSNAP_MAGIC_U64 && memcmp(h, "OAIQSNAP", 8) == 0, "magic");
  CHECK(h->ver_major == 1 && h->ver_minor == 0 && h->endian_tag == IQSNAP_ENDIAN_TAG && h->abi_sig == 0xbd96024eu, "version/abi");
  CHECK(h->hdr_size == 4096 && h->ctl_off == 4096 && h->entries_off == 8192 && h->entry_hdr_size == 4096 && h->slot_desc_size == 64
            && h->sample_fmt == 1, "fixed sizes");
  CHECK(h->n_entries == 8 && h->n_ant == 1 && h->entry_stride == 196608 && h->file_size == 1581056 && h->cap_samples == 48128
            && h->slots_per_entry == 2, "geometry %u %u %llu %llu %u", h->n_entries, h->n_ant, (unsigned long long)h->entry_stride,
        (unsigned long long)h->file_size, h->cap_samples);
  CHECK(h->state == IQSNAP_STATE_RUNNING && h->pub_count == 0 && h->instance_id == g_r.instance_id && h->instance_id != 0, "state/instance");
  CHECK(strcmp(h->src_tag, "OAIQSNAP-1.0-SRC") == 0 && strcmp(h->image, "standalone-test") == 0, "src_tag/image");
  CHECK((h->static_flags & IQSNAP_SFL_MLOCK_OK) && !(h->static_flags & IQSNAP_SFL_SIGBUS_GUARD), "static_flags %#x", h->static_flags);
  CHECK(h->file_gid == -1 && h->file_mode == 0644 && h->pause_lease_ms == 5000 && h->frame_mod == 2 && h->period_ms == 1000, "knobs");
  const int ro = open(p, O_RDONLY | O_CLOEXEC);
  CHECK(getlk(ro) == F_WRLCK, "writer OFD write lock not visible via F_OFD_GETLK (got %d)", getlk(ro));
  /* spec open item (ORPHANED, [E]): after rm of the ring, F_OFD_GETLK on a reader's held fd still sees the writer's lock */
  CHECK(unlink(p) == 0 && getlk(ro) == F_WRLCK, "orphaned inode: writer lock not visible after unlink (got %d)", getlk(ro));
  printf("    orphan: after unlink, F_OFD_GETLK on the reader's fd -> %s (kernel %s)\n", getlk(ro) == F_WRLCK ? "F_WRLCK (writer alive)" : "UNEXPECTED",
         "6.8 host");
  close(ro);
  CHECK(g_r.period_ticks == 46080000 && g_r.tol_ticks == 460800 && g_r.req_gap_ticks == 4608000 && g_r.pause_lease_ns == 5000000000LL,
        "constants %lld %lld %lld", (long long)g_r.period_ticks, (long long)g_r.tol_ticks, (long long)g_r.req_gap_ticks);
  ring_drop(&g_r);
  /* T1.1 overflow constants (computed in int64 by ring_create) */
  struct { uint32_t period, gap; int64_t pt, gt; } ov[] = {{3600000, 60000, INT64_C(165888000000), INT64_C(2764800000)},
                                                            {93207, 100, INT64_C(4294978560), INT64_C(4608000)}};
  for (unsigned i = 0; i < 2; i++) {
    sim_geom(&g, p); g.period_ms = ov[i].period; g.req_min_gap_ms = ov[i].gap;
    CHECK(sim_create(&g_r, &g, g_err, sizeof g_err) == 0, "overflow create");
    CHECK(g_r.period_ticks == ov[i].pt && g_r.req_gap_ticks == ov[i].gt, "period_ms=%u -> %lld (want %lld), gap -> %lld (want %lld)",
          ov[i].period, (long long)g_r.period_ticks, (long long)ov[i].pt, (long long)g_r.req_gap_ticks, (long long)ov[i].gt);
    ring_drop(&g_r);
  }
}

/* ---------------- publish N, reader, lapping ---------------- */
static void t_publish(void)
{
  SECTION("publish: 20 s of slots at 1 Hz, 8-entry ring, reader with payload verification, lapping");
  char p[300]; ring_path(p, sizeof p, "pub");
  iqsnap_geom_t g; sim_geom(&g, p);
  if (sim_create(&g_r, &g, g_err, sizeof g_err)) { CHECK(0, "create %s", g_err); return; }
  sim_ue_t u; sim_init(&u, 1);
  run_slots(&u, &g_r, 40000, 0);
  const iqsnap_hdr_t *h = g_r.h;
  CHECK(h->pub_count == 20 && h->captures_ok == 20 && h->captures_started == 20 && h->captures_aborted == 0, "pub %llu ok %llu",
        (unsigned long long)h->pub_count, (unsigned long long)h->captures_ok);
  CHECK(h->discont_events == 1 && h->epoch == 1, "a clean run shows discont_events == 1 (got %llu)", (unsigned long long)h->discont_events);
  CHECK(h->hb_slots == 40000 && h->hb_seq == 80000 && h->hb_abs_slot == 39999 && (h->hb_flags & IQSNAP_HB_CFG_RECEIVED), "heartbeat");
  rd_t rd = {0};
  rd_pass(g_r.base, &rd, g_buf, true);
  CHECK(rd.ok == 8 && rd.lost == 12 && rd.torn == 0 && rd.corrupt == 0 && rd.inconsistent == 0, "reader ok %llu lost %llu torn %llu corrupt %llu inconsistent %llu",
        (unsigned long long)rd.ok, (unsigned long long)rd.lost, (unsigned long long)rd.torn, (unsigned long long)rd.corrupt,
        (unsigned long long)rd.inconsistent);
  for (uint64_t k = 12; k < 20; k++) {
    const iqsnap_entry_hdr_t *e = entry_of(&g_r, k);
    CHECK(e->seq == 2 * k + 2 && e->pub_index == k && e->status == IQSNAP_ENTRY_OK && e->nslots == 2 && e->nsamps == 46080, "entry %llu", (unsigned long long)k);
    CHECK((e->flags & IQSNAP_F_PERIODIC) && !(e->flags & IQSNAP_F_REQUESTED) && e->first_slot == 0 && e->first_frame % 2 == 0, "flags/frame");
    CHECK(e->slots[1].ticks == e->t0_ticks + 23040 && e->slots[0].rx_slot_type == 1 && (e->slots[0].sflags & IQSNAP_SF_CFG_RECEIVED), "slot desc");
    if (k > 12) CHECK(e->t0_ticks - entry_of(&g_r, k - 1)->t0_ticks == 46080000, "t0 spacing %lld", (long long)(e->t0_ticks - entry_of(&g_r, k - 1)->t0_ticks));
    CHECK(e->dev_type == SIM_DEV_RFSIM && e->first_ts == u.first_ts && e->rx_gain_applied_db == 18.0 && e->n_ant == 1, "rf metadata");
  }
  CHECK(entry_of(&g_r, 16)->flags & IQSNAP_F_PERIODIC, "periodic");
  /* T1.5: reader stalled at cur=3 while pub=20, N=8 */
  rd_t r2 = {.cur = 3};
  rd_pass(g_r.base, &r2, g_buf, true);
  CHECK(r2.lost == 9 && r2.ok == 8 && r2.cur == 20, "lapping: lost %llu ok %llu", (unsigned long long)r2.lost, (unsigned long long)r2.ok);
  /* close: no open entry -> state CLOSED, nothing published */
  sim_close(&g_r);
  CHECK(h->state == IQSNAP_STATE_CLOSED && h->pub_count == 20, "close");
  sim_free(&u);
  ring_drop(&g_r);
}

/* ---------------- T1.1 cadence ---------------- */
static void t_cadence(void)
{
  SECTION("cadence: 1e6 slots, random iq_shift in [-3,3] at slot 19, period 1000 ms, frame_mod 2");
  char p[300]; ring_path(p, sizeof p, "cad");
  iqsnap_geom_t g; sim_geom(&g, p); g.n_entries = 64;
  if (sim_create(&g_r, &g, g_err, sizeof g_err)) { CHECK(0, "create %s", g_err); return; }
  sim_ue_t u; sim_init(&u, 1); u.fill = false;
  srand(12345);
  int64_t prev_t0 = -1; uint64_t seen = 0, bad_frame = 0, bad_gap = 0;
  for (uint64_t i = 0; i < 1000000; i++) {
    sim_slot(&u, &g_r, (rand() % 7) - 3);
    while (seen < g_r.h->pub_count) {
      const iqsnap_entry_hdr_t *e = entry_of(&g_r, seen);
      if (e->first_frame % 2 != 0) bad_frame++;
      if (prev_t0 >= 0) {
        const int64_t dt = e->t0_ticks - prev_t0;
        if (dt < g_r.period_ticks - g_r.tol_ticks || dt >= g_r.period_ticks + g_r.tol_ticks) bad_gap++;
      }
      prev_t0 = e->t0_ticks; seen++;
    }
  }
  CHECK(seen >= 499 && seen <= 501, "captures %llu (expect 500 +-1)", (unsigned long long)seen);
  CHECK(bad_frame == 0 && bad_gap == 0, "bad_frame %llu bad_gap %llu", (unsigned long long)bad_frame, (unsigned long long)bad_gap);
  CHECK(g_r.h->shift_frames > 0 && g_r.h->discont_events == 1, "shift_frames %llu discont %llu", (unsigned long long)g_r.h->shift_frames,
        (unsigned long long)g_r.h->discont_events);
  sim_free(&u);
  ring_drop(&g_r);
}

/* ---------------- T1.2 discontinuity + unsynced gap + T1.6 abandoned ---------------- */
static void t_discont(void)
{
  SECTION("discontinuity: first_after_sync / tick jump / abs_slot jump mid-capture, unsynced gap, abandoned odd entry");
  char p[300]; ring_path(p, sizeof p, "disc");
  iqsnap_geom_t g; sim_geom(&g, p); sim_set_dur(&g, 2); g.frame_mod = 1; g.period_ms = 10; g.req_min_gap_ms = 10;
  if (sim_create(&g_r, &g, g_err, sizeof g_err)) { CHECK(0, "create %s", g_err); return; }
  const iqsnap_hdr_t *h = g_r.h;
  sim_ue_t u; sim_init(&u, 1);
  run_slots(&u, &g_r, 40, 0);                          /* 2 full frames: 2 OK captures */
  CHECK(h->pub_count == 2 && h->captures_ok == 2, "warmup pub %llu", (unsigned long long)h->pub_count);
  run_to_slot(&u, &g_r, 1);                            /* capture open, 2 of 4 slots copied */
  CHECK(g_r.active && g_r.slot_i == 2, "capture open");
  u.first_after_sync = 1;                              /* resync */
  sim_slot(&u, &g_r, 0);
  const iqsnap_entry_hdr_t *e = entry_of(&g_r, 2);
  CHECK(h->pub_count == 3 && e->status == IQSNAP_ENTRY_ABORTED_DISCONT && e->nslots == 2 && e->seq == 6, "abort published at the next slot");
  CHECK(h->epoch == 2 && h->discont_events == 2 && h->last_disc_tick_delta == 0 && h->last_disc_abs_delta == 1, "epoch %llu deltas %lld %lld",
        (unsigned long long)h->epoch, (long long)h->last_disc_tick_delta, (long long)h->last_disc_abs_delta);
  run_to_slot(&u, &g_r, 0); run_to_slot(&u, &g_r, 3);   /* next frame: capture slots 0-3 */
  CHECK(h->pub_count == 4 && (entry_of(&g_r, 3)->flags & IQSNAP_F_FIRST_IN_EPOCH) && entry_of(&g_r, 3)->epoch == 2, "next capture FIRST_IN_EPOCH");
  run_to_slot(&u, &g_r, 1);
  u.tick += 1000;                                      /* tick gap of 1000 samples mid-capture */
  sim_slot(&u, &g_r, 0);
  CHECK(h->pub_count == 5 && entry_of(&g_r, 4)->status == IQSNAP_ENTRY_ABORTED_DISCONT && h->last_disc_tick_delta == 1000, "tick jump: delta %lld",
        (long long)h->last_disc_tick_delta);
  run_to_slot(&u, &g_r, 1);
  u.abs_slot += 5;                                     /* abs_slot jump (tick contiguous) */
  sim_slot(&u, &g_r, 0);
  CHECK(entry_of(&g_r, h->pub_count - 1)->status == IQSNAP_ENTRY_ABORTED_DISCONT && h->last_disc_abs_delta == 6, "abs jump: delta %lld",
        (long long)h->last_disc_abs_delta);
  /* unsynced gap: open a capture, then the hook is not called (F37) */
  run_to_slot(&u, &g_r, 0);
  OPEN_CAPTURE(&u, &g_r);
  const uint64_t pub0 = h->pub_count, hb0 = h->hb_slots, ack0 = h->req_ack;
  const iqsnap_entry_hdr_t *odd = entry_of(&g_r, pub0);
  CHECK(odd->seq == 2 * pub0 + 1, "open entry is odd");
  rd_t rd = {.cur = pub0};
  const double t0 = now_s();
  for (int i = 0; i < 100000; i++) rd_pass(g_r.base, &rd, g_buf, false);
  const double dt = now_s() - t0;
  CHECK(rd.ok == 0 && rd.lost == 0 && rd.torn == 0 && rd.cur == pub0, "reader read the odd entry");
  CHECK(dt < 0.5, "100k reader passes over an abandoned entry took %.3f s (no spinning)", dt);
  printf("    abandoned entry: 100000 reader passes in %.1f ms (%.0f ns/pass), cursor stays at pub_count\n", dt * 1e3, dt * 1e9 / 100000);
  CHECK(h->pub_count == pub0 && h->hb_slots == hb0 && h->req_ack == ack0, "frozen while unsynced");
  u.tick += 5 * SIM_SPFRM; u.abs_slot += 1234; u.first_after_sync = 1;   /* resync after the gap */
  sim_slot(&u, &g_r, 0);
  CHECK(h->pub_count == pub0 + 1 && odd->status == IQSNAP_ENTRY_ABORTED_DISCONT && odd->seq == 2 * pub0 + 2, "abort at the first synced slot");
  /* geometry guard (defensive path): iq_shift >= slot length on the last slot */
  run_to_slot(&u, &g_r, 18);
  const uint64_t gs0 = h->geom_skips;
  sim_slot(&u, &g_r, 23040);
  CHECK(h->geom_skips == gs0 + 1, "geom_skips");
  /* close with an open entry: ABORTED_SHUTDOWN + CLOSED */
  u.first_after_sync = 1; run_to_slot(&u, &g_r, 0);
  CHECK(g_r.active, "open before close");
  const uint64_t pc = h->pub_count;
  sim_close(&g_r);
  CHECK(h->pub_count == pc + 1 && entry_of(&g_r, pc)->status == IQSNAP_ENTRY_ABORTED_SHUTDOWN && h->state == IQSNAP_STATE_CLOSED, "close");
  sim_free(&u);
  ring_drop(&g_r);
}

/* ---------------- T1.3 requests ---------------- */
static void t_requests(void)
{
  SECTION("requests: request-only mode, coalescing, rate limit, garbage req_seq, abort then retry, req_ack on OK only");
  char p[300]; ring_path(p, sizeof p, "req");
  iqsnap_geom_t g; sim_geom(&g, p); g.period_ms = 0;
  if (sim_create(&g_r, &g, g_err, sizeof g_err)) { CHECK(0, "create %s", g_err); return; }
  const iqsnap_hdr_t *h = g_r.h; iqsnap_ctl_t *c = ctl_of(&g_r);
  sim_ue_t u; sim_init(&u, 1);
  run_slots(&u, &g_r, 2000, 0);
  CHECK(h->pub_count == 0, "period 0: no periodic capture");
  __atomic_store_n(&c->req_seq, 1, __ATOMIC_RELEASE);
  run_slots(&u, &g_r, 80, 0);
  CHECK(h->pub_count == 1 && h->req_ack == 1 && h->req_accepted == 1 && (entry_of(&g_r, 0)->flags & IQSNAP_F_REQUESTED)
            && entry_of(&g_r, 0)->req_id == 1, "request served");
  run_slots(&u, &g_r, 400, 0);                         /* > gap */
  __atomic_store_n(&c->req_seq, 5, __ATOMIC_RELEASE);  /* coalesced: one capture */
  run_slots(&u, &g_r, 80, 0);
  CHECK(h->pub_count == 2 && h->req_ack == 5, "coalesce: pub %llu ack %llu", (unsigned long long)h->pub_count, (unsigned long long)h->req_ack);
  __atomic_store_n(&c->req_seq, 6, __ATOMIC_RELEASE);  /* immediately: rate-limited */
  const uint64_t d0 = h->n_req_deferred;
  run_slots(&u, &g_r, 400, 0);
  const int64_t gap = entry_of(&g_r, 2)->t0_ticks - entry_of(&g_r, 1)->t0_ticks;
  CHECK(h->pub_count == 3 && h->n_req_deferred > d0 && gap >= g_r.req_gap_ticks - g_r.tol_ticks, "rate limit: deferred %llu gap %lld",
        (unsigned long long)(h->n_req_deferred - d0), (long long)gap);
  /* garbage req_seq hammered every slot for 1 s: at most one capture per gap */
  const uint64_t p0 = h->pub_count;
  for (int i = 0; i < 2000; i++) { __atomic_store_n(&c->req_seq, 0x9e3779b97f4a7c15ull * (uint64_t)(i + 7), __ATOMIC_RELEASE); sim_slot(&u, &g_r, 0); }
  CHECK(h->pub_count - p0 <= 11, "hammer: %llu captures in 1 s (<= 1000/req_min_gap_ms + 1)", (unsigned long long)(h->pub_count - p0));
  /* abort then automatic retry */
  run_slots(&u, &g_r, 400, 0);
  run_to_slot(&u, &g_r, 19);                           /* position first, then post the request */
  __atomic_store_n(&c->req_seq, 777, __ATOMIC_RELEASE);
  OPEN_CAPTURE(&u, &g_r);
  CHECK(g_r.cap_req == 777, "request accepted");
  u.first_after_sync = 1; sim_slot(&u, &g_r, 0);      /* discontinuity aborts it */
  CHECK(entry_of(&g_r, h->pub_count - 1)->status == IQSNAP_ENTRY_ABORTED_DISCONT && h->req_ack != 777, "aborted, req_ack not advanced");
  run_slots(&u, &g_r, 400, 0);
  CHECK(h->req_ack == 777 && entry_of(&g_r, h->pub_count - 1)->status == IQSNAP_ENTRY_OK && entry_of(&g_r, h->pub_count - 1)->req_id == 777,
        "retried automatically and acked after OK");
  sim_free(&u);
  ring_drop(&g_r);
}

/* ---------------- T1.7 slot 19 geometry ---------------- */
static void t_slot19(void)
{
  SECTION("slot 19: iq_shift in {-2048,-1,0,1,3} -> len = L - s; s = -2049 -> CLIPPED; ticks == t0 + offset");
  char p[300]; ring_path(p, sizeof p, "s19");
  iqsnap_geom_t g; sim_geom(&g, p); g.start_slot = 18; g.frame_mod = 1; g.period_ms = 10; g.req_min_gap_ms = 10; g.n_entries = 16;
  if (sim_create(&g_r, &g, g_err, sizeof g_err)) { CHECK(0, "create %s", g_err); return; }
  sim_ue_t u; sim_init(&u, 1);
  const int32_t sh[] = {-2048, -1, 0, 1, 3, -2049};
  for (unsigned i = 0; i < 6; i++) {
    const uint64_t n0 = g_r.h->pub_count;
    run_slots(&u, &g_r, SIM_SPF, sh[i]);               /* one frame: 18,19 captured with shift sh[i] */
    for (int k = 0; g_r.h->pub_count == n0 && k < 100; k++) sim_slot(&u, &g_r, sh[i]);
    const iqsnap_entry_hdr_t *e = entry_of(&g_r, n0);
    rd_t rd = {.cur = n0};
    rd_pass(g_r.base, &rd, g_buf, true);
    const uint32_t want = sh[i] < -2048 ? 48128u - 23040u : (uint32_t)(23040 - sh[i]);
    CHECK(e->status == IQSNAP_ENTRY_OK && e->nslots == 2 && e->slots[1].slot == 19 && e->slots[1].len == want && e->nsamps == 23040 + want,
          "s=%d: len %u want %u", sh[i], e->slots[1].len, want);
    CHECK(e->slots[1].ticks == e->t0_ticks + (int64_t)e->slots[1].offset && (e->slots[1].sflags & IQSNAP_SF_LAST_SLOT) && (e->flags & IQSNAP_F_LAST_SLOT),
          "s=%d ticks/last", sh[i]);
    CHECK(!!(e->flags & IQSNAP_F_SHIFTED) == (sh[i] != 0) && !!(e->flags & IQSNAP_F_CLIPPED) == (sh[i] < -2048), "s=%d flags %#x", sh[i], e->flags);
    CHECK(rd.ok == 1 && rd.inconsistent == 0 && rd.corrupt == 0, "s=%d payload", sh[i]);
  }
  CHECK(g_r.h->clipped_slots == 1, "clipped_slots %llu", (unsigned long long)g_r.h->clipped_slots);
  sim_free(&u);
  ring_drop(&g_r);
}

/* ---------------- T1.11 pause lease ---------------- */
static void t_pause(void)
{
  SECTION("pause lease: honoured fresh; ignored stale / zero / >1 s future; level 2 blocks requests; hb_flags bits");
  char p[300]; ring_path(p, sizeof p, "pause");
  iqsnap_geom_t g; sim_geom(&g, p); g.frame_mod = 1; g.period_ms = 10; g.req_min_gap_ms = 10;
  if (sim_create(&g_r, &g, g_err, sizeof g_err)) { CHECK(0, "create %s", g_err); return; }
  const iqsnap_hdr_t *h = g_r.h; iqsnap_ctl_t *c = ctl_of(&g_r);
  sim_ue_t u; sim_init(&u, 1); u.fill = false;
  run_slots(&u, &g_r, 200, 0);
  uint64_t p0 = h->pub_count;
  CHECK(p0 == 10, "baseline 10 captures in 10 frames (%llu)", (unsigned long long)p0);
  struct { int64_t hb_off; uint32_t level; bool honoured; const char *what; } cs[] = {
      {0, 1, true, "fresh lease, level 1"}, {500000000, 1, true, "0.5 s future (within skew)"},
      {-6000000000LL, 1, false, "stale (6 s > 5 s lease)"}, {INT64_MIN, 1, false, "pause_hb_ns = 0"},
      {2000000000, 1, false, "2 s in the future"}};
  for (unsigned i = 0; i < 5; i++) {
    p0 = h->pub_count;
    for (int f = 0; f < 10; f++) {                     /* the pauser refreshes its lease once per frame */
      const int64_t hb = cs[i].hb_off == INT64_MIN ? 0 : u.wall_ns + cs[i].hb_off;
      __atomic_store_n(&c->pause_hb_ns, hb, __ATOMIC_RELEASE); __atomic_store_n(&c->host_pause, cs[i].level, __ATOMIC_RELEASE);
      run_slots(&u, &g_r, SIM_SPF, 0);
    }
    const uint32_t lvl = (h->hb_flags & IQSNAP_HB_PAUSE_MASK) >> IQSNAP_HB_PAUSE_SHIFT;
    const bool exp = !!(h->hb_flags & IQSNAP_HB_PAUSE_EXPIRED);
    CHECK(cs[i].honoured ? (h->pub_count == p0 && lvl == 1 && !exp) : (h->pub_count - p0 == 10 && lvl == 0 && exp),
          "%s: captures %llu, hb level %u expired %d", cs[i].what, (unsigned long long)(h->pub_count - p0), lvl, exp);
  }
  /* level 1 lets requests through, level 2 blocks them */
  for (uint32_t lvl = 1; lvl <= 2; lvl++) {
    p0 = h->pub_count;
    __atomic_store_n(&c->req_seq, 100 + lvl, __ATOMIC_RELEASE);
    for (int f = 0; f < 10; f++) {
      __atomic_store_n(&c->pause_hb_ns, u.wall_ns, __ATOMIC_RELEASE); __atomic_store_n(&c->host_pause, lvl, __ATOMIC_RELEASE);
      run_slots(&u, &g_r, SIM_SPF, 0);
    }
    CHECK(lvl == 1 ? (h->pub_count - p0 == 1 && h->req_ack == 101) : (h->pub_count == p0 && h->req_ack == 101),
          "pause %u with a request: %llu captures, req_ack %llu", lvl, (unsigned long long)(h->pub_count - p0), (unsigned long long)h->req_ack);
    CHECK(((h->hb_flags & IQSNAP_HB_PAUSE_MASK) >> IQSNAP_HB_PAUSE_SHIFT) == lvl, "hb level %u", lvl);
  }
  sim_free(&u);
  ring_drop(&g_r);
}

/* ---------------- T1.4 / T1.10 seqlock under load ---------------- */
typedef struct { iqsnap_ring_t *r; sim_ue_t *u; volatile int stop; double secs; uint64_t slots; } wr_arg_t;
static void *writer_thr(void *a_)
{
  wr_arg_t *a = a_;
  const double t0 = now_s();
  unsigned seed = 99;
  while (now_s() - t0 < a->secs) {
    for (int i = 0; i < 20; i++) sim_slot(a->u, a->r, (int32_t)(rand_r(&seed) % 7) - 3);
    a->slots += 20;
  }
  a->stop = 1;
  return NULL;
}
static void t_seqlock(const char *tag)
{
  printf("== seqlock under load%s: writer at maximum rate (every slot, dur 10, 2-entry ring) vs a verifying reader thread\n", tag);
  char p[300]; ring_path(p, sizeof p, "seq");
  iqsnap_geom_t g; sim_geom(&g, p); sim_set_dur(&g, 10); g.frame_mod = 1; g.period_ms = 10; g.req_min_gap_ms = 10; g.n_entries = 2;
  if (sim_create(&g_r, &g, g_err, sizeof g_err)) { CHECK(0, "create %s", g_err); return; }
  sim_ue_t u; sim_init(&u, 1);
  wr_arg_t a = {.r = &g_r, .u = &u, .secs = 1.5};
  pthread_t th; pthread_create(&th, NULL, writer_thr, &a);
  rd_t rd = {0};
  while (!a.stop) rd_pass(g_r.base, &rd, g_buf, true);
  pthread_join(th, NULL);
  printf("    writer %llu slots, %llu captures; reader passes %llu ok %llu lost %llu torn %llu corrupt %llu inconsistent %llu\n",
         (unsigned long long)a.slots, (unsigned long long)g_r.h->pub_count, (unsigned long long)rd.passes, (unsigned long long)rd.ok,
         (unsigned long long)rd.lost, (unsigned long long)rd.torn, (unsigned long long)rd.corrupt, (unsigned long long)rd.inconsistent);
  CHECK(rd.inconsistent == 0 && rd.corrupt == 0, "accepted an inconsistent entry");
  CHECK(rd.ok > 0 && rd.torn + rd.lost > 0, "detection never exercised (ok %llu torn %llu lost %llu)", (unsigned long long)rd.ok,
        (unsigned long long)rd.torn, (unsigned long long)rd.lost);
  sim_free(&u);
  ring_drop(&g_r);
}

/* ---------------- T1.8 create failures ---------------- */
static void expect_fail(const char *what, const char *path, iqsnap_geom_t *g, int want)
{
  g->path = path;
  const int rc = sim_create(&g_r, g, g_err, sizeof g_err);
  const int e = errno;
  CHECK(rc == want, "%s: got %s (%s), want %s", what, iqsnap_err_name(rc), g_err, iqsnap_err_name(want));
  CHECK(g_r.base == NULL && g_r.h == NULL && !iqsnap_enabled, "%s: ring not zeroed / iqsnap enabled after a failure", what);
  printf("    %-44s -> %-13s detail=\"%s\" errno=%d\n", what, iqsnap_err_name(rc), g_err, e);
  if (rc == IQS_E_OK) ring_drop(&g_r);
}
static void t_create_fail(void)
{
  SECTION("create failure matrix (each disables iqsnap and leaves no temp file)");
  char p[300], d[256];
  iqsnap_geom_t g; sim_geom(&g, "");
  snprintf(p, sizeof p, "%s/missing/iqsnap.ring", g_dir); expect_fail("missing directory", p, &g, IQS_E_NO_DIR);
  snprintf(p, sizeof p, "%s/iqsnap.ring", g_ext); expect_fail("directory on a non-tmpfs filesystem", p, &g, IQS_E_NOT_TMPFS);
  expect_fail("container /dev/shm (same st_dev)", "/dev/shm/iqsnap_selftest.ring", &g, IQS_E_CONTAINER_SHM);
  expect_fail("directory owned by a non-root uid (/run)", "/run/iqsnap_selftest.ring", &g, IQS_E_DIR_PERMS);
  mkd(d, sizeof d, "ww", 0777); snprintf(p, sizeof p, "%s/iqsnap.ring", d); expect_fail("world-writable directory", p, &g, IQS_E_DIR_PERMS);
  mkd(d, sizeof d, "gw", 0775); snprintf(p, sizeof p, "%s/iqsnap.ring", d); expect_fail("group-writable directory", p, &g, IQS_E_DIR_PERMS);
  mkd(d, sizeof d, "lk", 0755);
  { char l[300]; snprintf(l, sizeof l, "%s/.iqsnap.lock", d); int fd = open(l, O_CREAT | O_WRONLY, 0644); fchmod(fd, 0644); close(fd); }
  snprintf(p, sizeof p, "%s/iqsnap.ring", d); expect_fail(".iqsnap.lock mode 0644", p, &g, IQS_E_DIR_PERMS);
  mkd(d, sizeof d, "fifo", 0755); snprintf(p, sizeof p, "%s/iqsnap.ring", d); mkfifo(p, 0644); expect_fail("FIFO at the ring path", p, &g, IQS_E_NOT_REGULAR);
  CHECK(count_new_files(d) == 0, "temp left after NOT_REGULAR");
  mkd(d, sizeof d, "sym", 0755); snprintf(p, sizeof p, "%s/iqsnap.ring", d); if (symlink("/etc/hostname", p)) perror("symlink"); expect_fail("symlink at the ring path", p, &g, IQS_E_NOT_REGULAR);
  mkd(d, sizeof d, "small", 0755); snprintf(p, sizeof p, "%s/iqsnap.ring", d); expect_fail("1 MiB tmpfs (ring 1.58 MB)", p, &g, IQS_E_FALLOCATE);
  CHECK(count_new_files(d) == 0, "temp left after FALLOCATE");
  ring_path(p, sizeof p, "size"); g.max_file_bytes = 1u << 20; expect_fail("max_ring_mb 1 (ring 1.58 MB)", p, &g, IQS_E_SIZE); g.max_file_bytes = 64u << 20;
  /* RING_LOCKED: a live writer holds the ring */
  ring_path(p, sizeof p, "rl"); mkd(d, sizeof d, "rl", 0755);
  iqsnap_ring_t live; g.path = p;
  CHECK(iqsnap_ring_create(&live, &g, g_err, sizeof g_err) == 0, "live writer");
  const uint64_t inst = live.instance_id;
  expect_fail("another live writer holds the ring", p, &g, IQS_E_RING_LOCKED);
  CHECK(live.h->instance_id == inst && count_new_files(d) == 0, "live ring untouched / temp left");
  /* must not block: a stale ring held by reader flock(LOCK_SH) and an OFD read lock */
  munmap(live.base, live.size); close(live.fd);
  int f1 = open(p, O_RDONLY), f2 = open(p, O_RDONLY);
  flock(f1, LOCK_SH);
  struct flock rl = {.l_type = F_RDLCK, .l_whence = SEEK_SET};
  CHECK(fcntl(f2, F_OFD_SETLK, &rl) == 0, "reader OFD read lock");
  g.path = p;
  int rc = sim_create(&g_r, &g, g_err, sizeof g_err);
  CHECK(rc == IQS_E_OK && g_r.instance_id != inst && strstr(g_err, "replacing stale ring"), "stale ring with reader locks: %s (%s)", iqsnap_err_name(rc), g_err);
  printf("    %-44s -> %-13s note=\"%s\"\n", "stale ring + reader flock + OFD read lock", iqsnap_err_name(rc), g_err);
  close(f1); close(f2);
  if (rc == 0) ring_drop(&g_r);
  /* DIR_LOCK: the creation lock is held for 3 s by another process */
  ring_path(p, sizeof p, "dl"); mkd(d, sizeof d, "dl", 0755);
  int pp[2]; if (pipe(pp)) return;
  pid_t pid = fork();
  if (pid == 0) {
    char l[300]; snprintf(l, sizeof l, "%s/.iqsnap.lock", d);
    int fd = open(l, O_RDWR | O_CREAT, 0600);
    struct flock wl = {.l_type = F_WRLCK, .l_whence = SEEK_SET};
    if (fcntl(fd, F_OFD_SETLK, &wl)) _exit(3);
    if (write(pp[1], "x", 1) != 1) _exit(4);
    sleep(3);
    _exit(0);
  }
  char x; if (read(pp[0], &x, 1) != 1) CHECK(0, "lock holder");
  const double t0 = now_s();
  expect_fail("creation lock held for 3 s", p, &g, IQS_E_DIR_LOCK);
  const double dt = now_s() - t0;
  CHECK(dt > 1.9 && dt < 2.9, "DIR_LOCK after %.2f s (want about 2 s)", dt);
  waitpid(pid, NULL, 0); close(pp[0]); close(pp[1]);
  /* MLOCK with a 64 KiB memlock limit (in a child); require_mlock=0 continues unlocked */
  ring_path(p, sizeof p, "ml");
  pid = fork();
  if (pid == 0) {
    struct rlimit lim = {65536, 65536};
    setrlimit(RLIMIT_MEMLOCK, &lim);
    g.path = p;
    int r1 = sim_create(&g_r, &g, g_err, sizeof g_err);
    if (r1 != IQS_E_MLOCK) _exit(10 + r1);
    g.require_mlock = false;
    int r2 = sim_create(&g_r, &g, g_err, sizeof g_err);
    if (r2 != IQS_E_OK) _exit(40 + r2);
    if (g_r.h->static_flags & IQSNAP_SFL_MLOCK_OK) _exit(70);
    if (!strstr(g_err, "mlock failed")) _exit(71);
    _exit(0);
  }
  int st = 0; waitpid(pid, &st, 0);
  CHECK(WIFEXITED(st) && WEXITSTATUS(st) == 0, "MLOCK child exit %d", WEXITSTATUS(st));
  printf("    %-44s -> %s\n", "memlock 64 KiB, require_mlock=1 / =0", WIFEXITED(st) && WEXITSTATUS(st) == 0 ? "MLOCK / OK unlocked (MLOCK_OK clear)" : "UNEXPECTED");
  /* two creators racing on one directory */
  ring_path(p, sizeof p, "race");
  int go[2]; if (pipe(go)) return;
  pid_t kids[2];
  for (int k = 0; k < 2; k++) {
    kids[k] = fork();
    if (kids[k] == 0) {
      close(go[1]); char y; if (read(go[0], &y, 1) < 0) _exit(99);
      g.path = p;
      int r = iqsnap_ring_create(&g_r, &g, g_err, sizeof g_err);
      usleep(300000);                                  /* hold the ring while the other one probes */
      _exit(r);
    }
  }
  close(go[0]); close(go[1]);                          /* EOF releases both at once */
  int codes[2];
  for (int k = 0; k < 2; k++) { waitpid(kids[k], &st, 0); codes[k] = WIFEXITED(st) ? WEXITSTATUS(st) : -1; }
  const int ok = (codes[0] == 0) + (codes[1] == 0);
  const int other = codes[0] == 0 ? codes[1] : codes[0];
  CHECK(ok == 1 && (other == IQS_E_DIR_LOCK || other == IQS_E_RING_LOCKED), "race: %s / %s", iqsnap_err_name(codes[0]), iqsnap_err_name(codes[1]));
  printf("    %-44s -> %s + %s\n", "two creators started together", iqsnap_err_name(codes[0]), iqsnap_err_name(codes[1]));
  snprintf(d, sizeof d, "%s/race", g_dir);
  CHECK(count_new_files(d) == 0, "race left a temp file");
}

/* ---------------- T1.9 SIGBUS guard and identity check (each case in a child) ---------------- */
static void child_prep(const char *errpath)
{
  struct rlimit z = {0, 0};
  setrlimit(RLIMIT_CORE, &z);                          /* deliberate crashes leave no core */
  int fd = open(errpath, O_CREAT | O_TRUNC | O_WRONLY, 0644);
  dup2(fd, 2); close(fd);
}
static int count_in_file(const char *path, const char *needle)
{
  char b[8192] = {0};
  int fd = open(path, O_RDONLY); if (fd < 0) return -1;
  ssize_t n = read(fd, b, sizeof b - 1); close(fd);
  int c = 0; for (char *q = b; n > 0 && (q = strstr(q, needle)); q++) c++;
  return c;
}
/* (a)/(b)/(f): truncate to 8192 B (pages 0-1 kept) while a capture is open; the next copy faults inside the ring */
static int guard_trunc_child(uint32_t dur, uint32_t entries, uint64_t maxmb, const char *sub, double *stall_us, int *pages)
{
  char p[300]; ring_path(p, sizeof p, sub);
  iqsnap_geom_t g; sim_geom(&g, p); sim_set_dur(&g, dur); g.frame_mod = 1; g.period_ms = 10; g.req_min_gap_ms = 10;
  g.n_entries = entries; g.max_file_bytes = maxmb << 20; g.sigbus_guard = true;
  if (sim_create(&g_r, &g, g_err, sizeof g_err)) return 20;
  if (!(g_r.h->static_flags & IQSNAP_SFL_SIGBUS_GUARD)) return 21;
  sim_ue_t u; sim_init(&u, 1);
  run_slots(&u, &g_r, 3 * SIM_SPF, 0);
  run_to_slot(&u, &g_r, 0);                            /* a capture is open, slot 0 copied */
  if (!g_r.active || g_r.nparts < 2) return 22;
  u.fill = false;                                      /* time the hook, not the synthetic fill */
  double t0 = now_s(); sim_slot(&u, &g_r, 0); const double base_us = (now_s() - t0) * 1e6;   /* baseline capture slot */
  run_to_slot(&u, &g_r, 0);                            /* the next capture is open, slot 0 copied */
  if (!g_r.active) return 22;
  const uint64_t pub0 = g_r.h->pub_count, next0 = g_r.next_n;
  int fd2 = open(p, O_RDWR); if (fd2 < 0) return 23;
  if (ftruncate(fd2, 8192)) return 24;                 /* pages 0-1 survive: identity passes, the copy faults */
  t0 = now_s(); sim_slot(&u, &g_r, 0); *stall_us = (now_s() - t0) * 1e6;
  *pages = iqsnap_guard_pages();
  if (iqsnap_enabled) return 25;
  if (iqsnap_guard_fired() != 1) return 26;
  if (*pages < 1 || *pages > (int)(1 + 3 + (SIM_SLOT * 4 + 4095) / 4096)) return 27;
  if (g_r.next_n != next0) return 28;                  /* the in-flight capture was never published */
  /* refill to the full size before anything else: the publish point is past, nothing may appear */
  if (ftruncate(fd2, (off_t)g_r.size)) return 29;
  run_slots(&u, &g_r, 3 * SIM_SPF, 0);                 /* call-site guard: iqsnap_enabled is false */
  uint64_t pc = 0;
  if (pread(fd2, &pc, 8, offsetof(iqsnap_hdr_t, pub_count)) != 8 || pc != pub0) return 30;
  if (iqsnap_guard_pages() != *pages) return 31;      /* no further faults */
  printf("    ring %7.2f MB: baseline capture slot %.1f us, faulting slot %.1f us, %d pages remapped\n", g_r.size / 1e6, base_us, *stall_us, *pages);
  fflush(stdout);
  return 0;
}
static void t_guard(void)
{
  SECTION("SIGBUS guard + identity check (each case in a forked child, RLIMIT_CORE 0)");
  char ep[300];
  double st_a = 0, st_b = 0; int pg = 0;
  struct { const char *name; uint32_t dur, ent; uint64_t mb; double *st; } tc[] = {{"a", 1, 8, 64, &st_a}, {"b", 10, 32, 128, &st_b}};
  for (int i = 0; i < 2; i++) {
    snprintf(ep, sizeof ep, "%s/guard_%s.err", g_dir, tc[i].name);
    int pp[2]; if (pipe(pp)) return;
    pid_t pid = fork();
    if (pid == 0) {
      child_prep(ep);
      double s = 0; int pages = 0;
      char sub[16]; snprintf(sub, sizeof sub, "g%s", tc[i].name);
      int r = guard_trunc_child(tc[i].dur, tc[i].ent, tc[i].mb, sub, &s, &pages);
      if (write(pp[1], &s, sizeof s) < 0 || write(pp[1], &pages, sizeof pages) < 0) _exit(98);
      _exit(r);
    }
    close(pp[1]);
    double s = -1; int pages = -1;
    if (read(pp[0], &s, sizeof s) != sizeof s || read(pp[0], &pages, sizeof pages) != sizeof pages) s = -1;
    close(pp[0]);
    int st = 0; waitpid(pid, &st, 0);
    *tc[i].st = s; pg = pages;
    CHECK(WIFEXITED(st) && WEXITSTATUS(st) == 0, "(%s) truncation child: %s %d", tc[i].name, WIFEXITED(st) ? "exit" : "signal",
          WIFEXITED(st) ? WEXITSTATUS(st) : WTERMSIG(st));
    CHECK(count_in_file(ep, "iqsnap: SIGBUS inside the ring") == 1, "(%s) guard stderr line count %d", tc[i].name,
          count_in_file(ep, "iqsnap: SIGBUS inside the ring"));
  }
  (void)pg;
  CHECK(st_a > 0 && st_b > 0 && st_a < 1000 && st_b < 1000, "faulting-slot stall %.1f / %.1f us (must be < 1 ms)", st_a, st_b);
  CHECK(st_b < 2.0 * st_a + 50.0, "stall grows with ring size: %.1f us (1.6 MB) vs %.1f us (59 MB)", st_a, st_b);
  /* (d) signals that are not in-ring synchronous faults keep the default action */
  for (int k = 0; k < 3; k++) {
    snprintf(ep, sizeof ep, "%s/guard_d%d.err", g_dir, k);
    pid_t pid = fork();
    if (pid == 0) {
      child_prep(ep);
      char p[300]; char sub[16]; snprintf(sub, sizeof sub, "gd%d", k); ring_path(p, sizeof p, sub);
      iqsnap_geom_t g; sim_geom(&g, p); g.sigbus_guard = true;
      if (sim_create(&g_r, &g, g_err, sizeof g_err)) _exit(20);
      if (k == 0) kill(getpid(), SIGBUS);
      if (k == 1) { union sigval v = {.sival_ptr = g_r.base + 4096}; sigqueue(getpid(), SIGBUS, v); }
      if (k == 2) {                                    /* fault on an unrelated truncated mapping */
        int mfd = memfd_create("other", 0); if (ftruncate(mfd, 65536)) _exit(21);
        volatile uint8_t *m = mmap(NULL, 65536, PROT_READ | PROT_WRITE, MAP_SHARED, mfd, 0);
        if (ftruncate(mfd, 0)) _exit(22);
        m[8192] = 1;
      }
      usleep(100000);
      _exit(0);                                        /* survived: wrong */
    }
    int st = 0; waitpid(pid, &st, 0);
    static const char *nm[] = {"kill(SIGBUS)", "sigqueue(SIGBUS, ptr into ring)", "fault on an unrelated truncated mapping"};
    CHECK(WIFSIGNALED(st) && WTERMSIG(st) == SIGBUS, "(d) %s did not kill with SIGBUS (status %#x)", nm[k], st);
    printf("    (d) %-42s -> %s\n", nm[k], WIFSIGNALED(st) && WTERMSIG(st) == SIGBUS ? "killed by SIGBUS (default action kept)" : "UNEXPECTED");
  }
  /* (e)/(g) same-size refills, guard on and off: the identity check trips at the next call, no SIGBUS, close writes nothing */
  static const char *en[] = {"truncate 0 + truncate size (guard on)", "cp of another instance's ring (guard on)",
                             "cp of a saved copy of the same instance", "truncate 0 + truncate size (guard OFF)"};
  for (int k = 0; k < 4; k++) {
    snprintf(ep, sizeof ep, "%s/guard_e%d.err", g_dir, k);
    pid_t pid = fork();
    if (pid == 0) {
      child_prep(ep);
      char p[300], q[300]; char sub[16]; snprintf(sub, sizeof sub, "ge%d", k); ring_path(p, sizeof p, sub);
      iqsnap_geom_t g; sim_geom(&g, p); g.frame_mod = 1; g.period_ms = 10; g.req_min_gap_ms = 10; g.sigbus_guard = (k != 3);
      uint8_t *other = NULL;
      if (k == 1) {                                    /* another instance's ring, same size */
        snprintf(sub, sizeof sub, "ge%dx", k); ring_path(q, sizeof q, sub); g.path = q; iqsnap_geom_t g2 = g; g2.sigbus_guard = false;
        iqsnap_ring_t o; if (iqsnap_ring_create(&o, &g2, g_err, sizeof g_err)) _exit(20);
        other = malloc(o.size); memcpy(other, o.base, o.size); g.path = p;
      }
      if (sim_create(&g_r, &g, g_err, sizeof g_err)) _exit(21);
      sim_ue_t u; sim_init(&u, 1);
      run_slots(&u, &g_r, 50, 0);
      if (k == 2) { other = malloc(g_r.size); memcpy(other, g_r.base, g_r.size); run_slots(&u, &g_r, 10, 0); }
      const uint64_t pub0 = g_r.h->pub_count;
      int fd2 = open(p, O_RDWR); if (fd2 < 0) _exit(22);
      if (ftruncate(fd2, 0)) _exit(23);
      if (k == 0 || k == 3) { if (ftruncate(fd2, (off_t)g_r.size)) _exit(24); }
      else if (pwrite(fd2, other, g_r.size, 0) != (ssize_t)g_r.size) _exit(25);
      struct rusage r0, r1; getrusage(RUSAGE_THREAD, &r0);
      sim_slot(&u, &g_r, 0);
      getrusage(RUSAGE_THREAD, &r1);
      if (iqsnap_enabled || !g_r.detached || g_r.c_ident != 1) _exit(26);
      if (iqsnap_guard_pages() != 0) _exit(27);
      if (r1.ru_minflt - r0.ru_minflt > 1) _exit(28);
      run_slots(&u, &g_r, 60, 0);
      sim_close(&g_r);
      uint64_t pc = 0; uint32_t state = 0;
      if (pread(fd2, &pc, 8, offsetof(iqsnap_hdr_t, pub_count)) != 8) _exit(29);
      if (pread(fd2, &state, 4, offsetof(iqsnap_hdr_t, state)) != 4) _exit(30);
      const uint64_t want_pc = (k == 0 || k == 3) ? 0 : ((const iqsnap_hdr_t *)(const void *)other)->pub_count;
      if (pc != want_pc) _exit(31);                    /* nothing published after the refill */
      if (state == IQSNAP_STATE_CLOSED) _exit(32);     /* close did not write into the replaced content */
      printf("    (e) %-42s -> identity trip at the next call, minflt +%ld, guard pages 0, nothing published (pub %llu->%llu), close wrote nothing\n",
             en[k], r1.ru_minflt - r0.ru_minflt, (unsigned long long)pub0, (unsigned long long)pc);
      fflush(stdout);
      _exit(0);
    }
    int st = 0; waitpid(pid, &st, 0);
    CHECK(WIFEXITED(st) && WEXITSTATUS(st) == 0, "(e) %s: %s %d", en[k], WIFEXITED(st) ? "exit" : "signal", WIFEXITED(st) ? WEXITSTATUS(st) : WTERMSIG(st));
  }
}

int main(int argc, char **argv)
{
  if (argc < 3) { fprintf(stderr, "usage: %s TMPFS_DIR EXT_DIR [only]\n", argv[0]); return 2; }
  g_dir = argv[1]; g_ext = argv[2];
  const char *only = argc > 3 ? argv[3] : "";
  setvbuf(stdout, NULL, _IOLBF, 0);
  g_buf = aligned_alloc(64, 4096 + 4u * (20u * SIM_SLOT + IQSNAP_SHIFT_PAD) * 4u + 4096);
  if (!strcmp(only, "seqlock_nt")) { t_seqlock(" (GLIBC_TUNABLES non_temporal_threshold=0x4040)"); goto done; }
#define RUN(name, call) do { if (!*only || !strcmp(only, name)) { call; } } while (0)
  RUN("create", t_create());
  RUN("publish", t_publish());
  RUN("cadence", t_cadence());
  RUN("discont", t_discont());
  RUN("requests", t_requests());
  RUN("slot19", t_slot19());
  RUN("pause", t_pause());
  RUN("seqlock", t_seqlock(""));
  RUN("create_fail", t_create_fail());
  RUN("guard", t_guard());
done:
  printf("RESULT: %d checks passed, %d failed\n", g_pass, g_fail);
  return g_fail ? 1 : 0;
}
