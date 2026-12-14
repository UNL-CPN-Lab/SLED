/* nr-ue-iqsnap.c - OAI glue for the iqsnap IQ snapshot ring (IQSNAP_SPEC_v1.0 rev 3).
 * Real-time part (iqsnap_on_slot, mark_exit, close): section 7.3, verbatim.
 * iqsnap_init: written from section 8.1 (knobs, validation, geometry, create, go live). */
#define _GNU_SOURCE
#include <errno.h>
#include <inttypes.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>                          /* getenv, init only */
#include <string.h>
#include <time.h>
#include <unistd.h>
#include "PHY/defs_nr_common.h"
#include "PHY/defs_nr_UE.h"                  /* also includes impl_defs_nr.h (defs_nr_UE.h:87) */
#include "radio/COMMON/common_lib.h"
#include "common/config/config_userapi.h"
#include "common/config/config_paramdesc.h"
#include "common/utils/LOG/log.h"
#include "common/utils/utils.h"
#include "common/platform_types.h"          /* c16_t */
#include "executables/nr-ue-iqsnap.h"
#include "executables/iqsnap_ring.h"
/* get_nrUE_params() is NOT used: it is declared only in nr-uesoftmodem.h:122. ue->cont_fo_comp is read instead (F18). */
_Static_assert(NR_DOWNLINK_SLOT == IQSNAP_SLOT_DL && NR_UPLINK_SLOT == IQSNAP_SLOT_UL && NR_MIXED_SLOT == IQSNAP_SLOT_MIX,
               "rx_slot_type codes (impl_defs_nr.h:87-89)");
extern openair0_config_t openair0_cfg[MAX_CARDS];  /* nr-ue-ru.c:105 (local-extern precedent: nr-ue.c:814) */
extern openair0_device_t openair0_dev[MAX_CARDS];  /* nr-ue-ru.c:106 */
bool iqsnap_enabled = false;
static iqsnap_ring_t g_ring;
static const PHY_VARS_NR_UE *g_ue;
static const char iqsnap_src_tag[] __attribute__((used)) = "OAIQSNAP-1.0-SRC";

