# Code written by Anthropic Claude (Claude Code), direction by Avhi Biswas (2026).
"""iqsnap_layout.py: the iqsnap ring ABI v1.0, as Python. The single Python source of the layout.

Source: docs/three_slices/IQSNAP_SPEC_v1.0.md (revision 3), section 5. The C side is
executables/iqsnap_abi.h (spec 5.2). selftest/test_iq.py checks this table three ways:
  * struct.calcsize of every block (the sizes in spec 5.3);
  * a ctypes mirror of the C structs from spec 5.2 (natural x86-64 alignment, as GCC lays them out);
  * app_layer/apps/iq_streaming/ue_image/iqsnap_layout.json, printed by the C side with offsetof/sizeof.

Standard library only, Python 3.7+. Nothing here touches a file.

Rules that are not visible in the formats (spec 5.3, 13.3):
  * These formats parse COPIES only: a copy taken inside the seqlock, or a pread copy taken at attach.
  * The atomic words (magic, instance_id, seq, pub_count, hb_seq, req_ack, req_accepted, state, req_seq,
    host_pause, pause_hb_ns, pause_owner) are read and written only through native aligned 8-byte
    accesses on a memoryview cast to 'Q' (or 'I' for host_pause), using the word indices below.
"""
import struct
from collections import namedtuple

# ---------------------------------------------------------------- constants (spec 5.2)
MAGIC_BYTES = b"OAIQSNAP"
MAGIC_U64 = 0x50414E535149414F          # MAGIC_BYTES read as a little-endian u64
VER_MAJOR = 1
VER_MINOR = 0
ENDIAN_TAG = 0x01020304
PAGE = 4096
HDR_SIZE = 4096
CTL_OFF = 4096
CTL_SIZE = 4096
ENTRIES_OFF = 8192
ENTRY_HDR_SIZE = 4096
SLOT_DESC_SIZE = 64
MAX_SLOTS = 20
MAX_ANT = 4
SHIFT_PAD = 2048
MIN_ENTRIES = 2
MAX_ENTRIES = 64
FMT_CI16_LE = 1
SLOTS_OFF = 0x100                       # slot descriptors inside an entry header
ENTRY_DATA_OFF = ENTRY_HDR_SIZE         # payload starts one page into the entry

LAYOUT_STR = ("OAIQSNAP/1 le hdr=4096 ctl=4096@4096 ent=4096@8192 sd=64x20 ant<=4 pad=2048 magic@0 abi@16 "
              "stride@48 state@512 pub_count@520 req_ack@560 hb_seq@768 req_seq@C0 pause@C8 pause_hb@C40 "
              "seq@E0 status@E16 t0@E72 slots@E256 data@E4096 ci16le planar")
ABI_SIG_1 = 0xbd96024e                  # fnv1a(LAYOUT_STR), frozen for all of 1.x
KNOWN_FEATURES = 0                      # minor_features bits this reader understands (none in 1.0)
SRC_TAG = "OAIQSNAP-1.0-SRC"


def fnv1a(text):
    """32-bit FNV-1a, as iqsnap_fnv1a() in iqsnap_abi.h."""
    h = 2166136261
    for byte in text.encode("ascii"):
        h ^= byte
        h = (h * 16777619) & 0xFFFFFFFF
    return h


# header state word (hdr.state)
STATE_RUNNING, STATE_CLOSED, STATE_EXITING, STATE_ASSERTED = 1, 2, 3, 4
STATE_NAMES = {1: "RUNNING", 2: "CLOSED", 3: "EXITING", 4: "ASSERTED"}

# entry status
ENTRY_OK = 0
ENTRY_ABORTED_DISCONT = 1
ENTRY_ABORTED_SHUTDOWN = 2
ENTRY_ABORTED_GEOM = 3
ENTRY_WRITING = 0xFFFFFFFF
STATUS_NAMES = {0: "OK", 1: "ABORTED_DISCONT", 2: "ABORTED_SHUTDOWN", 3: "ABORTED_GEOM", 0xFFFFFFFF: "WRITING"}

