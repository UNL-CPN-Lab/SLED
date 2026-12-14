/* iqsnap_ring.c - IQ snapshot ring: creation, OFD-lock helper, SIGBUS guard, error names.
 * IQSNAP_SPEC_v1.0 rev 3, sections 8.2 and 8.3. Cold path only (main, before the UE threads start).
 * Pure C with POSIX/Linux calls and no OAI includes: the standalone test (ue_image/test) compiles it unchanged. */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <linux/magic.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/random.h>
#include <sys/stat.h>
#include <sys/statfs.h>
#include <sys/statvfs.h>
#include <time.h>
#include <unistd.h>
#include "iqsnap_ring.h"

#define IQSNAP_SRC_TAG "OAIQSNAP-1.0-SRC"   /* D-16: fixed source literal, not an image identity */

static const char *const iqs_err_names[] = {
  "OK", "CFG_RANGE", "SIDELINK", "PATH", "SIZE", "NO_DIR", "NOT_TMPFS", "CONTAINER_SHM", "DIR_PERMS", "DIR_LOCK",
  "NOT_REGULAR", "RING_LOCKED", "CREATE", "LOCK", "FALLOCATE", "MMAP", "MLOCK", "RENAME", "GUARD"};
_Static_assert(sizeof iqs_err_names / sizeof iqs_err_names[0] == IQS_E_GUARD + 1, "one name per IQS_E_* code");

const char *iqsnap_err_name(int code)
{
  return (code >= 0 && code <= IQS_E_GUARD) ? iqs_err_names[code] : "UNKNOWN";
}

/* ---- 8.3 SIGBUS guard (verbatim from the spec) ---- */
static uint8_t *volatile g_guard_base; static volatile size_t g_guard_size; static struct sigaction g_old_bus;
static volatile sig_atomic_t g_guard_fired, g_guard_pages;
static void iqsnap_sigbus(int sig, siginfo_t *si, void *uc)
{
  (void)sig; (void)uc;
  const int saved_errno = errno;
  const int code = si ? si->si_code : SI_USER;
  /* si_addr is meaningful only for a synchronous memory fault; for kill/tgkill/sigqueue (si_code <= 0) the same
     bytes hold the sender's pid/uid or a sender-chosen value */
  const bool sync_fault = si && (code == BUS_ADRALN || code == BUS_ADRERR || code == BUS_OBJERR || code == BUS_MCEERR_AR);
  const bool remappable = si && (code == BUS_ADRERR || code == BUS_OBJERR || code == BUS_MCEERR_AR);
  uint8_t *a = remappable ? (uint8_t *)si->si_addr : NULL, *b = g_guard_base;
  if (remappable && b && a >= b && a < b + g_guard_size) {
    uint8_t *pg = (uint8_t *)((uintptr_t)a & ~(uintptr_t)(IQSNAP_PAGE - 1));   /* ONLY the faulting page */
    if (mmap(pg, IQSNAP_PAGE, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS | MAP_FIXED, -1, 0) != MAP_FAILED) {
      __atomic_store_n(&iqsnap_enabled, false, __ATOMIC_RELAXED);
      g_guard_pages = g_guard_pages + 1;
      if (!g_guard_fired) {
        g_guard_fired = 1;
        static const char m[] = "iqsnap: SIGBUS inside the ring (file truncated?) -> iqsnap DISABLED, UE continues\n";
        ssize_t w = write(STDERR_FILENO, m, sizeof m - 1); (void)w;
      }
      errno = saved_errno;
      return;                              /* the faulting access retries against the anonymous page */
    }
  }
  sigaction(SIGBUS, &g_old_bus, NULL);   /* not ours, or remap failed: previous disposition */
  if (!sync_fault) raise(SIGBUS);        /* asynchronous (kill, sigqueue, MCEERR_AO, ...): nothing re-executes, so re-raise.
                                            SIGBUS is blocked in this handler (no SA_NODEFER): it stays pending and is
                                            delivered on return under the restored disposition. A sync fault re-raises itself. */
  errno = saved_errno;
}
int iqsnap_guard_install(uint8_t *base, size_t size)
{
  if (sysconf(_SC_PAGESIZE) != (long)IQSNAP_PAGE) return -EINVAL;
  struct sigaction sa; memset(&sa, 0, sizeof sa);
  sa.sa_sigaction = iqsnap_sigbus; sa.sa_flags = SA_SIGINFO | SA_RESTART; sigemptyset(&sa.sa_mask);
  g_guard_size = size; g_guard_base = base;
  if (sigaction(SIGBUS, &sa, &g_old_bus) < 0) { g_guard_base = NULL; return -errno; }
  return 0;
}
int iqsnap_guard_fired(void) { return g_guard_fired; }
int iqsnap_guard_pages(void) { return g_guard_pages; }
/* create-failure cleanup only (8.2 "restore the old SIGBUS action if it was installed") */
static void iqsnap_guard_uninstall(void)
{
  sigaction(SIGBUS, &g_old_bus, NULL);
  g_guard_base = NULL; g_guard_size = 0;
}