__attribute__((always_inline)) static inline int32_t rxshift_of(dev_type_t t)   /* always_inline: no local call on the RT path */
{
  switch (t) {
    case USRP_B200_DEV: return 4;
    case USRP_X300_DEV: case USRP_N300_DEV: case USRP_X400_DEV: return 2;
    case RFSIMULATOR: return 0;
    default: return -1;
  }
}
/* per-entry RF metadata: plain aligned loads (benign races with sync/AGC/FAPI writers), no calls */
__attribute__((always_inline)) static inline void iqs_fill_rf(iqsnap_entry_hdr_t *e, const PHY_VARS_NR_UE *ue, int card,
                                                               const openair0_device_t *dv)
{
  const openair0_config_t *c = &openair0_cfg[card];
  e->dev_type = (uint32_t)dv->type; e->rxshift = rxshift_of(dv->type); e->first_ts = dv->firstTS; e->card = (uint32_t)card;
  e->sample_rate_hz = c->sample_rate; e->dl_carrier_hz = (double)ue->frame_parms.dl_CarrierFreq;
  e->rx_center_hz = c->rx_freq[0]; e->tune_offset_hz = c->tune_offset;
  e->rx_gain_requested_db = c->rx_gain[0]; e->rx_gain_offset_db = c->rx_gain_offset[0];
  e->rx_gain_applied_db = c->rx_gain[0] - c->rx_gain_offset[0];   /* nr-ue-ru.c:430; an init clamp (usrp_lib.cpp:1378-1383) is invisible */
  e->cont_fo_hz = ue->freq_offset; e->dl_doppler_hz = ue->dl_Doppler_shift;
  e->sync_cfo_hz = ue->common_vars.freq_offset; e->rx_total_gain_db = ue->rx_total_gain_dB; e->nid_cell = ue->frame_parms.Nid_cell;
}
void iqsnap_on_slot(PHY_VARS_NR_UE *ue, const iqsnap_slot_in_t *in)
{
  if (ue != g_ue) return;                                      /* single writer: PHY_vars_UE_g[0][0] */
  iqsnap_ring_t *r = &g_ring;
  if (!iqs_still_ours(r)) return;                              /* D-13 identity check: first ring access of every call */
  const int64_t wall_ns = (int64_t)in->now->tv_sec * 1000000000LL + in->now->tv_nsec;
  const int card = ue->rf_map.card;                            /* per call: nr-ue-ru.c:398 can reassign */
  if ((uint32_t)in->slot >= r->spf || (unsigned)card >= MAX_CARDS
      || (int32_t)r->slot_len[in->slot] - in->iq_shift <= 0) { iqs_geom_skip(r, wall_ns); return; }
  const openair0_device_t *dv = &openair0_dev[card];
  const int64_t ticks = in->rx_timestamp - in->first_sym_samp; /* device tick of slot sample 0 */
  const uint32_t len = (uint32_t)((int32_t)r->slot_len[in->slot] - in->iq_shift);
  const bool cfg = ue->received_config_request;
  const int act = iqs_tick(r, in, ticks, wall_ns, len, dv->firstTS, cfg);
  if (act == IQS_ACT_NONE) return;
  if (act == IQS_ACT_OPENED) iqs_fill_rf(r->e, ue, card, dv);
  const void *src[IQSNAP_MAX_ANT];
  for (uint32_t a = 0; a < r->n_ant; a++)
    src[a] = (const c16_t *)in->rxp[a] - in->first_sym_samp;  /* == &rxdata[a][get_samples_slot_timestamp(fp, slot)] */
  iqs_copy(r, in, ticks, wall_ns, len, src, cfg);
}
void iqsnap_mark_exit(int assert_exit)                          /* exit_function after :139; may run on any thread */
{
  iqsnap_hdr_t *h = __atomic_load_n(&g_ring.h, __ATOMIC_ACQUIRE);
  if (h && __atomic_load_n(&iqsnap_enabled, __ATOMIC_RELAXED) && !__atomic_load_n(&g_ring.detached, __ATOMIC_RELAXED)
      && IQ_LD(&h->instance_id) == g_ring.instance_id)       /* never write into a disabled or replaced ring */
    __atomic_store_n(&h->state, (uint32_t)(assert_exit ? IQSNAP_STATE_ASSERTED : IQSNAP_STATE_EXITING), __ATOMIC_RELEASE);
}
void iqsnap_close(void)                                         /* main, after the joins (:494) */
{
  iqsnap_ring_t *r = &g_ring;
  if (!r->h) return;
  /* UE_thread is joined: nothing else writes r. Touch the ring only if iqsnap is still enabled and page 0 is still ours. */
  const bool ours = !r->detached && __atomic_load_n(&iqsnap_enabled, __ATOMIC_RELAXED) && iqs_still_ours(r);
  if (ours) {
    struct timespec ts; clock_gettime(CLOCK_REALTIME, &ts);
    if (r->active) iqs_publish(r, IQSNAP_ENTRY_ABORTED_SHUTDOWN, (int64_t)ts.tv_sec * 1000000000LL + ts.tv_nsec);
    __atomic_store_n(&r->h->state, (uint32_t)IQSNAP_STATE_CLOSED, __ATOMIC_RELEASE);
  }
  __atomic_store_n(&iqsnap_enabled, false, __ATOMIC_RELAXED);
  LOG_I(PHY, "iqsnap: closed published=%" PRIu64 " ok=%" PRIu64 " aborted=%" PRIu64 " discont=%" PRIu64
        " deferred=%" PRIu64 " served=%" PRIu64 " copy_tsc_max=%" PRIu64 " guard_fired=%d guard_pages=%d detached=%d ident_trips=%" PRIu64 "\n",
        r->next_n, r->c_ok, r->c_aborted, r->c_disc, r->c_defer, r->served, r->tsc_max, iqsnap_guard_fired(), iqsnap_guard_pages(),
        (int)r->detached, r->c_ident);
  /* no munmap, no close, no unlink: process exit releases the mapping and the OFD write lock */
}