# entry.flags
F_PERIODIC = 0x01
F_REQUESTED = 0x02
F_CFG_PENDING = 0x04
F_SHIFTED = 0x08
F_CLIPPED = 0x10
F_FIRST_IN_EPOCH = 0x20
F_LAST_SLOT = 0x40
ENTRY_FLAG_NAMES = [(F_PERIODIC, "PERIODIC"), (F_REQUESTED, "REQUESTED"), (F_CFG_PENDING, "CFG_PENDING"),
                    (F_SHIFTED, "SHIFTED"), (F_CLIPPED, "CLIPPED"), (F_FIRST_IN_EPOCH, "FIRST_IN_EPOCH"),
                    (F_LAST_SLOT, "LAST_SLOT")]

# slot_desc.sflags
SF_CFG_RECEIVED = 0x01
SF_LAST_SLOT = 0x02
SF_SHIFTED = 0x04
SF_CLIPPED = 0x08
SLOT_FLAG_NAMES = [(SF_CFG_RECEIVED, "CFG_RECEIVED"), (SF_LAST_SLOT, "LAST_SLOT"), (SF_SHIFTED, "SHIFTED"),
                   (SF_CLIPPED, "CLIPPED")]

# hdr.static_flags
SFL_MLOCK_OK = 0x01
SFL_SIGBUS_GUARD = 0x02
SFL_CONT_FO_COMP = 0x04

# slot_desc.rx_slot_type: raw OAI codes (impl_defs_nr.h:87-89). Anything else is 'UNK'.
SLOT_DL, SLOT_UL, SLOT_MIX = 1, 2, 3
SLOT_TYPE = {1: "DL", 2: "UL", 3: "MIX"}

# hdr.hb_flags
HB_CFG_RECEIVED = 0x01
HB_PAUSE_SHIFT = 1
HB_PAUSE_MASK = 0x06
HB_PAUSE_EXPIRED = 0x08

# device types (radio/COMMON/common_lib.h dev_type_t) and the int16 shift each applies (spec F6)
DEV_TYPE_NAMES = {1: "USRP B2xx", 2: "USRP X3xx", 3: "USRP N3xx", 4: "USRP X4xx", 5: "bladeRF", 6: "LMSSDR",
                  7: "Iris", 8: "none", 9: "UEDv2", 10: "rfsimulator"}

# ---------------------------------------------------------------- native word indices (spec 5.3, 13.3)
# q = memoryview(whole file).cast('Q'); cq = memoryview(ctl page).cast('Q'); ci = memoryview(ctl page).cast('I')
Q_MAGIC = 0
Q_INSTANCE = 0xA8 // 8
Q_STATE = 0x200 // 8                    # low 32 bits are hdr.state: q[Q_STATE] & 0xffffffff
Q_PUB = 0x208 // 8
Q_REQ_ACCEPTED = 0x228 // 8
Q_REQ_ACK = 0x230 // 8
Q_HB_SEQ = 0x300 // 8
CQ_REQ = 0                              # ctl.req_seq
CI_PAUSE = 2                            # ctl.host_pause (u32)
CQ_RHB = 3                              # ctl.reader_hb_ns
CQ_CUR = 4                              # ctl.reader_cursor (informational)
CQ_PHB = 5                              # ctl.pause_hb_ns (the pause lease)
CQ_OWNER = 6                            # ctl.pause_owner (host-only nonce)


# ---------------------------------------------------------------- blocks (spec 5.3)
_CODE_SIZE = {"Q": 8, "q": 8, "d": 8, "I": 4, "i": 4, "H": 2, "h": 2, "B": 1, "b": 1}


def _field_spans(fmt):
    """[(offset, size, code)] for every named field of a '<' format; 'x' padding has no field."""
    spans = []
    off = 0
    num = ""
    for ch in fmt[1:]:
        if ch.isdigit():
            num += ch
            continue
        count = int(num) if num else 1
        num = ""
        if ch == "x":
            off += count
        elif ch == "s":
            spans.append((off, count, "s"))
            off += count
        else:
            for _ in range(count):
                spans.append((off, _CODE_SIZE[ch], ch))
                off += _CODE_SIZE[ch]
    return spans


