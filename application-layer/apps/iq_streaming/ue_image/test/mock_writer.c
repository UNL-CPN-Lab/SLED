/* mock_writer.c - produces a REAL iqsnap ring (byte-exact: the unmodified iqsnap_ring_create + real-time functions of
 * src/executables, driven by the synthetic UE of iqs_sim.h) for testing the Python reader
 * (app_layer/iq_slice/iqsnap_layout.py, client/iq_sender.py, tools/iq_status.py).
 *
 * The ring's directory must be a root-owned tmpfs that is not /dev/shm, exactly as on the UE. As a normal user run it
 * through run_in_ns.sh, which provides a private user+mount namespace with such a tmpfs (uid 0 inside), e.g.
 *   test/run_in_ns.sh sh -c 'mock_writer --dir "$IQSNAP_TEST_DIR/ue" --captures 20 --snapshot /tmp/x/ring.bin'
 *   test/run_in_ns.sh sh -c 'mock_writer --dir "$IQSNAP_TEST_DIR/ue" --realtime --seconds 30 & sleep 1; python3 reader.py "$IQSNAP_TEST_DIR/ue/iqsnap.ring"; wait'
 *
 * Options (defaults = the spec 9 deployment defaults):
 *   --dir D            ring directory (required)            --name N        ring basename (iqsnap.ring)
 *   --entries N  (8)   --dur-ms N (1)   --start-slot N (0)  --frame-mod N (2)  --frame-rem N (0)
 *   --period-ms N (1000; 0 = requests only)   --req-gap-ms N (100)   --n-ant N (1)   --lease-ms N (5000)
 *   --guard            install the SIGBUS guard (off by default in the mock)
 *   --captures K       synthetic time: run slots until K entries are published (default 12 if no --seconds)
 *   --slots S          synthetic time: run exactly S slots
 *   --realtime         pace slots at 0.5 ms of wall time (a live writer: heartbeat, requests and pause work)
 *   --seconds T        with --realtime: run for T seconds; without: T seconds of synthetic slots
 *   --shift S          iq_shift applied at every slot 19 (default 0)
 *   --resync-at S      inject a resync (first_after_sync) at slot count S (repeatable up to 8)
 *   --leave-odd        after the run, open one more capture and stop mid-way (the entry stays odd; needs dur >= 1)
 *   --exit-state X     running (default: just exit) | closed (abort-publish + CLOSED, as iqsnap_close) | exiting | asserted
 *   --hold T           after the run, keep the process (and its OFD write lock) alive T seconds without slots (UP_NO_SYNC)
 *   --snapshot OUT     copy the final ring bytes to OUT (a regular file anywhere; for offline parser tests)
 * Prints one JSON line on stdout: path, instance_id (hex string), pub_count, file_size, entry_stride, cap_samples,
 * payload formula. Payload: word of antenna a at device tick t = ((uint32)t * 2654435761) ^ (a * 0x9E3779B9), ci16_le. */
#include "iqs_sim.h"
#include <errno.h>
#include <fcntl.h>
#include <getopt.h>
#include <inttypes.h>
#include <sys/stat.h>
#include <unistd.h>

static void sleep_until(struct timespec *t, long add_ns)
{
  t->tv_nsec += add_ns;
  while (t->tv_nsec >= 1000000000L) { t->tv_nsec -= 1000000000L; t->tv_sec++; }
  while (clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, t, NULL) == EINTR) {
  }
}