/* ---- 8.1 iqsnap_init: main, between nr-uesoftmodem.c:437 and :439. Never AssertFatals; any failure disables iqsnap. ---- */
#define IQSNAP_DEFAULT_PATH "/iqsnap/iqsnap.ring"
/* help strings must not contain a percent sign (9) */
#define IQS_HLP_ENABLE   "iqsnap: 1 = create the IQ snapshot ring and capture (default 0 = off)\n"
#define IQS_HLP_PATH     "iqsnap: ring file; its directory must be a host tmpfs bind mount (default /iqsnap/iqsnap.ring)\n"
#define IQS_HLP_PERIOD   "iqsnap: periodic capture period in ms, multiple of 10*frame_mod; 0 = requests only (default 1000)\n"
#define IQS_HLP_DUR      "iqsnap: snapshot length in ms, 1..10 (default 1)\n"
#define IQS_HLP_START    "iqsnap: first slot of every snapshot; the window may not cross the frame boundary (default 0)\n"
#define IQS_HLP_FMOD     "iqsnap: start only when frame mod frame_mod == frame_rem; 1,2,4..64 (default 2)\n"
#define IQS_HLP_FREM     "iqsnap: see frame_mod; 0 selects SSB frames (default 0)\n"
#define IQS_HLP_ENTRIES  "iqsnap: ring depth in captures, 2..64 (default 8)\n"
#define IQS_HLP_NANT     "iqsnap: antennas copied, clamped to 1..min(4,nb_rx) (default 1)\n"
#define IQS_HLP_REQGAP   "iqsnap: minimum spacing of request-started captures in ms (default 100)\n"
#define IQS_HLP_LEASE    "iqsnap: host pause honoured only while its heartbeat is at most this old, ms (default 5000)\n"
#define IQS_HLP_MLOCK    "iqsnap: 1 = disable iqsnap if the ring cannot be mlocked (default 1)\n"
#define IQS_HLP_GUARD    "iqsnap: 1 = a truncated ring disables iqsnap instead of killing the UE (default 1)\n"
#define IQS_HLP_MODE     "iqsnap: ring file mode 0600/0644, or 0640/0660/0664 with file_gid; decimal in config files (default 0644)\n"
#define IQS_HLP_GID      "iqsnap: numeric host gid to fchown the ring to, -1 = none (default -1)\n"
#define IQS_HLP_MAXMB    "iqsnap: ring size cap in MiB, 1..1024 (default 64)\n"

static void iqs_disabled(const char *reason, const char *detail, int e)
{
  LOG_E(PHY, "iqsnap: DISABLED reason=%s detail=\"%s\" errno=%d (%s) -- UE continues without IQ snapshots\n", reason,
        detail ? detail : "", e, e ? strerror(e) : "none");
}

static void iqs_printable(char *dst, size_t n, const char *src)   /* truncate to fit; non-printable bytes become '?' */
{
  snprintf(dst, n, "%s", src ? src : "");
  for (char *c = dst; *c; c++)
    if (*c < 0x20 || *c > 0x7e) *c = '?';
}