class Block(object):
    """One row of the spec 5.3 table: a little-endian format, where it sits, and its field names."""

    def __init__(self, name, at, fmt, size, fields):
        self.name = name
        self.at = at                    # offset of the block (absolute for page 0/1 blocks, entry-relative otherwise)
        self.fmt = fmt
        self.size = size
        self.fields = fields.split()
        self.struct = struct.Struct(fmt)
        if self.struct.size != size:
            raise AssertionError("%s: calcsize %d != %d" % (name, self.struct.size, size))
        spans = _field_spans(fmt)
        if len(spans) != len(self.fields):
            raise AssertionError("%s: %d fields in the format, %d names" % (name, len(spans), len(self.fields)))
        self.offsets = dict((f, s[0]) for f, s in zip(self.fields, spans))     # relative to the block
        self.sizes = dict((f, s[1]) for f, s in zip(self.fields, spans))
        self.codes = dict((f, s[2]) for f, s in zip(self.fields, spans))
        self.tuple = namedtuple(name, self.fields)

    def unpack_from(self, buf, offset=0):
        return self.tuple._make(self.struct.unpack_from(buf, offset))

    def pack(self, **values):
        """Pack with every unnamed field zero (used by mock writers and tests)."""
        vals = []
        for f in self.fields:
            v = values.pop(f, None)
            if v is None:
                v = b"" if self.codes[f] == "s" else (0.0 if self.codes[f] == "d" else 0)
            vals.append(v)
        if values:
            raise KeyError("unknown fields for %s: %s" % (self.name, sorted(values)))
        return self.struct.pack(*vals)


HDR_STATIC = Block(
    "HDR_STATIC", 0x000, "<QHHIIIIIIIIIQQIIIIIIIIdIIIIIIIIIIIIIIHHIQqiI64sQiIII64s128s40x", 512,
    "magic ver_major ver_minor endian_tag abi_sig hdr_size ctl_off entries_off entry_hdr_size slot_desc_size "
    "n_entries n_ant entry_stride file_size cap_samples slots_per_entry sample_fmt max_slot_samples "
    "slots_per_frame slots_per_subframe samples_per_subframe samples_per_frame sample_rate_hz numerology "
    "threequarter_fs ofdm_symbol_size nb_prefix_samples0 nb_prefix_samples first_sym_samp n_rb_dl "
    "first_carrier_offset ssb_start_subcarrier nb_antennas_rx period_ms dur_ms start_slot req_min_gap_ms "
    "frame_mod frame_rem static_flags instance_id created_realtime_ns writer_pid ue_mod_id src_tag "
    "minor_features file_gid file_mode pause_lease_ms rsv_s0 image provenance")
HDR_LIVE = Block(
    "HDR_LIVE", 0x200, "<IIQQQQQQQQQqqQQQQQ", 136,
    "state rsv_live0 pub_count captures_started captures_ok captures_aborted req_accepted req_ack "
    "n_req_deferred epoch discont_events last_disc_tick_delta last_disc_abs_delta copy_tsc_max copy_tsc_sum "
    "clipped_slots shift_frames geom_skips")
HB = Block(
    "HB", 0x300, "<QQqqqIIIIq", 64,
    "hb_seq hb_slots hb_ticks hb_wall_ns hb_abs_slot hb_hfn hb_frame hb_slot hb_flags hb_first_ts")
CTL = Block(
    "CTL", 0x1000, "<QIIqqQqQ", 56,
    "req_seq host_pause rsv0 reader_pid reader_hb_ns reader_cursor pause_hb_ns pause_owner")
ENTRY = Block(
    "ENTRY", 0x000, "<QQIIQIIIIiIIIQqqqqddddddddiIIIQQd48x", 256,
    "seq pub_index status flags req_id nsamps nslots n_ant dev_type rxshift first_hfn first_frame first_slot "
    "epoch t0_ticks first_ts wall_ns_first wall_ns_last sample_rate_hz dl_carrier_hz rx_center_hz "
    "tune_offset_hz rx_gain_requested_db rx_gain_offset_db cont_fo_hz dl_doppler_hz sync_cfo_hz "
    "rx_total_gain_db nid_cell card copy_tsc tsc_first rx_gain_applied_db")