int main(int argc, char **argv)
{
  const char *dir = NULL, *name = "iqsnap.ring", *snapshot = NULL, *exit_state = "running";
  uint32_t entries = 8, dur = 1, start = 0, fmod = 2, frem = 0, period = 1000, gap = 100, n_ant = 1, lease = 5000;
  int guard = 0, realtime = 0, leave_odd = 0, n_resync = 0;
  int64_t captures = -1, slots = -1, resync_at[8];
  double seconds = -1, hold = 0;
  int32_t shift = 0;
  static const struct option lo[] = {
      {"dir", 1, 0, 'd'}, {"name", 1, 0, 'n'}, {"entries", 1, 0, 'e'}, {"dur-ms", 1, 0, 'u'}, {"start-slot", 1, 0, 's'},
      {"frame-mod", 1, 0, 'm'}, {"frame-rem", 1, 0, 'r'}, {"period-ms", 1, 0, 'p'}, {"req-gap-ms", 1, 0, 'g'},
      {"n-ant", 1, 0, 'a'}, {"lease-ms", 1, 0, 'l'}, {"guard", 0, 0, 'G'}, {"captures", 1, 0, 'c'}, {"slots", 1, 0, 'S'},
      {"realtime", 0, 0, 'R'}, {"seconds", 1, 0, 'T'}, {"shift", 1, 0, 'x'}, {"resync-at", 1, 0, 'y'},
      {"leave-odd", 0, 0, 'o'}, {"exit-state", 1, 0, 'E'}, {"hold", 1, 0, 'H'}, {"snapshot", 1, 0, 'O'}, {0, 0, 0, 0}};
  int c;
  while ((c = getopt_long(argc, argv, "", lo, NULL)) != -1) {
    switch (c) {
      case 'd': dir = optarg; break;
      case 'n': name = optarg; break;
      case 'e': entries = (uint32_t)strtoul(optarg, 0, 0); break;
      case 'u': dur = (uint32_t)strtoul(optarg, 0, 0); break;
      case 's': start = (uint32_t)strtoul(optarg, 0, 0); break;
      case 'm': fmod = (uint32_t)strtoul(optarg, 0, 0); break;
      case 'r': frem = (uint32_t)strtoul(optarg, 0, 0); break;
      case 'p': period = (uint32_t)strtoul(optarg, 0, 0); break;
      case 'g': gap = (uint32_t)strtoul(optarg, 0, 0); break;
      case 'a': n_ant = (uint32_t)strtoul(optarg, 0, 0); break;
      case 'l': lease = (uint32_t)strtoul(optarg, 0, 0); break;
      case 'G': guard = 1; break;
      case 'c': captures = strtoll(optarg, 0, 0); break;
      case 'S': slots = strtoll(optarg, 0, 0); break;
      case 'R': realtime = 1; break;
      case 'T': seconds = strtod(optarg, 0); break;
      case 'x': shift = (int32_t)strtol(optarg, 0, 0); break;
      case 'y': if (n_resync < 8) resync_at[n_resync++] = strtoll(optarg, 0, 0); break;
      case 'o': leave_odd = 1; break;
      case 'E': exit_state = optarg; break;
      case 'H': hold = strtod(optarg, 0); break;
      case 'O': snapshot = optarg; break;
      default: fprintf(stderr, "mock_writer: bad option (see the header of mock_writer.c)\n"); return 2;
    }
  }
  if (!dir) { fprintf(stderr, "mock_writer: --dir is required\n"); return 2; }
  if (captures < 0 && slots < 0 && seconds < 0) captures = 12;
  /* the same validation as iqsnap_init step 3, for the knobs the mock exposes */
  if (dur < 1 || dur > 10 || start + dur * SIM_SPSF > SIM_SPF || !(fmod && (fmod & (fmod - 1)) == 0 && fmod <= 64) || frem >= fmod
      || (period && (period < 10 * fmod || period % (10 * fmod))) || gap < 10 * fmod || entries < 2 || entries > 64 || n_ant < 1 || n_ant > 4
      || lease < 1000) {
    fprintf(stderr, "mock_writer: knob out of range (same rules as iqsnap_init)\n");
    return 2;
  }
  char path[512];
  snprintf(path, sizeof path, "%s/%s", dir, name);
  iqsnap_geom_t g; sim_geom(&g, path);
  sim_set_dur(&g, dur); g.n_entries = entries; g.start_slot = start; g.frame_mod = fmod; g.frame_rem = frem; g.period_ms = period;
  g.req_min_gap_ms = gap; g.n_ant = n_ant; g.nb_antennas_rx = n_ant; g.pause_lease_ms = lease; g.sigbus_guard = guard;
  g.max_file_bytes = (uint64_t)1024 << 20;
  snprintf(g.image, sizeof g.image, "%s", "mock_writer");
  snprintf(g.provenance, sizeof g.provenance, "%s", "mock_writer;UL_OWNER_OCCUPANCY=unset;DL_PDU_GUARD=unset");
  static iqsnap_ring_t r;
  char err[256];
  const int rc = sim_create(&r, &g, err, sizeof err);
  if (rc != IQS_E_OK) { fprintf(stderr, "mock_writer: DISABLED reason=%s detail=\"%s\" errno=%d\n", iqsnap_err_name(rc), err, errno); return 3; }
  if (err[0]) fprintf(stderr, "mock_writer: %s\n", err);
  sim_ue_t u; sim_init(&u, n_ant); u.realtime = realtime;
  struct timespec tnext; clock_gettime(CLOCK_MONOTONIC, &tnext);
  const int64_t max_slots = slots >= 0 ? slots : (seconds >= 0 ? (int64_t)(seconds * 2000.0) : INT64_MAX);
  for (int64_t i = 0; i < max_slots; i++) {
    if (captures >= 0 && (int64_t)r.h->pub_count >= captures) break;
    for (int k = 0; k < n_resync; k++) if (resync_at[k] == i) { u.first_after_sync = 1; u.tick += 4 * SIM_SPFRM; u.abs_slot += 777; }
    sim_slot(&u, &r, shift);
    if (realtime) sleep_until(&tnext, 500000);
  }
  if (leave_odd) {
    for (int k = 0; !r.active && iqsnap_enabled && k < 200000; k++) { sim_slot(&u, &r, shift); if (realtime) sleep_until(&tnext, 500000); }
  }
  if (!strcmp(exit_state, "closed")) {                 /* as iqsnap_close after the joins */
    if (r.active) {
      struct timespec ts; clock_gettime(CLOCK_REALTIME, &ts);
      iqs_publish(&r, IQSNAP_ENTRY_ABORTED_SHUTDOWN, (int64_t)ts.tv_sec * 1000000000LL + ts.tv_nsec);
    }
    __atomic_store_n(&r.h->state, (uint32_t)IQSNAP_STATE_CLOSED, __ATOMIC_RELEASE);
  } else if (!strcmp(exit_state, "exiting") || !strcmp(exit_state, "asserted")) {   /* as iqsnap_mark_exit */
    __atomic_store_n(&r.h->state, (uint32_t)(exit_state[0] == 'a' ? IQSNAP_STATE_ASSERTED : IQSNAP_STATE_EXITING), __ATOMIC_RELEASE);
  }
  if (snapshot) {
    const int fd = open(snapshot, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0644);
    if (fd < 0 || write(fd, r.base, r.size) != (ssize_t)r.size) { perror("mock_writer: snapshot"); return 4; }
    close(fd);
  }
  printf("{\"path\": \"%s\", \"instance_id\": \"%016" PRIx64 "\", \"pub_count\": %" PRIu64 ", \"file_size\": %zu, \"entry_stride\": %" PRIu64
         ", \"cap_samples\": %u, \"n_entries\": %u, \"n_ant\": %u, \"odd_entry\": %s, \"state\": \"%s\", \"snapshot\": %s%s%s, "
         "\"payload\": \"word(a,t) = ((uint32)t * 2654435761) ^ (a * 0x9E3779B9); I = low16, Q = high16; sample i of an entry has t = t0_ticks + i\"}\n",
         path, r.instance_id, r.h->pub_count, r.size, r.stride, r.cap_samples, r.n, r.n_ant, r.active ? "true" : "false", exit_state,
         snapshot ? "\"" : "", snapshot ? snapshot : "null", snapshot ? "\"" : "");
  fflush(stdout);
  if (hold > 0) { struct timespec h = {(time_t)hold, (long)((hold - (time_t)hold) * 1e9)}; nanosleep(&h, NULL); }
  sim_free(&u);
  return 0;                                            /* exit releases the mapping and the OFD write lock (no unlink) */
}
