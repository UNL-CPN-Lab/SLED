#!/usr/bin/env python3
"""T0.3 (C side): check iqsnap_layout.json (emitted by abi_dump.c with offsetof/sizeof) against the
spec 5.3 Python table. Stdlib only. Exit 0 = every block's format, size, offsets and field names agree.
Usage: check_layout.py [path/to/iqsnap_layout.json]"""
import json, os, struct, sys

# spec 5.3, verbatim: block -> (struct, start field, format, field names in order)
SPEC = {
    'HDR_STATIC': ('iqsnap_hdr_t', 'magic', '<QHHIIIIIIIIIQQIIIIIIIIdIIIIIIIIIIIIIIHHIQqiI64sQiIII64s128s40x',
                   'magic ver_major ver_minor endian_tag abi_sig hdr_size ctl_off entries_off entry_hdr_size slot_desc_size '
                   'n_entries n_ant entry_stride file_size cap_samples slots_per_entry sample_fmt max_slot_samples '
                   'slots_per_frame slots_per_subframe samples_per_subframe samples_per_frame sample_rate_hz numerology '
                   'threequarter_fs ofdm_symbol_size nb_prefix_samples0 nb_prefix_samples first_sym_samp n_rb_dl '
                   'first_carrier_offset ssb_start_subcarrier nb_antennas_rx period_ms dur_ms start_slot req_min_gap_ms '
                   'frame_mod frame_rem static_flags instance_id created_realtime_ns writer_pid ue_mod_id src_tag '
                   'minor_features file_gid file_mode pause_lease_ms rsv_s0 image provenance'),
    'HDR_LIVE': ('iqsnap_hdr_t', 'state', '<IIQQQQQQQQQqqQQQQQ',
                 'state rsv_live0 pub_count captures_started captures_ok captures_aborted req_accepted req_ack '
                 'n_req_deferred epoch discont_events last_disc_tick_delta last_disc_abs_delta copy_tsc_max '
                 'copy_tsc_sum clipped_slots shift_frames geom_skips'),
    'HB': ('iqsnap_hdr_t', 'hb_seq', '<QQqqqIIIIq',
           'hb_seq hb_slots hb_ticks hb_wall_ns hb_abs_slot hb_hfn hb_frame hb_slot hb_flags hb_first_ts'),
    'CTL': ('iqsnap_ctl_t', 'req_seq', '<QIIqqQqQ',
            'req_seq host_pause rsv0 reader_pid reader_hb_ns reader_cursor pause_hb_ns pause_owner'),
    'ENTRY': ('iqsnap_entry_hdr_t', 'seq', '<QQIIQIIIIiIIIQqqqqddddddddiIIIQQd48x',
              'seq pub_index status flags req_id nsamps nslots n_ant dev_type rxshift first_hfn first_frame first_slot '
              'epoch t0_ticks first_ts wall_ns_first wall_ns_last sample_rate_hz dl_carrier_hz rx_center_hz '
              'tune_offset_hz rx_gain_requested_db rx_gain_offset_db cont_fo_hz dl_doppler_hz sync_cfo_hz '
              'rx_total_gain_db nid_cell card copy_tsc tsc_first rx_gain_applied_db'),
    'SLOT': ('iqsnap_slot_desc_t', 'ticks', '<qqqIIHBBiIIiIQ',
             'ticks abs_slot wall_ns frame hfn slot rx_slot_type sflags iq_shift len offset read_block_size rsv copy_tsc'),
}
SIZES = {'HDR_STATIC': 512, 'HDR_LIVE': 136, 'HB': 64, 'CTL': 56, 'ENTRY': 256, 'SLOT': 64}
FIXED_OFFSETS = {  # every IQSNAP_OFS in iqsnap_abi.h, plus 5.1 / 5.3 anchors
    ('iqsnap_hdr_t', 'abi_sig'): 0x10, ('iqsnap_hdr_t', 'entry_stride'): 0x30, ('iqsnap_hdr_t', 'cap_samples'): 0x40,
    ('iqsnap_hdr_t', 'sample_rate_hz'): 0x60, ('iqsnap_hdr_t', 'period_ms'): 0x90, ('iqsnap_hdr_t', 'frame_mod'): 0xA0,
    ('iqsnap_hdr_t', 'instance_id'): 0xA8, ('iqsnap_hdr_t', 'src_tag'): 0xC0, ('iqsnap_hdr_t', 'minor_features'): 0x100,
    ('iqsnap_hdr_t', 'file_gid'): 0x108, ('iqsnap_hdr_t', 'pause_lease_ms'): 0x110, ('iqsnap_hdr_t', 'image'): 0x118,
    ('iqsnap_hdr_t', 'provenance'): 0x158, ('iqsnap_hdr_t', 'state'): 0x200, ('iqsnap_hdr_t', 'pub_count'): 0x208,
    ('iqsnap_hdr_t', 'req_accepted'): 0x228, ('iqsnap_hdr_t', 'req_ack'): 0x230, ('iqsnap_hdr_t', 'epoch'): 0x240,
    ('iqsnap_hdr_t', 'geom_skips'): 0x280, ('iqsnap_hdr_t', 'hb_seq'): 0x300, ('iqsnap_hdr_t', 'hb_flags'): 0x334,
    ('iqsnap_hdr_t', 'hb_first_ts'): 0x338,
    ('iqsnap_ctl_t', 'host_pause'): 0x08, ('iqsnap_ctl_t', 'reader_cursor'): 0x20, ('iqsnap_ctl_t', 'pause_hb_ns'): 0x28,
    ('iqsnap_ctl_t', 'pause_owner'): 0x30,
    ('iqsnap_entry_hdr_t', 'status'): 0x10, ('iqsnap_entry_hdr_t', 'req_id'): 0x18, ('iqsnap_entry_hdr_t', 'rxshift'): 0x30,
    ('iqsnap_entry_hdr_t', 'epoch'): 0x40, ('iqsnap_entry_hdr_t', 't0_ticks'): 0x48,
    ('iqsnap_entry_hdr_t', 'sample_rate_hz'): 0x68, ('iqsnap_entry_hdr_t', 'rx_center_hz'): 0x78,
    ('iqsnap_entry_hdr_t', 'rx_gain_requested_db'): 0x88, ('iqsnap_entry_hdr_t', 'sync_cfo_hz'): 0xA8,
    ('iqsnap_entry_hdr_t', 'tsc_first'): 0xC0, ('iqsnap_entry_hdr_t', 'rx_gain_applied_db'): 0xC8,
    ('iqsnap_entry_hdr_t', 'slots'): 0x100,
    ('iqsnap_slot_desc_t', 'slot'): 0x20, ('iqsnap_slot_desc_t', 'iq_shift'): 0x24, ('iqsnap_slot_desc_t', 'copy_tsc'): 0x38,
}