SLOT = Block(
    "SLOT", SLOTS_OFF, "<qqqIIHBBiIIiIQ", 64,
    "ticks abs_slot wall_ns frame hfn slot rx_slot_type sflags iq_shift len offset read_block_size rsv copy_tsc")

BLOCKS = (HDR_STATIC, HDR_LIVE, HB, CTL, ENTRY, SLOT)

# The C structs and which blocks make them up: (block, offset of the block inside the struct).
C_STRUCTS = {
    "iqsnap_hdr_t": {"sizeof": HDR_SIZE, "blocks": [(HDR_STATIC, 0x000), (HDR_LIVE, 0x200), (HB, 0x300)]},
    "iqsnap_ctl_t": {"sizeof": CTL_SIZE, "blocks": [(CTL, 0x000)]},
    "iqsnap_entry_hdr_t": {"sizeof": ENTRY_HDR_SIZE, "blocks": [(ENTRY, 0x000)], "extra": {"slots": SLOTS_OFF}},
    "iqsnap_slot_desc_t": {"sizeof": SLOT_DESC_SIZE, "blocks": [(SLOT, 0x000)]},
}


def struct_offsets(c_name):
    """{field: offset inside the C struct} for every field the Python table names."""
    spec = C_STRUCTS[c_name]
    out = {}
    for block, base in spec["blocks"]:
        for f in block.fields:
            out[f] = base + block.offsets[f]
    out.update(spec.get("extra", {}))
    return out


def struct_sizes(c_name):
    """{field: size in bytes} for every field the Python table names (slots: the whole array)."""
    spec = C_STRUCTS[c_name]
    out = {}
    for block, _base in spec["blocks"]:
        out.update(block.sizes)
    if "slots" in spec.get("extra", {}):
        out["slots"] = MAX_SLOTS * SLOT_DESC_SIZE
    return out


# ---------------------------------------------------------------- geometry (spec 5.1)
def roundup4096(n):
    return (n + 4095) // 4096 * 4096


def cap_samples_for(nparts, max_slot_samples):
    return nparts * max_slot_samples + SHIFT_PAD


def entry_stride(n_ant, cap_samples):
    return ENTRY_HDR_SIZE + roundup4096(n_ant * cap_samples * 4)


def file_size_for(n_entries, stride):
    return ENTRIES_OFF + n_entries * stride


def entry_offset(index, n_entries, stride):
    """File offset of the entry that holds pub_index `index`."""
    return ENTRIES_OFF + (index % n_entries) * stride


# Defaults (dur 1 ms at numerology 1 -> 2 slots, 1 antenna, 8 entries): spec 5.1 and 19.
SLOT_SAMPLES_MU1 = 23040                # one slot at 46.08 Msps, 106 PRB, -E
SNAPSHOT_BYTES_1MS = 2 * SLOT_SAMPLES_MU1 * 4               # 184,320 B
DEFAULT_CAP_SAMPLES = cap_samples_for(2, SLOT_SAMPLES_MU1)  # 48,128
DEFAULT_STRIDE = entry_stride(1, DEFAULT_CAP_SAMPLES)       # 196,608
DEFAULT_FILE_SIZE = file_size_for(8, DEFAULT_STRIDE)        # 1,581,056