void iqsnap_init(PHY_VARS_NR_UE *ue)
{
  /* step 1: read the knobs, always (F36). Int locals carry the documented defaults; path starts NULL (never a literal). */
  int enable = 0, period_ms = 1000, dur_ms = 1, start_slot = 0, frame_mod = 2, frame_rem = 0, ring_entries = 8, n_ant = 1,
      req_min_gap_ms = 100, pause_lease_ms = 5000, require_mlock = 1, sigbus_guard = 1, file_mode = 0644, file_gid = -1,
      max_ring_mb = 64;
  char *path = NULL;
  paramdef_t p[] = {
      INTPARAM("enable", IQS_HLP_ENABLE, PARAMFLAG_BOOL, &enable, 0),
      STRINGPARAM("path", IQS_HLP_PATH, 0, &path, IQSNAP_DEFAULT_PATH),
      INTPARAM("period_ms", IQS_HLP_PERIOD, 0, &period_ms, 1000),
      INTPARAM("dur_ms", IQS_HLP_DUR, 0, &dur_ms, 1),
      INTPARAM("start_slot", IQS_HLP_START, 0, &start_slot, 0),
      INTPARAM("frame_mod", IQS_HLP_FMOD, 0, &frame_mod, 2),
      INTPARAM("frame_rem", IQS_HLP_FREM, 0, &frame_rem, 0),
      INTPARAM("ring_entries", IQS_HLP_ENTRIES, 0, &ring_entries, 8),
      INTPARAM("n_ant", IQS_HLP_NANT, 0, &n_ant, 1),
      INTPARAM("req_min_gap_ms", IQS_HLP_REQGAP, 0, &req_min_gap_ms, 100),
      INTPARAM("pause_lease_ms", IQS_HLP_LEASE, 0, &pause_lease_ms, 5000),
      INTPARAM("require_mlock", IQS_HLP_MLOCK, PARAMFLAG_BOOL, &require_mlock, 1),
      INTPARAM("sigbus_guard", IQS_HLP_GUARD, PARAMFLAG_BOOL, &sigbus_guard, 1),
      INTPARAM("file_mode", IQS_HLP_MODE, 0, &file_mode, 0644),
      INTPARAM("file_gid", IQS_HLP_GID, 0, &file_gid, -1),
      INTPARAM("max_ring_mb", IQS_HLP_MAXMB, 0, &max_ring_mb, 64),
  };
  const int ret = config_get(config_get_if(), p, sizeofArray(p), "iqsnap");   /* before any return */
  if (ret < 0 && config_get_if() != NULL) {
    /* YAML config without an iqsnap: map (or a YAML type error): consume --iqsnap.* anyway so :467 does not exit */
    LOG_W(PHY, "iqsnap: section absent in YAML config, using defaults\n");
    config_process_cmdline(config_get_if(), p, sizeofArray(p), "iqsnap");
  }
  static char s_path[256];
  const char *pin = (path && path[0]) ? path : IQSNAP_DEFAULT_PATH;
  const size_t plen = strlen(pin);
  snprintf(s_path, sizeof s_path, "%s", pin);            /* copy immediately; plen keeps the untruncated length */

  /* step 2: disabled */
  if (!enable) {
    LOG_I(PHY, "iqsnap: disabled (iqsnap.enable=0)\n");
    return;
  }

  /* step 3: validate (all products below are int64) */
  NR_DL_FRAME_PARMS *fp = &ue->frame_parms;
  char d[200];
  if (ue->sl_mode != 0) {
    iqs_disabled("SIDELINK", "sidelink mode is not supported", 0);
    return;
  }
#define IQS_RANGE(cond, ...)               \
  do {                                     \
    if (!(cond)) {                         \
      snprintf(d, sizeof d, __VA_ARGS__);  \
      iqs_disabled("CFG_RANGE", d, 0);     \
      return;                              \
    }                                      \
  } while (0)
  IQS_RANGE(fp->slots_per_frame >= 1 && fp->slots_per_frame <= IQSNAP_MAX_SLOTS && fp->slots_per_subframe >= 1
                && fp->samples_per_subframe > 0 && fp->samples_per_frame > 0,
            "frame parameters: slots_per_frame=%d slots_per_subframe=%d samples_per_subframe=%u",
            (int)fp->slots_per_frame, (int)fp->slots_per_subframe, (unsigned)fp->samples_per_subframe);
  IQS_RANGE(dur_ms >= 1 && dur_ms <= 10, "dur_ms=%d not in 1..10", dur_ms);
  const int64_t nparts = (int64_t)dur_ms * (int64_t)fp->slots_per_subframe;
  IQS_RANGE(start_slot >= 0 && (int64_t)start_slot + nparts <= (int64_t)fp->slots_per_frame,
            "window crosses the frame boundary: start_slot=%d + %" PRId64 " slots > slots_per_frame=%d", start_slot, nparts,
            (int)fp->slots_per_frame);
  IQS_RANGE(frame_mod == 1 || frame_mod == 2 || frame_mod == 4 || frame_mod == 8 || frame_mod == 16 || frame_mod == 32
                || frame_mod == 64,
            "frame_mod=%d not in {1,2,4,8,16,32,64}", frame_mod);
  IQS_RANGE(frame_rem >= 0 && frame_rem < frame_mod, "frame_rem=%d not in 0..frame_mod-1", frame_rem);
  IQS_RANGE(period_ms == 0
                || ((int64_t)period_ms >= 10 * (int64_t)frame_mod && period_ms <= 3600000
                    && (int64_t)period_ms % (10 * (int64_t)frame_mod) == 0),
            "period_ms=%d must be 0 or a multiple of %d in [%d, 3600000]", period_ms, 10 * frame_mod, 10 * frame_mod);
  IQS_RANGE((int64_t)req_min_gap_ms >= 10 * (int64_t)frame_mod && req_min_gap_ms <= 60000,
            "req_min_gap_ms=%d not in [%d, 60000]", req_min_gap_ms, 10 * frame_mod);
  IQS_RANGE(ring_entries >= (int)IQSNAP_MIN_ENTRIES && ring_entries <= (int)IQSNAP_MAX_ENTRIES, "ring_entries=%d not in 2..64",
            ring_entries);
  {
    const int hi = (int)fp->nb_antennas_rx < (int)IQSNAP_MAX_ANT ? (int)fp->nb_antennas_rx : (int)IQSNAP_MAX_ANT;
    IQS_RANGE(hi >= 1, "nb_antennas_rx=%d", (int)fp->nb_antennas_rx);
    const int req = n_ant;
    n_ant = n_ant < 1 ? 1 : (n_ant > hi ? hi : n_ant);
    if (n_ant != req) LOG_W(PHY, "iqsnap: n_ant %d clamped to %d (nb_antennas_rx=%d)\n", req, n_ant, (int)fp->nb_antennas_rx);
  }
  IQS_RANGE(file_gid == -1 || (file_gid >= 1 && file_gid <= 2147483646), "file_gid=%d must be -1 or 1..2147483646", file_gid);
  IQS_RANGE(file_mode == 0600 || file_mode == 0644
                || (file_gid >= 1 && (file_mode == 0640 || file_mode == 0660 || file_mode == 0664)),
            "file_mode=0%o not allowed (0600/0644; 0640/0660/0664 only with file_gid>=1; never 0666)", (unsigned)file_mode);
  IQS_RANGE(pause_lease_ms >= 1000 && pause_lease_ms <= 600000, "pause_lease_ms=%d not in 1000..600000", pause_lease_ms);
  IQS_RANGE(max_ring_mb >= 1 && max_ring_mb <= 1024, "max_ring_mb=%d not in 1..1024", max_ring_mb);
#undef IQS_RANGE
  {
    const char *base = strrchr(s_path, '/');
    const size_t blen = base ? strlen(base + 1) : 0;
    const bool ok = plen < 200 && s_path[0] == '/' && !strstr(s_path, "/../") && s_path[plen - 1] != '/'
                    && !(plen >= 3 && strcmp(s_path + plen - 3, "/..") == 0) && base && blen >= 1 && blen <= 48
                    && strcmp(base + 1, ".") != 0 && strcmp(base + 1, ".iqsnap.lock") != 0;
    if (!ok) {
      snprintf(d, sizeof d, "path '%.100s' must be absolute, < 200 chars, no /../, not end in /, basename 1..48", s_path);
      iqs_disabled("PATH", d, 0);
      return;
    }
  }

  /* step 4: geometry (slot lengths from an init-time table; no get_samples_per_slot on the RT path) */
  static iqsnap_geom_t g;
  memset(&g, 0, sizeof g);
  g.path = s_path; g.file_mode = (uint32_t)file_mode; g.file_gid = file_gid;
  g.require_mlock = require_mlock != 0; g.sigbus_guard = sigbus_guard != 0;
  g.n_entries = (uint32_t)ring_entries; g.n_ant = (uint32_t)n_ant; g.nparts = (uint32_t)nparts;
  g.start_slot = (uint32_t)start_slot; g.frame_mod = (uint32_t)frame_mod; g.frame_rem = (uint32_t)frame_rem;
  g.period_ms = (uint32_t)period_ms; g.dur_ms = (uint32_t)dur_ms; g.req_min_gap_ms = (uint32_t)req_min_gap_ms;
  g.pause_lease_ms = (uint32_t)pause_lease_ms;
  g.slots_per_frame = fp->slots_per_frame; g.slots_per_subframe = fp->slots_per_subframe;
  g.samples_per_subframe = fp->samples_per_subframe; g.samples_per_frame = fp->samples_per_frame;
  for (int s = 0; s < fp->slots_per_frame; s++) {
    const uint32_t l = get_samples_per_slot(s, fp);
    if (l == 0 || l > (1u << 24)) {
      snprintf(d, sizeof d, "get_samples_per_slot(%d)=%u", s, l);
      iqs_disabled("CFG_RANGE", d, 0);
      return;
    }
    g.slot_len[s] = l;
    if (l > g.max_slot_samples) g.max_slot_samples = l;
  }
  g.sample_rate_hz = (double)fp->samples_per_subframe * 1000.0;   /* nominal */
  g.numerology = fp->numerology_index; g.threequarter_fs = (uint32_t)fp->threequarter_fs;
  g.ofdm_symbol_size = fp->ofdm_symbol_size; g.nb_prefix_samples0 = fp->nb_prefix_samples0;
  g.nb_prefix_samples = fp->nb_prefix_samples; g.first_sym_samp = (uint32_t)fp->ofdm_symbol_size + fp->nb_prefix_samples0;
  g.n_rb_dl = (uint32_t)fp->N_RB_DL; g.first_carrier_offset = fp->first_carrier_offset;
  g.ssb_start_subcarrier = fp->ssb_start_subcarrier; g.nb_antennas_rx = fp->nb_antennas_rx;
  g.ue_mod_id = ue->Mod_id;
  g.cont_fo_comp = (uint32_t)ue->cont_fo_comp;   /* defs_nr_UE.h:488, set by set_UE_options (nr-uesoftmodem.c:193) */
  g.max_file_bytes = (uint64_t)max_ring_mb << 20;
  iqs_printable(g.image, sizeof g.image, getenv("IQSNAP_IMAGE") ? getenv("IQSNAP_IMAGE") : "unset");
  {
    char prov[sizeof g.provenance];
    const char *pv = getenv("IQSNAP_PROVENANCE"), *ul = getenv("UL_OWNER_OCCUPANCY"), *dl = getenv("DL_PDU_GUARD");
    snprintf(prov, sizeof prov, "%s;UL_OWNER_OCCUPANCY=%s;DL_PDU_GUARD=%s", pv ? pv : "-", ul ? ul : "unset", dl ? dl : "unset");
    iqs_printable(g.provenance, sizeof g.provenance, prov);
  }

  /* step 5: create the ring (8.2) */
  char err[256];
  const int rc = iqsnap_ring_create(&g_ring, &g, err, sizeof err);
  if (rc != IQS_E_OK) {
    const int e = errno;
    iqs_disabled(iqsnap_err_name(rc), err, e);
    return;
  }
  if (err[0]) LOG_W(PHY, "iqsnap: %s\n", err);

  /* step 6: go live (written on main before threadCreate at :457; pthread_create gives the happens-before) */
  g_ue = ue;
  __atomic_store_n(&iqsnap_enabled, true, __ATOMIC_RELAXED);
  LOG_I(PHY,
        "iqsnap: ENABLED path=%s instance=%016" PRIx64 " bytes=%zu entries=%u stride=%" PRIu64
        " dur_ms=%d slots=%u start_slot=%d frame=%d/%d period_ms=%d req_min_gap_ms=%d n_ant=%u mlock=%s guard=%d mode=%04o gid=%d"
        " image=%s\n",
        s_path, g_ring.instance_id, g_ring.size, g_ring.n, g_ring.stride, dur_ms, g_ring.nparts, start_slot, frame_mod, frame_rem,
        period_ms, req_min_gap_ms, g_ring.n_ant, (g_ring.h->static_flags & IQSNAP_SFL_MLOCK_OK) ? "yes" : "NO", sigbus_guard ? 1 : 0,
        (unsigned)file_mode, file_gid, g.image);
}
