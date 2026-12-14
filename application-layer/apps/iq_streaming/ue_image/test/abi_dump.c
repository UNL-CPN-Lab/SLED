/* abi_dump.c - T0.3: print every struct size, field offset and constant of iqsnap_abi.h as JSON.
 * Build: gcc -std=gnu11 -O2 -Wall -Wextra -I../src/executables abi_dump.c -o abi_dump
 * Output: iqsnap_layout.json (consumed by app_layer/iq_slice/iqsnap_layout.py tests).
 * 64-bit values that can exceed 2^53 are emitted as hex strings (spec F41). */
#include <stdio.h>
#include <string.h>
#include "iqsnap_abi.h"

static int first;
static void sep(void) { if (!first) printf(",\n"); first = 0; }

/* field emitter: name, offset, size, C type, python struct code */
#define FLD(T, f, ctype, py) do { sep(); printf("        {\"name\": \"%s\", \"offset\": %zu, \"size\": %zu, \"ctype\": \"%s\", \"py\": \"%s\"}", \
                                         #f, offsetof(T, f), sizeof(((T *)0)->f), ctype, py); } while (0)
#define ARR(T, f, ctype, py) do { char b[32]; snprintf(b, sizeof b, py, sizeof(((T *)0)->f)); FLD(T, f, ctype, b); } while (0)
#define BEGIN(T, off) do { printf("    \"%s\": {\"size\": %zu, \"file_offset\": %s, \"fields\": [\n", #T, sizeof(T), off); first = 1; } while (0)
#define END(last) printf("\n    ]}%s\n", (last) ? "" : ",")