# ---------------------------------------------------------------- accept rules (spec 5.4)
def validate_static(h, live=None, st_size=None, st_uid=None, expected_uid=0):
    """Spec 5.4 on a pread copy. h: HDR_STATIC tuple; live: HDR_LIVE tuple (for the state word).

    Returns (kind, message): kind is None when the ring is accepted, 'version' for a major/abi mismatch
    (names both versions), 'geometry' for an inconsistent header, 'size' when file_size != st_size,
    'owner' when the file is not owned by expected_uid.
    """
    if h.magic != MAGIC_U64:
        return "magic", "magic is %016x, not OAIQSNAP" % h.magic
    if h.endian_tag != ENDIAN_TAG:
        return "version", "endian_tag %08x != %08x (big-endian writer?)" % (h.endian_tag, ENDIAN_TAG)
    if h.ver_major != VER_MAJOR or h.abi_sig != ABI_SIG_1:
        return "version", ("ring is iqsnap %d.%d abi_sig %08x; this reader is iqsnap %d.x abi_sig %08x"
                           % (h.ver_major, h.ver_minor, h.abi_sig, VER_MAJOR, ABI_SIG_1))
    fixed = (("hdr_size", HDR_SIZE), ("ctl_off", CTL_OFF), ("entries_off", ENTRIES_OFF),
             ("entry_hdr_size", ENTRY_HDR_SIZE), ("slot_desc_size", SLOT_DESC_SIZE), ("sample_fmt", FMT_CI16_LE))
    for name, want in fixed:
        if getattr(h, name) != want:
            return "geometry", "%s is %d, expected %d" % (name, getattr(h, name), want)
    if not (MIN_ENTRIES <= h.n_entries <= MAX_ENTRIES):
        return "geometry", "n_entries %d outside [%d, %d]" % (h.n_entries, MIN_ENTRIES, MAX_ENTRIES)
    if not (1 <= h.n_ant <= MAX_ANT):
        return "geometry", "n_ant %d outside [1, %d]" % (h.n_ant, MAX_ANT)
    if not (1 <= h.slots_per_entry <= MAX_SLOTS):
        return "geometry", "slots_per_entry %d outside [1, %d]" % (h.slots_per_entry, MAX_SLOTS)
    if h.cap_samples < h.slots_per_entry * h.max_slot_samples:
        return "geometry", "cap_samples %d < slots_per_entry*max_slot_samples" % h.cap_samples
    if h.entry_stride != entry_stride(h.n_ant, h.cap_samples):
        return "geometry", "entry_stride %d != %d" % (h.entry_stride, entry_stride(h.n_ant, h.cap_samples))
    if h.file_size != file_size_for(h.n_entries, h.entry_stride):
        return "geometry", "file_size %d != 8192 + n_entries*stride" % h.file_size
    if st_size is not None and h.file_size != st_size:
        return "size", "file_size %d != st_size %d" % (h.file_size, st_size)
    if live is not None and live.state not in STATE_NAMES:
        return "geometry", "state word %d not in {1,2,3,4}" % live.state
    if st_uid is not None and st_uid != expected_uid:
        return "owner", "ring owned by uid %d, expected %d" % (st_uid, expected_uid)
    return None, "ok"


# ---------------------------------------------------------------- labels
def entry_flag_names(flags):
    return [name for bit, name in ENTRY_FLAG_NAMES if flags & bit]


def slot_flag_names(sflags):
    return [name for bit, name in SLOT_FLAG_NAMES if sflags & bit]


def slot_type_label(rx_slot_type, sflags):
    """'DL'/'UL'/'MIX'/'UNK'; 'DL?' when the slot was copied before the config was received (spec 10)."""
    if not (sflags & SF_CFG_RECEIVED):
        return "DL?"
    return SLOT_TYPE.get(rx_slot_type, "UNK")


def hw_label(dev_type, rxshift):
    """SigMF core:hw, spec 14."""
    return "%s rxshift=%d" % (DEV_TYPE_NAMES.get(dev_type, "dev_type=%d" % dev_type), rxshift)


def cstr(raw):
    """A NUL-terminated char[] field as text (non-printable bytes shown as '?')."""
    raw = raw.split(b"\x00", 1)[0]
    return "".join(chr(b) if 32 <= b < 127 else "?" for b in raw)


if fnv1a(LAYOUT_STR) != ABI_SIG_1:                      # import-time guard: the string and the sig agree
    raise AssertionError("fnv1a(LAYOUT_STR) = %08x != ABI_SIG_1" % fnv1a(LAYOUT_STR))