/* ---- 8.2 OFD-lock helper (verbatim) ---- */
static int iqs_ofd(int fd, int cmd, short type)   /* F_OFD_SETLK / F_OFD_GETLK on the whole file */
{
  struct flock fl = {.l_type = type, .l_whence = SEEK_SET, .l_start = 0, .l_len = 0, .l_pid = 0}; /* l_pid must be 0 for OFD */
  if (fcntl(fd, cmd, &fl) < 0) return -errno;
  return cmd == F_OFD_GETLK ? fl.l_type : 0;       /* GETLK with F_RDLCK reports only conflicting WRITE locks */
}

static void iqs_sleep_ms(long ms)
{
  struct timespec ts = {.tv_sec = ms / 1000, .tv_nsec = (ms % 1000) * 1000000L};
  while (nanosleep(&ts, &ts) < 0 && errno == EINTR) {
  }
}

static int64_t iqs_realtime_ns(void)
{
  struct timespec ts;
  clock_gettime(CLOCK_REALTIME, &ts);
  return (int64_t)ts.tv_sec * INT64_C(1000000000) + ts.tv_nsec;
}

/* Returns IQS_E_*; *r is zeroed on failure and errno holds the failing call's errno (0 if none).
   On success err may hold an informational note (stale ring replaced, mlock skipped); the caller logs it. */