int main(void)
{
  const char *ls = IQSNAP_LAYOUT_STR;
  const unsigned sig = iqsnap_fnv1a(ls);
  printf("{\n");
  printf("  \"schema\": \"iqsnap_layout/1\",\n");
  printf("  \"generated_by\": \"app_layer/iq_slice/ue_image/test/abi_dump.c from src/executables/iqsnap_abi.h (IQSNAP_SPEC_v1.0 rev 3, section 5.2)\",\n");
  printf("  \"compiler\": \"gcc %s\",\n", __VERSION__);
  printf("  \"endianness\": \"little\",\n");
  printf("  \"layout_str\": \"%s\",\n", ls);
  printf("  \"abi_sig\": \"0x%08x\",\n", IQSNAP_ABI_SIG_1);
  printf("  \"abi_sig_computed\": \"0x%08x\",\n", sig);
  printf("  \"abi_sig_ok\": %s,\n", sig == IQSNAP_ABI_SIG_1 ? "true" : "false");
  printf("  \"magic_u64\": \"0x%016llx\",\n", (unsigned long long)IQSNAP_MAGIC_U64);
  printf("  \"magic_bytes\": \"%.8s\",\n", (const char *)&(const unsigned long long){IQSNAP_MAGIC_U64});
  printf("  \"constants\": {\n");
  printf("    \"VER_MAJOR\": %u, \"VER_MINOR\": %u, \"ENDIAN_TAG\": %u, \"ENDIAN_TAG_HEX\": \"0x%08x\",\n",
         IQSNAP_VER_MAJOR, IQSNAP_VER_MINOR, IQSNAP_ENDIAN_TAG, IQSNAP_ENDIAN_TAG);
  printf("    \"PAGE\": %u, \"HDR_SIZE\": %u, \"CTL_OFF\": %u, \"CTL_SIZE\": %u, \"ENTRIES_OFF\": %u,\n",
         IQSNAP_PAGE, IQSNAP_HDR_SIZE, IQSNAP_CTL_OFF, IQSNAP_CTL_SIZE, IQSNAP_ENTRIES_OFF);
  printf("    \"ENTRY_HDR_SIZE\": %u, \"SLOT_DESC_SIZE\": %u, \"MAX_SLOTS\": %u, \"MAX_ANT\": %u, \"SHIFT_PAD\": %u,\n",
         IQSNAP_ENTRY_HDR_SIZE, IQSNAP_SLOT_DESC_SIZE, IQSNAP_MAX_SLOTS, IQSNAP_MAX_ANT, IQSNAP_SHIFT_PAD);
  printf("    \"MIN_ENTRIES\": %u, \"MAX_ENTRIES\": %u, \"FMT_CI16_LE\": %u, \"FEATURES_1_0\": \"0x%llx\",\n",
         IQSNAP_MIN_ENTRIES, IQSNAP_MAX_ENTRIES, IQSNAP_FMT_CI16_LE, (unsigned long long)IQSNAP_FEATURES_1_0);
  printf("    \"STATE_RUNNING\": %d, \"STATE_CLOSED\": %d, \"STATE_EXITING\": %d, \"STATE_ASSERTED\": %d,\n",
         IQSNAP_STATE_RUNNING, IQSNAP_STATE_CLOSED, IQSNAP_STATE_EXITING, IQSNAP_STATE_ASSERTED);
  printf("    \"ENTRY_OK\": %d, \"ENTRY_ABORTED_DISCONT\": %d, \"ENTRY_ABORTED_SHUTDOWN\": %d, \"ENTRY_ABORTED_GEOM\": %d,\n",
         IQSNAP_ENTRY_OK, IQSNAP_ENTRY_ABORTED_DISCONT, IQSNAP_ENTRY_ABORTED_SHUTDOWN, IQSNAP_ENTRY_ABORTED_GEOM);
  printf("    \"ENTRY_WRITING\": %u,\n", IQSNAP_ENTRY_WRITING);
  printf("    \"F_PERIODIC\": %u, \"F_REQUESTED\": %u, \"F_CFG_PENDING\": %u, \"F_SHIFTED\": %u, \"F_CLIPPED\": %u, \"F_FIRST_IN_EPOCH\": %u, \"F_LAST_SLOT\": %u,\n",
         IQSNAP_F_PERIODIC, IQSNAP_F_REQUESTED, IQSNAP_F_CFG_PENDING, IQSNAP_F_SHIFTED, IQSNAP_F_CLIPPED,
         IQSNAP_F_FIRST_IN_EPOCH, IQSNAP_F_LAST_SLOT);
  printf("    \"SF_CFG_RECEIVED\": %u, \"SF_LAST_SLOT\": %u, \"SF_SHIFTED\": %u, \"SF_CLIPPED\": %u,\n",
         IQSNAP_SF_CFG_RECEIVED, IQSNAP_SF_LAST_SLOT, IQSNAP_SF_SHIFTED, IQSNAP_SF_CLIPPED);
  printf("    \"SFL_MLOCK_OK\": %u, \"SFL_SIGBUS_GUARD\": %u, \"SFL_CONT_FO_COMP\": %u,\n",
         IQSNAP_SFL_MLOCK_OK, IQSNAP_SFL_SIGBUS_GUARD, IQSNAP_SFL_CONT_FO_COMP);
  printf("    \"SLOT_DL\": %u, \"SLOT_UL\": %u, \"SLOT_MIX\": %u,\n", IQSNAP_SLOT_DL, IQSNAP_SLOT_UL, IQSNAP_SLOT_MIX);
  printf("    \"HB_CFG_RECEIVED\": %u, \"HB_PAUSE_SHIFT\": %d, \"HB_PAUSE_MASK\": %u, \"HB_PAUSE_EXPIRED\": %u\n",
         IQSNAP_HB_CFG_RECEIVED, IQSNAP_HB_PAUSE_SHIFT, IQSNAP_HB_PAUSE_MASK, IQSNAP_HB_PAUSE_EXPIRED);
  printf("  },\n");
  /* spec 5.3 native word indices (8-byte words from the start of the mapping / of the ctl page) */
  printf("  \"word_index\": {\"Q_MAGIC\": %zu, \"Q_INSTANCE\": %zu, \"Q_PUB\": %zu, \"Q_STATE\": %zu, \"Q_REQ_ACK\": %zu, \"Q_REQ_ACCEPTED\": %zu, \"Q_HB_SEQ\": %zu,\n",
         offsetof(iqsnap_hdr_t, magic) / 8, offsetof(iqsnap_hdr_t, instance_id) / 8, offsetof(iqsnap_hdr_t, pub_count) / 8,
         offsetof(iqsnap_hdr_t, state) / 8, offsetof(iqsnap_hdr_t, req_ack) / 8, offsetof(iqsnap_hdr_t, req_accepted) / 8,
         offsetof(iqsnap_hdr_t, hb_seq) / 8);
  printf("                 \"CQ_REQ\": %zu, \"CI_PAUSE\": %zu, \"CQ_RHB\": %zu, \"CQ_CUR\": %zu, \"CQ_PHB\": %zu, \"CQ_OWNER\": %zu},\n",
         offsetof(iqsnap_ctl_t, req_seq) / 8, offsetof(iqsnap_ctl_t, host_pause) / 4, offsetof(iqsnap_ctl_t, reader_hb_ns) / 8,
         offsetof(iqsnap_ctl_t, reader_cursor) / 8, offsetof(iqsnap_ctl_t, pause_hb_ns) / 8, offsetof(iqsnap_ctl_t, pause_owner) / 8);
  /* default geometry (spec 5.1): dur 1 -> nparts 2, 1 antenna, 8 entries, max_slot_samples 23040 */
  {
    const unsigned long long nparts = 2, msl = 23040, n_ant = 1, n_ent = 8;
    const unsigned long long cap = nparts * msl + IQSNAP_SHIFT_PAD, antb = cap * 4;
    const unsigned long long stride = IQSNAP_ENTRY_HDR_SIZE + ((n_ant * antb + 4095) / 4096) * 4096;
    const unsigned long long fsz = IQSNAP_ENTRIES_OFF + n_ent * stride;
    printf("  \"default_geometry\": {\"nparts\": %llu, \"max_slot_samples\": %llu, \"n_ant\": %llu, \"n_entries\": %llu, "
           "\"cap_samples\": %llu, \"ant_bytes\": %llu, \"entry_stride\": %llu, \"file_size\": %llu},\n",
           nparts, msl, n_ant, n_ent, cap, antb, stride, fsz);
  }
  printf("  \"structs\": {\n");

  BEGIN(iqsnap_hdr_t, "0");
  FLD(iqsnap_hdr_t, magic, "uint64_t", "Q");
  FLD(iqsnap_hdr_t, ver_major, "uint16_t", "H");
  FLD(iqsnap_hdr_t, ver_minor, "uint16_t", "H");
  FLD(iqsnap_hdr_t, endian_tag, "uint32_t", "I");
  FLD(iqsnap_hdr_t, abi_sig, "uint32_t", "I");
  FLD(iqsnap_hdr_t, hdr_size, "uint32_t", "I");
  FLD(iqsnap_hdr_t, ctl_off, "uint32_t", "I");
  FLD(iqsnap_hdr_t, entries_off, "uint32_t", "I");
  FLD(iqsnap_hdr_t, entry_hdr_size, "uint32_t", "I");
  FLD(iqsnap_hdr_t, slot_desc_size, "uint32_t", "I");
  FLD(iqsnap_hdr_t, n_entries, "uint32_t", "I");
  FLD(iqsnap_hdr_t, n_ant, "uint32_t", "I");
  FLD(iqsnap_hdr_t, entry_stride, "uint64_t", "Q");
  FLD(iqsnap_hdr_t, file_size, "uint64_t", "Q");
  FLD(iqsnap_hdr_t, cap_samples, "uint32_t", "I");
  FLD(iqsnap_hdr_t, slots_per_entry, "uint32_t", "I");
  FLD(iqsnap_hdr_t, sample_fmt, "uint32_t", "I");
  FLD(iqsnap_hdr_t, max_slot_samples, "uint32_t", "I");
  FLD(iqsnap_hdr_t, slots_per_frame, "uint32_t", "I");
  FLD(iqsnap_hdr_t, slots_per_subframe, "uint32_t", "I");
  FLD(iqsnap_hdr_t, samples_per_subframe, "uint32_t", "I");
  FLD(iqsnap_hdr_t, samples_per_frame, "uint32_t", "I");
  FLD(iqsnap_hdr_t, sample_rate_hz, "double", "d");
  FLD(iqsnap_hdr_t, numerology, "uint32_t", "I");
  FLD(iqsnap_hdr_t, threequarter_fs, "uint32_t", "I");
  FLD(iqsnap_hdr_t, ofdm_symbol_size, "uint32_t", "I");
  FLD(iqsnap_hdr_t, nb_prefix_samples0, "uint32_t", "I");
  FLD(iqsnap_hdr_t, nb_prefix_samples, "uint32_t", "I");
  FLD(iqsnap_hdr_t, first_sym_samp, "uint32_t", "I");
  FLD(iqsnap_hdr_t, n_rb_dl, "uint32_t", "I");
  FLD(iqsnap_hdr_t, first_carrier_offset, "uint32_t", "I");
  FLD(iqsnap_hdr_t, ssb_start_subcarrier, "uint32_t", "I");
  FLD(iqsnap_hdr_t, nb_antennas_rx, "uint32_t", "I");
  FLD(iqsnap_hdr_t, period_ms, "uint32_t", "I");
  FLD(iqsnap_hdr_t, dur_ms, "uint32_t", "I");
  FLD(iqsnap_hdr_t, start_slot, "uint32_t", "I");
  FLD(iqsnap_hdr_t, req_min_gap_ms, "uint32_t", "I");
  FLD(iqsnap_hdr_t, frame_mod, "uint16_t", "H");
  FLD(iqsnap_hdr_t, frame_rem, "uint16_t", "H");
  FLD(iqsnap_hdr_t, static_flags, "uint32_t", "I");
  FLD(iqsnap_hdr_t, instance_id, "uint64_t", "Q");
  FLD(iqsnap_hdr_t, created_realtime_ns, "int64_t", "q");
  FLD(iqsnap_hdr_t, writer_pid, "int32_t", "i");
  FLD(iqsnap_hdr_t, ue_mod_id, "uint32_t", "I");
  ARR(iqsnap_hdr_t, src_tag, "char[64]", "%zus");
  FLD(iqsnap_hdr_t, minor_features, "uint64_t", "Q");
  FLD(iqsnap_hdr_t, file_gid, "int32_t", "i");
  FLD(iqsnap_hdr_t, file_mode, "uint32_t", "I");
  FLD(iqsnap_hdr_t, pause_lease_ms, "uint32_t", "I");
  FLD(iqsnap_hdr_t, rsv_s0, "uint32_t", "I");
  ARR(iqsnap_hdr_t, image, "char[64]", "%zus");
  ARR(iqsnap_hdr_t, provenance, "char[128]", "%zus");
  ARR(iqsnap_hdr_t, rsv_static, "uint8_t[]", "%zux");
  FLD(iqsnap_hdr_t, state, "uint32_t", "I");
  FLD(iqsnap_hdr_t, rsv_live0, "uint32_t", "I");
  FLD(iqsnap_hdr_t, pub_count, "uint64_t", "Q");
  FLD(iqsnap_hdr_t, captures_started, "uint64_t", "Q");
  FLD(iqsnap_hdr_t, captures_ok, "uint64_t", "Q");
  FLD(iqsnap_hdr_t, captures_aborted, "uint64_t", "Q");
  FLD(iqsnap_hdr_t, req_accepted, "uint64_t", "Q");
  FLD(iqsnap_hdr_t, req_ack, "uint64_t", "Q");
  FLD(iqsnap_hdr_t, n_req_deferred, "uint64_t", "Q");
  FLD(iqsnap_hdr_t, epoch, "uint64_t", "Q");
  FLD(iqsnap_hdr_t, discont_events, "uint64_t", "Q");
  FLD(iqsnap_hdr_t, last_disc_tick_delta, "int64_t", "q");
  FLD(iqsnap_hdr_t, last_disc_abs_delta, "int64_t", "q");
  FLD(iqsnap_hdr_t, copy_tsc_max, "uint64_t", "Q");
  FLD(iqsnap_hdr_t, copy_tsc_sum, "uint64_t", "Q");
  FLD(iqsnap_hdr_t, clipped_slots, "uint64_t", "Q");
  FLD(iqsnap_hdr_t, shift_frames, "uint64_t", "Q");
  FLD(iqsnap_hdr_t, geom_skips, "uint64_t", "Q");
  ARR(iqsnap_hdr_t, rsv_live, "uint8_t[]", "%zux");
  FLD(iqsnap_hdr_t, hb_seq, "uint64_t", "Q");
  FLD(iqsnap_hdr_t, hb_slots, "uint64_t", "Q");
  FLD(iqsnap_hdr_t, hb_ticks, "int64_t", "q");
  FLD(iqsnap_hdr_t, hb_wall_ns, "int64_t", "q");
  FLD(iqsnap_hdr_t, hb_abs_slot, "int64_t", "q");
  FLD(iqsnap_hdr_t, hb_hfn, "uint32_t", "I");
  FLD(iqsnap_hdr_t, hb_frame, "uint32_t", "I");
  FLD(iqsnap_hdr_t, hb_slot, "uint32_t", "I");
  FLD(iqsnap_hdr_t, hb_flags, "uint32_t", "I");
  FLD(iqsnap_hdr_t, hb_first_ts, "int64_t", "q");
  ARR(iqsnap_hdr_t, rsv_hb, "uint8_t[]", "%zux");
  END(0);

  BEGIN(iqsnap_ctl_t, "4096");
  FLD(iqsnap_ctl_t, req_seq, "uint64_t", "Q");
  FLD(iqsnap_ctl_t, host_pause, "uint32_t", "I");
  FLD(iqsnap_ctl_t, rsv0, "uint32_t", "I");
  FLD(iqsnap_ctl_t, reader_pid, "int64_t", "q");
  FLD(iqsnap_ctl_t, reader_hb_ns, "int64_t", "q");
  FLD(iqsnap_ctl_t, reader_cursor, "uint64_t", "Q");
  FLD(iqsnap_ctl_t, pause_hb_ns, "int64_t", "q");
  FLD(iqsnap_ctl_t, pause_owner, "uint64_t", "Q");
  ARR(iqsnap_ctl_t, rsv, "uint8_t[]", "%zux");
  END(0);

  BEGIN(iqsnap_entry_hdr_t, "\"8192 + (n mod n_entries) * entry_stride\"");
  FLD(iqsnap_entry_hdr_t, seq, "uint64_t", "Q");
  FLD(iqsnap_entry_hdr_t, pub_index, "uint64_t", "Q");
  FLD(iqsnap_entry_hdr_t, status, "uint32_t", "I");
  FLD(iqsnap_entry_hdr_t, flags, "uint32_t", "I");
  FLD(iqsnap_entry_hdr_t, req_id, "uint64_t", "Q");
  FLD(iqsnap_entry_hdr_t, nsamps, "uint32_t", "I");
  FLD(iqsnap_entry_hdr_t, nslots, "uint32_t", "I");
  FLD(iqsnap_entry_hdr_t, n_ant, "uint32_t", "I");
  FLD(iqsnap_entry_hdr_t, dev_type, "uint32_t", "I");
  FLD(iqsnap_entry_hdr_t, rxshift, "int32_t", "i");
  FLD(iqsnap_entry_hdr_t, first_hfn, "uint32_t", "I");
  FLD(iqsnap_entry_hdr_t, first_frame, "uint32_t", "I");
  FLD(iqsnap_entry_hdr_t, first_slot, "uint32_t", "I");
  FLD(iqsnap_entry_hdr_t, epoch, "uint64_t", "Q");
  FLD(iqsnap_entry_hdr_t, t0_ticks, "int64_t", "q");
  FLD(iqsnap_entry_hdr_t, first_ts, "int64_t", "q");
  FLD(iqsnap_entry_hdr_t, wall_ns_first, "int64_t", "q");
  FLD(iqsnap_entry_hdr_t, wall_ns_last, "int64_t", "q");
  FLD(iqsnap_entry_hdr_t, sample_rate_hz, "double", "d");
  FLD(iqsnap_entry_hdr_t, dl_carrier_hz, "double", "d");
  FLD(iqsnap_entry_hdr_t, rx_center_hz, "double", "d");
  FLD(iqsnap_entry_hdr_t, tune_offset_hz, "double", "d");
  FLD(iqsnap_entry_hdr_t, rx_gain_requested_db, "double", "d");
  FLD(iqsnap_entry_hdr_t, rx_gain_offset_db, "double", "d");
  FLD(iqsnap_entry_hdr_t, cont_fo_hz, "double", "d");
  FLD(iqsnap_entry_hdr_t, dl_doppler_hz, "double", "d");
  FLD(iqsnap_entry_hdr_t, sync_cfo_hz, "int32_t", "i");
  FLD(iqsnap_entry_hdr_t, rx_total_gain_db, "uint32_t", "I");
  FLD(iqsnap_entry_hdr_t, nid_cell, "uint32_t", "I");
  FLD(iqsnap_entry_hdr_t, card, "uint32_t", "I");
  FLD(iqsnap_entry_hdr_t, copy_tsc, "uint64_t", "Q");
  FLD(iqsnap_entry_hdr_t, tsc_first, "uint64_t", "Q");
  FLD(iqsnap_entry_hdr_t, rx_gain_applied_db, "double", "d");
  ARR(iqsnap_entry_hdr_t, rsv0, "uint8_t[]", "%zux");
  FLD(iqsnap_entry_hdr_t, slots, "iqsnap_slot_desc_t[20]", "slot_desc[20]");
  ARR(iqsnap_entry_hdr_t, rsv1, "uint8_t[]", "%zux");
  END(0);

  BEGIN(iqsnap_slot_desc_t, "\"entry + 0x100 + 64*i\"");
  FLD(iqsnap_slot_desc_t, ticks, "int64_t", "q");
  FLD(iqsnap_slot_desc_t, abs_slot, "int64_t", "q");
  FLD(iqsnap_slot_desc_t, wall_ns, "int64_t", "q");
  FLD(iqsnap_slot_desc_t, frame, "uint32_t", "I");
  FLD(iqsnap_slot_desc_t, hfn, "uint32_t", "I");
  FLD(iqsnap_slot_desc_t, slot, "uint16_t", "H");
  FLD(iqsnap_slot_desc_t, rx_slot_type, "uint8_t", "B");
  FLD(iqsnap_slot_desc_t, sflags, "uint8_t", "B");
  FLD(iqsnap_slot_desc_t, iq_shift, "int32_t", "i");
  FLD(iqsnap_slot_desc_t, len, "uint32_t", "I");
  FLD(iqsnap_slot_desc_t, offset, "uint32_t", "I");
  FLD(iqsnap_slot_desc_t, read_block_size, "int32_t", "i");
  FLD(iqsnap_slot_desc_t, rsv, "uint32_t", "I");
  FLD(iqsnap_slot_desc_t, copy_tsc, "uint64_t", "Q");
  END(1);
  printf("  },\n");

  /* spec 5.3 python blocks: start offset, struct-module format, size (checked by check_layout.py) */
  printf("  \"python_blocks\": {\n");
  printf("    \"HDR_STATIC\": {\"at\": %zu, \"size\": 512, \"fmt\": \"<QHHIIIIIIIIIQQIIIIIIIIdIIIIIIIIIIIIIIHHIQqiI64sQiIII64s128s40x\"},\n", (size_t)0);
  printf("    \"HDR_LIVE\": {\"at\": %zu, \"size\": 136, \"fmt\": \"<IIQQQQQQQQQqqQQQQQ\"},\n", offsetof(iqsnap_hdr_t, state));
  printf("    \"HB\": {\"at\": %zu, \"size\": 64, \"fmt\": \"<QQqqqIIIIq\"},\n", offsetof(iqsnap_hdr_t, hb_seq));
  printf("    \"CTL\": {\"at\": %u, \"size\": 56, \"fmt\": \"<QIIqqQqQ\"},\n", IQSNAP_CTL_OFF);
  printf("    \"ENTRY\": {\"at\": \"entry+0\", \"size\": %zu, \"fmt\": \"<QQIIQIIIIiIIIQqqqqddddddddiIIIQQd48x\"},\n", offsetof(iqsnap_entry_hdr_t, slots));
  printf("    \"SLOT\": {\"at\": \"entry+0x100+64*i\", \"size\": %zu, \"fmt\": \"<qqqIIHBBiIIiIQ\"}\n", sizeof(iqsnap_slot_desc_t));
  printf("  }\n");
  printf("}\n");
  return sig == IQSNAP_ABI_SIG_1 ? 0 : 1;
}
