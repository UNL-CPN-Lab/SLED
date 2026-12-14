#ifndef IQSNAP_ABI_H
#define IQSNAP_ABI_H
#include <stdint.h>
#include <stddef.h>
#define IQSNAP_MAGIC_U64      UINT64_C(0x50414E535149414F) /* bytes "OAIQSNAP" at offset 0 (LE) */
#define IQSNAP_VER_MAJOR      1u
#define IQSNAP_VER_MINOR      0u
#define IQSNAP_ENDIAN_TAG     0x01020304u
#define IQSNAP_PAGE           4096u
#define IQSNAP_HDR_SIZE       4096u
#define IQSNAP_CTL_OFF        4096u
#define IQSNAP_CTL_SIZE       4096u
#define IQSNAP_ENTRIES_OFF    8192u
#define IQSNAP_ENTRY_HDR_SIZE 4096u
#define IQSNAP_SLOT_DESC_SIZE 64u
#define IQSNAP_MAX_SLOTS      20u      /* = max slots_per_frame supported (numerology <= 1) */
#define IQSNAP_MAX_ANT        4u
#define IQSNAP_SHIFT_PAD      2048u
#define IQSNAP_MIN_ENTRIES    2u
#define IQSNAP_MAX_ENTRIES    64u
#define IQSNAP_FMT_CI16_LE    1u
/* LAYOUT_STR names the MAJOR only and describes the 1.0 skeleton. It is frozen for all of 1.x, and so is abi_sig.
   Host-only ctl words (reader_*, pause_owner) are not part of it; T0.3 checks their offsets. */