int iqsnap_ring_create(iqsnap_ring_t *r, const iqsnap_geom_t *g, char *err, size_t errlen)
{
  int rc = IQS_E_OK, e = 0, dfd = -1, lfd = -1, fd = -1;
  bool tmp_made = false, guard = false, mlock_ok = false;
  uint8_t *base = MAP_FAILED;
  uint64_t cap = 0, ant_bytes = 0, stride = 0, size = 0;
  char dir[256], name[64], tmp[96], note[160] = "";
  memset(r, 0, sizeof *r);
  if (err && errlen) err[0] = 0;
#define IQS_FAIL(code, ...) do { e = errno; rc = (code); if (err && errlen) snprintf(err, errlen, __VA_ARGS__); goto out; } while (0)

  /* 1. sizes, all in 64-bit (8.2: cast before multiplying) */
  if (!g->path || g->n_ant < 1 || g->n_ant > IQSNAP_MAX_ANT || g->nparts < 1 || g->nparts > IQSNAP_MAX_SLOTS
      || g->n_entries < IQSNAP_MIN_ENTRIES || g->n_entries > IQSNAP_MAX_ENTRIES || g->slots_per_frame < 1
      || g->slots_per_frame > IQSNAP_MAX_SLOTS || g->frame_mod < 1 || g->max_slot_samples < 1) {
    errno = 0;
    IQS_FAIL(IQS_E_CFG_RANGE, "geometry out of range");
  }
  cap = (uint64_t)g->nparts * (uint64_t)g->max_slot_samples + IQSNAP_SHIFT_PAD;          /* 5.1 */
  ant_bytes = cap * 4u;
  stride = IQSNAP_ENTRY_HDR_SIZE + ((uint64_t)g->n_ant * ant_bytes + IQSNAP_PAGE - 1) / IQSNAP_PAGE * IQSNAP_PAGE;
  size = IQSNAP_ENTRIES_OFF + (uint64_t)g->n_entries * stride;
  if (cap > UINT32_MAX || size > g->max_file_bytes || size > (uint64_t)SIZE_MAX) {
    errno = 0;
    IQS_FAIL(IQS_E_SIZE, "ring %" PRIu64 " B exceeds max_ring_mb (%" PRIu64 " B)", size, g->max_file_bytes);
  }
  /* split the path on a local copy (dirname() would mutate its argument) */
  const char *slash = strrchr(g->path, '/');
  const size_t plen = strlen(g->path);
  if (g->path[0] != '/' || !slash || plen >= sizeof dir || strlen(slash + 1) < 1 || strlen(slash + 1) > 48) {
    errno = 0;
    IQS_FAIL(IQS_E_PATH, "bad path '%s'", g->path);
  }
  const size_t dlen = (size_t)(slash - g->path);
  if (dlen == 0) {
    dir[0] = '/'; dir[1] = 0;
  } else {
    memcpy(dir, g->path, dlen); dir[dlen] = 0;
  }
  snprintf(name, sizeof name, "%s", slash + 1);
  uint64_t instance_id = 0;
  if (getrandom(&instance_id, sizeof instance_id, GRND_NONBLOCK) != (ssize_t)sizeof instance_id || instance_id == 0)
    instance_id = ((uint64_t)getpid() << 32) ^ (uint64_t)iqs_realtime_ns();
  snprintf(tmp, sizeof tmp, "%s.new.%016" PRIx64, name, instance_id);

  /* 2. directory */
  dfd = open(dir, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
  if (dfd < 0) IQS_FAIL(IQS_E_NO_DIR, "open %s (bind mount missing?)", dir);

  /* 3. directory checks: host tmpfs, not the container's own /dev/shm, root-owned, no group/world write */
  struct statfs sfs;
  if (fstatfs(dfd, &sfs) < 0) IQS_FAIL(IQS_E_NOT_TMPFS, "fstatfs %s", dir);
  if ((unsigned long)sfs.f_type != (unsigned long)TMPFS_MAGIC) {
    errno = 0;
    IQS_FAIL(IQS_E_NOT_TMPFS, "%s is not tmpfs (f_type 0x%lx)", dir, (unsigned long)sfs.f_type);
  }
  struct stat dst, shm;
  if (fstat(dfd, &dst) < 0) IQS_FAIL(IQS_E_DIR_PERMS, "fstat %s", dir);
  if (stat("/dev/shm", &shm) == 0 && shm.st_dev == dst.st_dev) {
    errno = 0;
    IQS_FAIL(IQS_E_CONTAINER_SHM, "%s is on the container's own /dev/shm", dir);
  }
  if (dst.st_uid != 0 || (dst.st_mode & (S_IWGRP | S_IWOTH))) {
    errno = 0;
    IQS_FAIL(IQS_E_DIR_PERMS, "%s owner uid %u mode %04o (need uid 0, no group/world write)", dir, (unsigned)dst.st_uid,
             (unsigned)(dst.st_mode & 07777));
  }

  /* 4. per-directory creation lock: root 0600 regular file, OFD write lock, at most 2 s */
  lfd = openat(dfd, ".iqsnap.lock", O_RDWR | O_CREAT | O_NOFOLLOW | O_CLOEXEC, 0600);
  if (lfd < 0) IQS_FAIL(IQS_E_DIR_PERMS, "open %s/.iqsnap.lock", dir);
  struct stat lst;
  if (fstat(lfd, &lst) < 0) IQS_FAIL(IQS_E_DIR_PERMS, "fstat .iqsnap.lock");
  if (!S_ISREG(lst.st_mode) || lst.st_uid != 0 || (lst.st_mode & 077) != 0) {
    errno = 0;
    IQS_FAIL(IQS_E_DIR_PERMS, ".iqsnap.lock uid %u mode %04o (need a root 0600 regular file)", (unsigned)lst.st_uid,
             (unsigned)(lst.st_mode & 07777));
  }
  {
    int lr = -EAGAIN;
    for (int i = 0; i <= 200; i++) {               /* every 10 ms, up to 2 s */
      lr = iqs_ofd(lfd, F_OFD_SETLK, F_WRLCK);
      if (lr == 0 || (lr != -EAGAIN && lr != -EACCES)) break;
      if (i < 200) iqs_sleep_ms(10);
    }
    if (lr != 0) { errno = -lr; IQS_FAIL(IQS_E_DIR_LOCK, "creation lock %s/.iqsnap.lock busy for 2 s", dir); }
  }

  /* 5. old-ring probe under the creation lock: F_OFD_GETLK only, never steal a live ring */
  {
    const int ofd = openat(dfd, name, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC);
    if (ofd < 0) {
      if (errno != ENOENT) IQS_FAIL(IQS_E_NOT_REGULAR, "open existing %s/%s", dir, name);
    } else {
      struct stat ost;
      if (fstat(ofd, &ost) < 0) {
        const int oe = errno;
        close(ofd);
        errno = oe;
        IQS_FAIL(IQS_E_NOT_REGULAR, "fstat existing %s/%s", dir, name);
      }
      if (!S_ISREG(ost.st_mode)) {
        close(ofd);
        errno = 0;
        IQS_FAIL(IQS_E_NOT_REGULAR, "%s/%s exists and is not a regular file", dir, name);
      }
      int lk = -EAGAIN;
      for (int i = 0; i < 3; i++) {
        lk = iqs_ofd(ofd, F_OFD_GETLK, F_RDLCK);
        if (lk == F_UNLCK) break;
        if (i < 2) iqs_sleep_ms(10);
      }
      if (lk != F_UNLCK) {
        close(ofd);
        errno = lk < 0 ? -lk : 0;
        IQS_FAIL(IQS_E_RING_LOCKED, "%s/%s is write-locked by a live writer", dir, name);
      }
      uint8_t old[256];
      if (pread(ofd, old, sizeof old, 0) == (ssize_t)sizeof old) {
        uint64_t om, oi;                               /* informational only: the old ring is never parsed further */
        memcpy(&om, old + offsetof(iqsnap_hdr_t, magic), sizeof om);
        memcpy(&oi, old + offsetof(iqsnap_hdr_t, instance_id), sizeof oi);
        snprintf(note, sizeof note, "replacing stale ring %s (instance %016" PRIx64 ", magic %s)", name, oi,
                 om == IQSNAP_MAGIC_U64 ? "ok" : "bad");
      } else {
        snprintf(note, sizeof note, "replacing stale ring %s (short or empty)", name);
      }
      close(ofd);
    }
  }

  /* 6. new inode: unique O_EXCL temp name, OFD write lock while still 0600 and unpublished, then gid and mode */
  fd = openat(dfd, tmp, O_RDWR | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600);
  if (fd < 0) IQS_FAIL(IQS_E_CREATE, "create %s/%s", dir, tmp);
  tmp_made = true;
  {
    const int lr = iqs_ofd(fd, F_OFD_SETLK, F_WRLCK);
    if (lr != 0) { errno = -lr; IQS_FAIL(IQS_E_LOCK, "OFD write lock on %s", tmp); }
  }
  if (g->file_gid >= 0 && fchown(fd, (uid_t)-1, (gid_t)g->file_gid) < 0) IQS_FAIL(IQS_E_CREATE, "fchown gid %d", g->file_gid);
  if (fchmod(fd, (mode_t)g->file_mode) < 0) IQS_FAIL(IQS_E_CREATE, "fchmod %04o", g->file_mode);

  /* 7. reserve the pages with the real fallocate(2) (posix_fallocate's fallback would write zeros) */
  if (fallocate(fd, 0, 0, (off_t)size) < 0) {
    const int fe = errno;
    struct statvfs sv;
    unsigned long long avail = 0;
    if (fstatvfs(fd, &sv) == 0) avail = (unsigned long long)sv.f_bavail * sv.f_frsize;
    errno = fe;
    IQS_FAIL(IQS_E_FALLOCATE, "fallocate %" PRIu64 " B (free %llu B)", size, avail);
  }
  {
    struct stat fst;
    if (fstat(fd, &fst) < 0 || (uint64_t)fst.st_size != size) {
      if (errno == 0) errno = EIO;
      IQS_FAIL(IQS_E_FALLOCATE, "size after fallocate is not %" PRIu64, size);
    }
  }

  /* 8. map, prefault, lock */
  base = mmap(NULL, (size_t)size, PROT_READ | PROT_WRITE, MAP_SHARED | MAP_POPULATE, fd, 0);
  if (base == MAP_FAILED) IQS_FAIL(IQS_E_MMAP, "mmap %" PRIu64 " B", size);
  (void)madvise(base, (size_t)size, MADV_NOHUGEPAGE);
  memset(base, 0, (size_t)size);                     /* write-touch every page */
  if (mlock(base, (size_t)size) == 0) {
    mlock_ok = true;
  } else if (g->require_mlock) {
    IQS_FAIL(IQS_E_MLOCK, "mlock %" PRIu64 " B (IPC_LOCK / memlock ulimit?)", size);
  } else {
    const int me = errno;
    const size_t nl = strlen(note);
    snprintf(note + nl, sizeof note - nl, "%smlock failed errno=%d, ring NOT locked (require_mlock=0)", nl ? "; " : "", me);
  }

  /* 9. header: every static field, magic last (step 11) */
  {
    iqsnap_hdr_t hd;
    memset(&hd, 0, sizeof hd);
    hd.ver_major = IQSNAP_VER_MAJOR; hd.ver_minor = IQSNAP_VER_MINOR; hd.endian_tag = IQSNAP_ENDIAN_TAG;
    hd.abi_sig = iqsnap_fnv1a(IQSNAP_LAYOUT_STR); hd.hdr_size = IQSNAP_HDR_SIZE; hd.ctl_off = IQSNAP_CTL_OFF;
    hd.entries_off = IQSNAP_ENTRIES_OFF; hd.entry_hdr_size = IQSNAP_ENTRY_HDR_SIZE; hd.slot_desc_size = IQSNAP_SLOT_DESC_SIZE;
    hd.n_entries = g->n_entries; hd.n_ant = g->n_ant; hd.entry_stride = stride; hd.file_size = size;
    hd.cap_samples = (uint32_t)cap; hd.slots_per_entry = g->nparts; hd.sample_fmt = IQSNAP_FMT_CI16_LE;
    hd.max_slot_samples = g->max_slot_samples; hd.slots_per_frame = g->slots_per_frame;
    hd.slots_per_subframe = g->slots_per_subframe; hd.samples_per_subframe = g->samples_per_subframe;
    hd.samples_per_frame = g->samples_per_frame; hd.sample_rate_hz = g->sample_rate_hz;
    hd.numerology = g->numerology; hd.threequarter_fs = g->threequarter_fs; hd.ofdm_symbol_size = g->ofdm_symbol_size;
    hd.nb_prefix_samples0 = g->nb_prefix_samples0; hd.nb_prefix_samples = g->nb_prefix_samples;
    hd.first_sym_samp = g->first_sym_samp; hd.n_rb_dl = g->n_rb_dl; hd.first_carrier_offset = g->first_carrier_offset;
    hd.ssb_start_subcarrier = g->ssb_start_subcarrier; hd.nb_antennas_rx = g->nb_antennas_rx;
    hd.period_ms = g->period_ms; hd.dur_ms = g->dur_ms; hd.start_slot = g->start_slot; hd.req_min_gap_ms = g->req_min_gap_ms;
    hd.frame_mod = (uint16_t)g->frame_mod; hd.frame_rem = (uint16_t)g->frame_rem;
    hd.static_flags = (mlock_ok ? IQSNAP_SFL_MLOCK_OK : 0u) | (g->sigbus_guard ? IQSNAP_SFL_SIGBUS_GUARD : 0u)
                      | (g->cont_fo_comp ? IQSNAP_SFL_CONT_FO_COMP : 0u);
    hd.instance_id = instance_id; hd.created_realtime_ns = iqs_realtime_ns(); hd.writer_pid = (int32_t)getpid();
    hd.ue_mod_id = g->ue_mod_id;
    snprintf(hd.src_tag, sizeof hd.src_tag, "%s", IQSNAP_SRC_TAG);
    hd.minor_features = IQSNAP_FEATURES_1_0;
    hd.file_gid = g->file_gid; hd.file_mode = g->file_mode; hd.pause_lease_ms = g->pause_lease_ms;
    snprintf(hd.image, sizeof hd.image, "%s", g->image[0] ? g->image : "unset");
    snprintf(hd.provenance, sizeof hd.provenance, "%s", g->provenance);
    hd.state = IQSNAP_STATE_RUNNING;
    hd.magic = 0;
    memcpy(base, &hd, sizeof hd);
  }
  /* ring constants (8.2, verbatim casts) */
  r->period_ticks   = (int64_t)g->period_ms      * (int64_t)g->samples_per_subframe;  /* up to 3.6e6*46080 = 1.66e11 */
  r->req_gap_ticks  = (int64_t)g->req_min_gap_ms * (int64_t)g->samples_per_subframe;  /* up to 2.76e9 > INT32_MAX */
  r->tol_ticks      = (int64_t)g->frame_mod      * (int64_t)g->samples_per_frame / 2; /* 460,800 by default */
  r->pause_lease_ns = (int64_t)g->pause_lease_ms * INT64_C(1000000);
  r->base = base; r->size = (size_t)size; r->fd = fd;
  r->ctl = (const iqsnap_ctl_t *)(const void *)(base + IQSNAP_CTL_OFF); r->entries = base + IQSNAP_ENTRIES_OFF;
  r->stride = stride; r->ant_bytes = ant_bytes; r->instance_id = instance_id;  /* private copy for the identity check */
  r->n = g->n_entries; r->n_ant = g->n_ant; r->nparts = g->nparts; r->spf = g->slots_per_frame; r->start_slot = g->start_slot;
  r->frame_mod = g->frame_mod; r->frame_rem = g->frame_rem; r->cap_samples = (uint32_t)cap;
  memcpy(r->slot_len, g->slot_len, sizeof r->slot_len);
  r->hb_seq = 0;                                       /* matches the zeroed page */

  /* 10. truncation guard */
  if (g->sigbus_guard) {
    const int gr = iqsnap_guard_install(base, (size_t)size);
    if (gr != 0) { errno = -gr; IQS_FAIL(IQS_E_GUARD, "sigaction(SIGBUS)"); }
    guard = true;
  }
  /* 11. magic last, with release */
  __atomic_store_n(&((iqsnap_hdr_t *)(void *)base)->magic, IQSNAP_MAGIC_U64, __ATOMIC_RELEASE);
  /* 12. publish the inode, release the creation lock; keep fd (it carries the OFD write lock) for the process life */
  if (renameat(dfd, tmp, dfd, name) < 0) IQS_FAIL(IQS_E_RENAME, "rename %s -> %s", tmp, name);
  tmp_made = false;
  close(lfd); lfd = -1;
  close(dfd); dfd = -1;
  __atomic_store_n(&r->h, (iqsnap_hdr_t *)(void *)base, __ATOMIC_RELEASE);  /* last: mark_exit loads it with acquire */
  if (err && errlen && note[0]) snprintf(err, errlen, "%s", note);
  errno = 0;
  return IQS_E_OK;

out:
  if (guard) iqsnap_guard_uninstall();
  if (base != MAP_FAILED) munmap(base, (size_t)size);
  if (fd >= 0) close(fd);
  if (tmp_made && dfd >= 0) unlinkat(dfd, tmp, 0);    /* only our own unique temp name */
  if (lfd >= 0) close(lfd);
  if (dfd >= 0) close(dfd);
  memset(r, 0, sizeof *r);
  errno = e;
  return rc;
#undef IQS_FAIL
}