def fnv1a(s):
    h = 2166136261
    for b in s.encode():
        h = ((h ^ b) * 16777619) & 0xffffffff
    return h


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(__file__), '..', 'iqsnap_layout.json')
    d = json.load(open(path))
    bad = []
    if fnv1a(d['layout_str']) != int(d['abi_sig'], 16) or d['abi_sig'] != '0xbd96024e':
        bad.append('abi_sig mismatch: fnv1a=%#x json=%s' % (fnv1a(d['layout_str']), d['abi_sig']))
    if not d['layout_str'].startswith('OAIQSNAP/%d ' % d['constants']['VER_MAJOR']):
        bad.append('LAYOUT_STR major != VER_MAJOR')
    for sname, s in d['structs'].items():
        pos = 0
        for f in s['fields']:
            if f['offset'] != pos:
                bad.append('%s.%s at %d, expected %d (gap or overlap)' % (sname, f['name'], f['offset'], pos))
            pos = f['offset'] + f['size']
        if pos != s['size']:
            bad.append('%s fields end at %d, sizeof %d' % (sname, pos, s['size']))
    for (sname, fname), off in FIXED_OFFSETS.items():
        got = {f['name']: f['offset'] for f in d['structs'][sname]['fields']}[fname]
        if got != off:
            bad.append('%s.%s at %#x, spec %#x' % (sname, fname, got, off))
    for blk, (sname, start, fmt, names) in SPEC.items():
        names = names.split()
        if struct.calcsize(fmt) != SIZES[blk]:
            bad.append('%s calcsize %d != %d' % (blk, struct.calcsize(fmt), SIZES[blk]))
        fields = d['structs'][sname]['fields']
        i0 = [f['name'] for f in fields].index(start)
        base = fields[i0]['offset']
        got_fmt, got_names, i = '<', [], i0
        while i < len(fields) and fields[i]['offset'] - base < SIZES[blk]:
            f = fields[i]
            got_fmt += f['py'] if not f['py'].endswith('x') else ''
            if not f['py'].endswith('x') and not f['py'].startswith('slot_desc'):
                got_names.append(f['name'])
            i += 1
        # trailing explicit pad of the block, if the spec format has one
        tail = SIZES[blk] - struct.calcsize(got_fmt)
        if tail:
            got_fmt += '%dx' % tail
        if got_fmt != fmt:
            bad.append('%s format: C %s, spec %s' % (blk, got_fmt, fmt))
        if got_names != names:
            bad.append('%s names differ: C %s, spec %s' % (blk, got_names, names))
        jb = d['python_blocks'][blk]
        if jb['fmt'] != fmt or jb['size'] != SIZES[blk]:
            bad.append('%s python_blocks entry differs from spec' % blk)
    c = d['constants']
    if (c['SLOT_DL'], c['SLOT_UL'], c['SLOT_MIX']) != (1, 2, 3):
        bad.append('SLOT_TYPE codes')
    wi = d['word_index']
    want = {'Q_MAGIC': 0, 'Q_INSTANCE': 0xA8 // 8, 'Q_PUB': 0x208 // 8, 'CQ_REQ': 0, 'CI_PAUSE': 2, 'CQ_RHB': 3,
            'CQ_CUR': 4, 'CQ_PHB': 5, 'CQ_OWNER': 6}
    for k, v in want.items():
        if wi[k] != v:
            bad.append('word index %s=%d, spec %d' % (k, wi[k], v))
    g = d['default_geometry']
    if (g['cap_samples'], g['entry_stride'], g['file_size']) != (48128, 196608, 1581056):
        bad.append('default geometry %s' % g)
    for b in bad:
        print('LAYOUT FAIL:', b)
    print('check_layout: %s (%d structs, %d blocks, %d fixed offsets)' %
          ('PASS' if not bad else 'FAIL', len(d['structs']), len(SPEC), len(FIXED_OFFSETS)))
    return 1 if bad else 0


if __name__ == '__main__':
    sys.exit(main())