#define IQSNAP_LAYOUT_STR "OAIQSNAP/1 le hdr=4096 ctl=4096@4096 ent=4096@8192 sd=64x20 ant<=4 pad=2048 magic@0 abi@16 stride@48 state@512 pub_count@520 req_ack@560 hb_seq@768 req_seq@C0 pause@C8 pause_hb@C40 seq@E0 status@E16 t0@E72 slots@E256 data@E4096 ci16le planar"
#define IQSNAP_ABI_SIG_1      0xbd96024eu  /* = iqsnap_fnv1a(IQSNAP_LAYOUT_STR) [V, recomputed rev 3] */
#define IQSNAP_FEATURES_1_0   UINT64_C(0)  /* hdr.minor_features: bit i = minor feature i present; readers use it only if set AND known */
enum { IQSNAP_STATE_RUNNING = 1, IQSNAP_STATE_CLOSED = 2, IQSNAP_STATE_EXITING = 3, IQSNAP_STATE_ASSERTED = 4 };
enum { IQSNAP_ENTRY_OK = 0, IQSNAP_ENTRY_ABORTED_DISCONT = 1, IQSNAP_ENTRY_ABORTED_SHUTDOWN = 2, IQSNAP_ENTRY_ABORTED_GEOM = 3 };
#define IQSNAP_ENTRY_WRITING 0xFFFFFFFFu
#define IQSNAP_F_PERIODIC       0x01u  /* entry.flags */
#define IQSNAP_F_REQUESTED      0x02u
#define IQSNAP_F_CFG_PENDING    0x04u  /* some slot lacked received_config_request: rx_slot_type is a DL placeholder */
#define IQSNAP_F_SHIFTED        0x08u  /* contains the last slot with iq_shift != 0 */
#define IQSNAP_F_CLIPPED        0x10u
#define IQSNAP_F_FIRST_IN_EPOCH 0x20u  /* first capture after a discontinuity */
#define IQSNAP_F_LAST_SLOT      0x40u
#define IQSNAP_SF_CFG_RECEIVED  0x01u  /* slot_desc.sflags */
#define IQSNAP_SF_LAST_SLOT     0x02u
#define IQSNAP_SF_SHIFTED       0x04u
#define IQSNAP_SF_CLIPPED       0x08u
#define IQSNAP_SFL_MLOCK_OK     0x01u  /* hdr.static_flags */
#define IQSNAP_SFL_SIGBUS_GUARD 0x02u
#define IQSNAP_SFL_CONT_FO_COMP 0x04u
/* slot_desc.rx_slot_type: raw OAI codes (impl_defs_nr.h:87-89; asserted in nr-ue-iqsnap.c). Any other value: label "UNK". */
#define IQSNAP_SLOT_DL  1u     /* NR_DOWNLINK_SLOT; also the placeholder before the config is received (nr-ue.c:939-941) */
#define IQSNAP_SLOT_UL  2u     /* NR_UPLINK_SLOT */
#define IQSNAP_SLOT_MIX 3u     /* NR_MIXED_SLOT */
#define IQSNAP_HB_CFG_RECEIVED  0x01u  /* hdr.hb_flags */
#define IQSNAP_HB_PAUSE_SHIFT   1      /* bits 1-2: pause level honoured at the last eligible start (0/1/2) */
#define IQSNAP_HB_PAUSE_MASK    0x06u
#define IQSNAP_HB_PAUSE_EXPIRED 0x08u  /* host_pause != 0 was ignored at the last eligible start (lease stale or invalid) */
typedef struct {                        /* 64 B, one per captured slot */
  int64_t  ticks, abs_slot, wall_ns;    /* 0x00 device tick of slot sample 0; abs_slot; CLOCK_REALTIME after the read */
  uint32_t frame, hfn;                  /* 0x18 */
  uint16_t slot; uint8_t rx_slot_type, sflags; /* 0x20 */
  int32_t  iq_shift; uint32_t len, offset;     /* 0x24 samples copied; sample offset in the antenna region */
  int32_t  read_block_size; uint32_t rsv;      /* 0x30 */
  uint64_t copy_tsc;                    /* 0x38 */
} iqsnap_slot_desc_t;
typedef struct {                        /* 4096 B entry header; data at +4096 */
  uint64_t seq, pub_index;              /* 0x00 seq: 2n+1 writing, 2n+2 published (n = pub_index) */
  uint32_t status, flags; uint64_t req_id;             /* 0x10 */
  uint32_t nsamps, nslots, n_ant, dev_type;            /* 0x20 nsamps = sum(slots[i].len), per antenna */
  int32_t  rxshift; uint32_t first_hfn, first_frame, first_slot; /* 0x30 rxshift 4 B200, 2 X3xx/N3xx/X4xx, 0 rfsim, -1 other */
  uint64_t epoch; int64_t t0_ticks, first_ts, wall_ns_first, wall_ns_last; /* 0x40 absolute tick = first_ts + t0_ticks */
  double   sample_rate_hz, dl_carrier_hz, rx_center_hz, tune_offset_hz,      /* 0x68 */
           rx_gain_requested_db, rx_gain_offset_db, cont_fo_hz, dl_doppler_hz; /* 0x88: OAI rx_gain[0] (not the UHD gain) */
  int32_t  sync_cfo_hz; uint32_t rx_total_gain_db, nid_cell, card;          /* 0xA8 */
  uint64_t copy_tsc, tsc_first;                                             /* 0xB8 */
  double   rx_gain_applied_db;          /* 0xC8 rx_gain[0] - rx_gain_offset[0] (nr-ue-ru.c:430); an init-time UHD clamp is invisible */
  uint8_t  rsv0[0x100 - 0xD0];
  iqsnap_slot_desc_t slots[IQSNAP_MAX_SLOTS];                               /* 0x100..0x5FF, [0,nslots) valid */
  uint8_t  rsv1[IQSNAP_ENTRY_HDR_SIZE - 0x600];
} iqsnap_entry_hdr_t;
typedef struct {
  /* static 0x000-0x1FF: written once before magic */
  uint64_t magic; uint16_t ver_major, ver_minor; uint32_t endian_tag;
  uint32_t abi_sig, hdr_size, ctl_off, entries_off, entry_hdr_size, slot_desc_size, n_entries, n_ant;
  uint64_t entry_stride, file_size;
  uint32_t cap_samples, slots_per_entry, sample_fmt, max_slot_samples, slots_per_frame, slots_per_subframe,
           samples_per_subframe, samples_per_frame;
  double   sample_rate_hz;              /* nominal samples_per_subframe*1000 */
  uint32_t numerology, threequarter_fs, ofdm_symbol_size, nb_prefix_samples0, nb_prefix_samples, first_sym_samp, n_rb_dl,
           first_carrier_offset, ssb_start_subcarrier, nb_antennas_rx, period_ms, dur_ms, start_slot, req_min_gap_ms;
  uint16_t frame_mod, frame_rem; uint32_t static_flags;
  uint64_t instance_id; int64_t created_realtime_ns; int32_t writer_pid; uint32_t ue_mod_id;
  char     src_tag[64];                 /* 0x0C0 "OAIQSNAP-1.0-SRC": source tag, NOT an image identity */
  uint64_t minor_features;              /* 0x100 IQSNAP_FEATURES_1_0 */
  int32_t  file_gid; uint32_t file_mode;/* 0x108 as configured (-1 = no chown) */
  uint32_t pause_lease_ms, rsv_s0;      /* 0x110 */
  char     image[64];                   /* 0x118 env IQSNAP_IMAGE, printable ASCII, NUL-terminated ("unset" if absent) */
  char     provenance[128];             /* 0x158 "<IQSNAP_PROVENANCE>;UL_OWNER_OCCUPANCY=<v>;DL_PDU_GUARD=<v>" */
  uint8_t  rsv_static[0x200 - 0x1D8];
  /* live 0x200-0x2FF: UE_thread (and main after the join) only */
  uint32_t state, rsv_live0;
  uint64_t pub_count, captures_started, captures_ok, captures_aborted, req_accepted, req_ack, n_req_deferred, epoch, discont_events;
  int64_t  last_disc_tick_delta, last_disc_abs_delta;
  uint64_t copy_tsc_max, copy_tsc_sum, clipped_slots, shift_frames, geom_skips;
  uint8_t  rsv_live[0x300 - 0x288];
  /* heartbeat 0x300-0x33F: seqlocked (hb_seq odd while updating), every synced slot */
  uint64_t hb_seq, hb_slots; int64_t hb_ticks, hb_wall_ns, hb_abs_slot;
  uint32_t hb_hfn, hb_frame, hb_slot, hb_flags; int64_t hb_first_ts;
  uint8_t  rsv_hb[IQSNAP_HDR_SIZE - 0x340];
} iqsnap_hdr_t;
typedef struct {                        /* page 1: host-written; UE loads req_seq, host_pause, pause_hb_ns only */
  uint64_t req_seq; uint32_t host_pause, rsv0; int64_t reader_pid, reader_hb_ns; uint64_t reader_cursor; /* cursor: informational */
  int64_t  pause_hb_ns;                 /* 0x28 pause owner's CLOCK_REALTIME ns, refreshed while it holds a pause (lease) */
  uint64_t pause_owner;                 /* 0x30 host-only: nonce of the tool that owns the pause (0 = none); the UE never reads it */
  uint8_t  rsv[IQSNAP_CTL_SIZE - 0x38];
} iqsnap_ctl_t;
#define IQSNAP_OFS(T, f, v) _Static_assert(offsetof(T, f) == (v), #T "." #f)
_Static_assert(sizeof(iqsnap_slot_desc_t) == IQSNAP_SLOT_DESC_SIZE, "slot desc");
_Static_assert(sizeof(iqsnap_entry_hdr_t) == IQSNAP_ENTRY_HDR_SIZE, "entry hdr");
_Static_assert(sizeof(iqsnap_hdr_t) == IQSNAP_HDR_SIZE, "hdr");
_Static_assert(sizeof(iqsnap_ctl_t) == IQSNAP_CTL_SIZE, "ctl");
IQSNAP_OFS(iqsnap_hdr_t, abi_sig, 0x10); IQSNAP_OFS(iqsnap_hdr_t, entry_stride, 0x30); IQSNAP_OFS(iqsnap_hdr_t, cap_samples, 0x40);
IQSNAP_OFS(iqsnap_hdr_t, sample_rate_hz, 0x60); IQSNAP_OFS(iqsnap_hdr_t, period_ms, 0x90); IQSNAP_OFS(iqsnap_hdr_t, frame_mod, 0xA0);
IQSNAP_OFS(iqsnap_hdr_t, instance_id, 0xA8); IQSNAP_OFS(iqsnap_hdr_t, src_tag, 0xC0); IQSNAP_OFS(iqsnap_hdr_t, minor_features, 0x100);
IQSNAP_OFS(iqsnap_hdr_t, file_gid, 0x108); IQSNAP_OFS(iqsnap_hdr_t, pause_lease_ms, 0x110); IQSNAP_OFS(iqsnap_hdr_t, image, 0x118);
IQSNAP_OFS(iqsnap_hdr_t, provenance, 0x158); IQSNAP_OFS(iqsnap_hdr_t, state, 0x200);
IQSNAP_OFS(iqsnap_hdr_t, pub_count, 0x208); IQSNAP_OFS(iqsnap_hdr_t, req_accepted, 0x228); IQSNAP_OFS(iqsnap_hdr_t, req_ack, 0x230);
IQSNAP_OFS(iqsnap_hdr_t, epoch, 0x240); IQSNAP_OFS(iqsnap_hdr_t, geom_skips, 0x280); IQSNAP_OFS(iqsnap_hdr_t, hb_seq, 0x300);
IQSNAP_OFS(iqsnap_hdr_t, hb_flags, 0x334); IQSNAP_OFS(iqsnap_hdr_t, hb_first_ts, 0x338);
IQSNAP_OFS(iqsnap_ctl_t, host_pause, 0x08); IQSNAP_OFS(iqsnap_ctl_t, reader_cursor, 0x20); IQSNAP_OFS(iqsnap_ctl_t, pause_hb_ns, 0x28);
IQSNAP_OFS(iqsnap_ctl_t, pause_owner, 0x30);
IQSNAP_OFS(iqsnap_entry_hdr_t, status, 0x10); IQSNAP_OFS(iqsnap_entry_hdr_t, req_id, 0x18); IQSNAP_OFS(iqsnap_entry_hdr_t, rxshift, 0x30);
IQSNAP_OFS(iqsnap_entry_hdr_t, epoch, 0x40); IQSNAP_OFS(iqsnap_entry_hdr_t, t0_ticks, 0x48); IQSNAP_OFS(iqsnap_entry_hdr_t, sample_rate_hz, 0x68);
IQSNAP_OFS(iqsnap_entry_hdr_t, rx_center_hz, 0x78); IQSNAP_OFS(iqsnap_entry_hdr_t, rx_gain_requested_db, 0x88);
IQSNAP_OFS(iqsnap_entry_hdr_t, sync_cfo_hz, 0xA8); IQSNAP_OFS(iqsnap_entry_hdr_t, tsc_first, 0xC0);
IQSNAP_OFS(iqsnap_entry_hdr_t, rx_gain_applied_db, 0xC8); IQSNAP_OFS(iqsnap_entry_hdr_t, slots, 0x100);
IQSNAP_OFS(iqsnap_slot_desc_t, slot, 0x20); IQSNAP_OFS(iqsnap_slot_desc_t, iq_shift, 0x24); IQSNAP_OFS(iqsnap_slot_desc_t, copy_tsc, 0x38);
_Static_assert(__atomic_always_lock_free(8, 0), "8-byte atomics must be plain loads/stores");
static inline uint32_t iqsnap_fnv1a(const char *s) { uint32_t h = 2166136261u; while (*s) { h ^= (uint8_t)*s++; h *= 16777619u; } return h; }
#endif
