#!/usr/bin/env python3
# Code written by Anthropic Claude (Claude Code), direction by Avhi Biswas (2026).
"""test_iq.py: offline selftest of the IQ slice. No radio, no containers, no root, no CPU pinning.

    python3 -B app_layer/apps/iq_streaming/selftest/test_iq.py           # everything, ~15 s, mostly one core
    python3 -B app_layer/apps/iq_streaming/selftest/test_iq.py -v Layout # one class

What it covers (spec IQSNAP_SPEC_v1.0 rev 3, section 16 T2, plus the Python half of T0.3 and T0.5):
  * Layout: struct sizes, the spec 5.2 offset asserts, a ctypes mirror of the C structs, fnv1a, SLOT_TYPE vs
    impl_defs_nr.h, default geometry, and the C-printed ue_image/iqsnap_layout.json (skips LOUDLY if absent).
  * Reader, against a Python mock writer with the exact layout and protocol (odd/even seq, pub_count,
    seqlocked heartbeat, OFD write lock): delivery, torn read, lapping, abandoned odd entry, corrupt entry,
    aborted/resync flags, seqlock under load.
  * Liveness: UP, UP_NO_SYNC, STARTING/STALE_RING (mocked docker inspect), DEAD_*, DETACHED/STALE_CORRUPT
    (shrink at attach and in the consume loop), same-size refill, saved-copy refill, pub_count backwards,
    stray locks, ORPHANED -> DEAD, REPLACED.
  * Requests (handshake, abort-then-retry, deferred until resync, timeout) and pause ownership (no write by a
    non-pauser, conflict, lease expiry, release, re-apply after REPLACED).
  * Transport and server on 127.0.0.1 ephemeral ports: delivery, CRC error + resend, dedupe, reconnect with
    resend, bad meta, disk guard, retention, rebuild after restart, resume (server / state / default),
    unwritable state dir, and the CLI end to end (also under python3.9 when installed).
  * SigMF metadata, JSON 64-bit encoding (round trip through jq when installed), THP madvise, the T0.5 static
    grep, iq_read.py (numpy), the run scripts' core refusal, and a C-written ring when the C mock writer exists.

Only 127.0.0.1 and ephemeral ports are bound. Temporary files go to $TMPDIR.
"""
import ast
import contextlib
import ctypes
import fcntl
import glob
import io
import json
import mmap
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
IQ = os.path.dirname(HERE)
REPO = os.path.dirname(os.path.dirname(os.path.dirname(IQ)))   # oai-slicing/
for _p in (IQ, os.path.join(IQ, "client"), os.path.join(IQ, "server"), os.path.join(IQ, "tools")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import iqsnap_layout as L    # noqa: E402
import config_iq as C        # noqa: E402
import iq_sender as S        # noqa: E402
import iq_server as SV       # noqa: E402

try:
    import numpy as np       # noqa: E402
    import iq_read as R      # noqa: E402
except ImportError:          # iq_read needs numpy; those tests skip without it
    np = None
    R = None

UID = os.getuid()
F_OFD_SETLK = getattr(fcntl, "F_OFD_SETLK", 37)
C_JSON = os.path.join(IQ, "ue_image", "iqsnap_layout.json")
SCRATCH_C = "/tmp/claude-1000/-home-workstation-Documents-RAN-Research-scalability-730m/" \
            "52e83216-39f8-4d04-97b1-ed79988885e0/scratchpad/iq_ue"
LOGS = []


def readf(path):
    with open(path) as fh:
        return fh.read()


def jload(path):
    with open(path) as fh:
        return json.load(fh)


def quiet_logs():
    S.log = lambda m: LOGS.append("sender: " + m)
    SV.log = lambda m: LOGS.append("server: " + m)


quiet_logs()


def loud(msg):
    sys.stderr.write("\n" + "!" * 100 + "\n!!! " + msg + "\n" + "!" * 100 + "\n")
    sys.stderr.flush()


def stamp(n, nsamps):
    """Payload whose every int16 equals n & 0x7fff: a torn read that mixes two entries is visible."""
    return struct.pack("<h", n & 0x7FFF) * (2 * nsamps)


# ===================================================================================== the Python mock writer
class MockWriter(object):
    """The UE side in Python, from iqsnap_layout only: header, OFD write lock, publication protocol (spec 6.1),
    seqlocked heartbeat (spec 7.2 iqs_tick), request service and the pause lease rule."""
    FS = 46080000.0

    def __init__(self, path, n_entries=8, n_ant=1, nparts=2, slot_len=23040, spf=20, start_slot=0, frame_mod=2,
                 period_ms=1000, req_min_gap_ms=100, pause_lease_ms=5000, image="selftest-image", lock=True,
                 instance_id=None, created_ns=None, mode=0o644):
        self.path = path
        self.n, self.n_ant, self.nparts, self.slot_len, self.spf = n_entries, n_ant, nparts, slot_len, spf
        self.cap = L.cap_samples_for(nparts, slot_len)
        self.stride = L.entry_stride(n_ant, self.cap)
        self.size = L.file_size_for(n_entries, self.stride)
        self.ant_bytes = self.cap * 4
        self.instance_id = instance_id if instance_id is not None else (
            int.from_bytes(os.urandom(8), "little") | (1 << 63))          # above 2^53 on purpose (F41)
        self.pause_lease_ms = pause_lease_ms
        tmp = "%s.new.%016x" % (path, self.instance_id)
        fd = os.open(tmp, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
        if lock:
            fcntl.fcntl(fd, F_OFD_SETLK, struct.pack("hhqqi4x", fcntl.F_WRLCK, os.SEEK_SET, 0, 0, 0))
        os.fchmod(fd, mode)
        os.ftruncate(fd, self.size)                     # test harness only; the UE uses fallocate(2)
        self.fd = fd
        self.mm = mmap.mmap(fd, self.size, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE)
        self.mv = memoryview(self.mm)
        self.q = self.mv.cast("Q")
        static = dict(
            magic=0, ver_major=1, ver_minor=0, endian_tag=L.ENDIAN_TAG, abi_sig=L.ABI_SIG_1, hdr_size=4096,
            ctl_off=4096, entries_off=8192, entry_hdr_size=4096, slot_desc_size=64, n_entries=n_entries, n_ant=n_ant,
            entry_stride=self.stride, file_size=self.size, cap_samples=self.cap, slots_per_entry=nparts, sample_fmt=1,
            max_slot_samples=slot_len, slots_per_frame=spf, slots_per_subframe=2, samples_per_subframe=2 * slot_len,
            samples_per_frame=spf * slot_len, sample_rate_hz=self.FS, numerology=1, threequarter_fs=1,
            ofdm_symbol_size=1536, nb_prefix_samples0=132, nb_prefix_samples=108, first_sym_samp=1668, n_rb_dl=106,
            first_carrier_offset=900, ssb_start_subcarrier=516, nb_antennas_rx=n_ant, period_ms=period_ms,
            dur_ms=max(1, nparts // 2), start_slot=start_slot, req_min_gap_ms=req_min_gap_ms, frame_mod=frame_mod,
            frame_rem=0, static_flags=L.SFL_MLOCK_OK | L.SFL_SIGBUS_GUARD, instance_id=self.instance_id,
            created_realtime_ns=created_ns if created_ns is not None else time.time_ns(), writer_pid=os.getpid(),
            ue_mod_id=0, src_tag=L.SRC_TAG.encode(), minor_features=0, file_gid=-1, file_mode=mode,
            pause_lease_ms=pause_lease_ms, rsv_s0=0, image=image.encode(),
            provenance=b"selftest;UL_OWNER_OCCUPANCY=unset;DL_PDU_GUARD=unset")
        L.HDR_STATIC.struct.pack_into(self.mv, 0, *[static[f] for f in L.HDR_STATIC.fields])
        self.live = dict((f, 0) for f in L.HDR_LIVE.fields)
        self.live["state"] = L.STATE_RUNNING
        self._put_live()
        self.q[L.Q_MAGIC] = L.MAGIC_U64                 # magic last, then rename (spec 8.2 steps 11-12)
        os.rename(tmp, path)
        self.next_n = 0
        self.hb_seq = 0
        self.hb_slots = 0
        self.ticks = 0
        self.abs_slot = 0
        self.frame = 0
        self.slot = 0
        self.hfn = 0
        self.first_ts = 123456
        self.tsc = (1 << 62) + 1000                     # absolute TSC above 2^53 on purpose (F41)
        self.served = 0
        self.epoch = 1
        self.fresh = True
        self.e = None
        self.cfg = True

    # -- helpers
    def _put_live(self):
        L.HDR_LIVE.struct.pack_into(self.mv, L.HDR_LIVE.at, *[self.live[f] for f in L.HDR_LIVE.fields])

    def _bump(self, field, value=None):
        self.live[field] = self.live[field] + 1 if value is None else value
        off = L.HDR_LIVE.at + L.HDR_LIVE.offsets[field]
        struct.pack_into("<" + L.HDR_LIVE.codes[field], self.mv, off, self.live[field])

    def ctl_req(self):
        return self.q[L.CTL_OFF // 8]

    def pause_honoured(self, wall_ns):
        raw = self.q[(L.CTL_OFF + 8) // 8] & 0xFFFFFFFF
        phb = self.q[(L.CTL_OFF + 0x28) // 8]
        lease = self.pause_lease_ms * 1000000
        leased = (wall_ns - phb + S.NS) % (1 << 64) <= lease + S.NS
        return (raw if leased else 0), bool(raw and not leased)

    def heartbeat(self):
        now = time.time_ns()
        level, expired = self.pause_honoured(now)
        flags = (L.HB_CFG_RECEIVED if self.cfg else 0) | (min(level, 2) << L.HB_PAUSE_SHIFT) | \
            (L.HB_PAUSE_EXPIRED if expired else 0)
        self.hb_seq += 1
        self.hb_slots += 1
        L.HB.struct.pack_into(self.mv, L.HB.at, self.hb_seq, self.hb_slots, self.ticks, now, self.abs_slot,
                              self.hfn, self.frame, self.slot, flags, self.first_ts)
        self.hb_seq += 1
        self.q[L.Q_HB_SEQ] = self.hb_seq

    def _advance(self, n):
        self.ticks += n
        self.abs_slot += 1
        self.slot += 1
        if self.slot == self.spf:
            self.slot = 0
            self.frame = (self.frame + 1) % 1024
            if self.frame == 0:
                self.hfn += 1

    def tick(self, slots=1):
        for _ in range(slots):
            self.heartbeat()
            self._advance(self.slot_len)

    # -- publication protocol (spec 6.1)
    def entry_base(self, n):
        return L.entry_offset(n, self.n, self.stride)

    def open(self, flags=L.F_PERIODIC, req_id=0):
        n = self.next_n
        base = self.entry_base(n)
        self.q[base // 8] = 2 * n + 1                          # odd first
        now = time.time_ns()
        if self.fresh:
            flags |= L.F_FIRST_IN_EPOCH
            self.fresh = False
        self.tsc += 3000000000
        e = dict((f, 0) for f in L.ENTRY.fields)
        e.update(seq=2 * n + 1, pub_index=n, status=L.ENTRY_WRITING, flags=flags, req_id=req_id, n_ant=self.n_ant,
                 dev_type=2, rxshift=2, first_hfn=self.hfn, first_frame=self.frame, first_slot=self.slot,
                 epoch=self.epoch, t0_ticks=self.ticks, first_ts=self.first_ts, wall_ns_first=now, wall_ns_last=now,
                 sample_rate_hz=self.FS, dl_carrier_hz=5508.3e6, rx_center_hz=5508.3e6, tune_offset_hz=25e6,
                 rx_gain_requested_db=85.0, rx_gain_offset_db=77.0, cont_fo_hz=0.0, dl_doppler_hz=0.0,
                 sync_cfo_hz=-1234, rx_total_gain_db=85, nid_cell=0, card=0, copy_tsc=0, tsc_first=self.tsc,
                 rx_gain_applied_db=8.0)
        L.ENTRY.struct.pack_into(self.mv, base, *[e[f] for f in L.ENTRY.fields])
        self.e = {"n": n, "base": base, "i": 0, "off": 0, "flags": flags, "req_id": req_id, "wall": now}
        self._bump("captures_started")
        if req_id:
            self._bump("req_accepted", req_id)
        return n

    def add_slot(self, payload=None, rx_slot_type=L.SLOT_DL, cfg=True, iq_shift=0, nsamps=None):
        e = self.e
        n = nsamps if nsamps is not None else self.slot_len - iq_shift
        if payload is None:
            payload = stamp(e["n"], n)
        if isinstance(payload, bytes):
            payload = [payload] * self.n_ant
        d0 = e["base"] + L.ENTRY_DATA_OFF + e["off"] * 4
        for a in range(self.n_ant):
            self.mv[d0 + a * self.ant_bytes: d0 + a * self.ant_bytes + n * 4] = payload[a]
        sflags = (L.SF_CFG_RECEIVED if cfg else 0) | (L.SF_LAST_SLOT if self.slot == self.spf - 1 else 0) | \
            (L.SF_SHIFTED if iq_shift else 0)
        now = time.time_ns()
        L.SLOT.struct.pack_into(self.mv, e["base"] + L.SLOTS_OFF + 64 * e["i"], self.ticks, self.abs_slot, now,
                                self.frame, self.hfn, self.slot, rx_slot_type, sflags, iq_shift, n, e["off"],
                                self.slot_len, 0, 1500)
        if not cfg:
            e["flags"] |= L.F_CFG_PENDING
        e["off"] += n
        e["i"] += 1
        e["wall"] = now
        self.heartbeat()
        self._advance(n)

    def publish(self, status=L.ENTRY_OK, pub_index=None):
        e = self.e
        base = e["base"]
        o = L.ENTRY.offsets
        struct.pack_into("<II", self.mv, base + o["status"], status, e["flags"])
        struct.pack_into("<II", self.mv, base + o["nsamps"], e["off"], e["i"])
        struct.pack_into("<q", self.mv, base + o["wall_ns_last"], e["wall"])
        if pub_index is not None:                               # corrupt-entry injection only
            struct.pack_into("<Q", self.mv, base + o["pub_index"], pub_index)
        self.q[base // 8] = 2 * e["n"] + 2                    # even
        self.next_n = e["n"] + 1
        self.q[L.Q_PUB] = self.next_n                         # then pub_count
        self.live["pub_count"] = self.next_n
        if status == L.ENTRY_OK:
            self._bump("captures_ok")
            if e["req_id"]:
                self.served = e["req_id"]
                self.q[L.Q_REQ_ACK] = e["req_id"]
        else:
            self._bump("captures_aborted")
        self.e = None
        return e["n"]

    def capture(self, flags=L.F_PERIODIC, status=L.ENTRY_OK, req_id=0, payloads=None, types=None, cfg=True):
        self.open(flags, req_id)
        for i in range(self.nparts):
            self.add_slot(payloads[i] if payloads else None, types[i] if types else L.SLOT_DL, cfg)
        return self.publish(status)

    def discontinuity(self):
        """A resync: the open entry (if any) is published ABORTED_DISCONT, epoch++, next capture FIRST_IN_EPOCH."""
        self.epoch += 1
        self._bump("epoch", self.epoch)
        self._bump("discont_events")
        self.fresh = True
        if self.e is not None:
            self.publish(L.ENTRY_ABORTED_DISCONT)

    def serve_request(self, status=L.ENTRY_OK):
        req = self.ctl_req()
        if req and req != self.served:
            return self.capture(L.F_REQUESTED, status, req_id=req)
        return None

    def set_state(self, state):
        self._bump("state", state)

    def close(self, state=None):
        if state is not None:
            self.set_state(state)
        self.release()

    def release(self):
        """Drop the mapping and the fd (and with it the OFD write lock): what SIGKILL does."""
        if self.mm is None:
            return
        self.q.release()
        self.mv.release()
        self.mm.close()
        os.close(self.fd)
        self.mm = None


# ===================================================================================== fixtures
class Base(unittest.TestCase):
    def setUp(self):
        LOGS[:] = []
        self.tmp = tempfile.mkdtemp(prefix="iqtest.")
        self.ring_dir = os.path.join(self.tmp, "iqsnap", "ue")
        os.makedirs(self.ring_dir, mode=0o755)
        os.chmod(os.path.join(self.tmp, "iqsnap"), 0o755)
        self.path = os.path.join(self.ring_dir, "iqsnap.ring")
        self.writers = []
        self.rings = []

    def tearDown(self):
        for r in self.rings:
            if r.attached:
                r.detach("CLOSED")
        for w in self.writers:
            w.release()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def writer(self, **kw):
        w = MockWriter(self.path, **kw)
        self.writers.append(w)
        return w

    def ring(self, **kw):
        kw.setdefault("expected_uid", UID)
        kw.setdefault("use_docker", False)
        r = S.Ring(self.path, **kw)
        self.rings.append(r)
        return r

    def attached(self, cur=0, **kw):
        r = self.ring(**kw)
        self.assertTrue(r.attach(), "attach failed: %s %s" % (r.state, r.attach_note))
        if r.cur is None:
            r.cur = cur
        return r


def collect(ring):
    got = []
    ring.consume(got.append)
    return got


# ===================================================================================== layout (T0.3, Python side)
class Layout(unittest.TestCase):
    def test_block_sizes(self):
        for blk, size in ((L.HDR_STATIC, 512), (L.HDR_LIVE, 136), (L.HB, 64), (L.CTL, 56), (L.ENTRY, 256),
                          (L.SLOT, 64)):
            self.assertEqual(struct.calcsize(blk.fmt), size, blk.name)
        self.assertEqual(L.HDR_LIVE.at + L.HDR_LIVE.size, 0x288)
        self.assertEqual(L.ENTRY.offsets["rx_gain_applied_db"] + 8, 0xD0)

    def test_spec_5_2_static_asserts(self):
        hdr, ctl = L.struct_offsets("iqsnap_hdr_t"), L.struct_offsets("iqsnap_ctl_t")
        ent, sd = L.struct_offsets("iqsnap_entry_hdr_t"), L.struct_offsets("iqsnap_slot_desc_t")
        want = [(hdr, "abi_sig", 0x10), (hdr, "entry_stride", 0x30), (hdr, "cap_samples", 0x40),
                (hdr, "sample_rate_hz", 0x60), (hdr, "period_ms", 0x90), (hdr, "frame_mod", 0xA0),
                (hdr, "instance_id", 0xA8), (hdr, "src_tag", 0xC0), (hdr, "minor_features", 0x100),
                (hdr, "file_gid", 0x108), (hdr, "pause_lease_ms", 0x110), (hdr, "image", 0x118),
                (hdr, "provenance", 0x158), (hdr, "state", 0x200), (hdr, "pub_count", 0x208),
                (hdr, "req_accepted", 0x228), (hdr, "req_ack", 0x230), (hdr, "epoch", 0x240),
                (hdr, "geom_skips", 0x280), (hdr, "hb_seq", 0x300), (hdr, "hb_flags", 0x334),
                (hdr, "hb_first_ts", 0x338), (ctl, "host_pause", 0x08), (ctl, "reader_cursor", 0x20),
                (ctl, "pause_hb_ns", 0x28), (ctl, "pause_owner", 0x30), (ent, "status", 0x10), (ent, "req_id", 0x18),
                (ent, "rxshift", 0x30), (ent, "epoch", 0x40), (ent, "t0_ticks", 0x48), (ent, "sample_rate_hz", 0x68),
                (ent, "rx_center_hz", 0x78), (ent, "rx_gain_requested_db", 0x88), (ent, "sync_cfo_hz", 0xA8),
                (ent, "tsc_first", 0xC0), (ent, "rx_gain_applied_db", 0xC8), (ent, "slots", 0x100),
                (sd, "slot", 0x20), (sd, "iq_shift", 0x24), (sd, "copy_tsc", 0x38)]
        for table, field, off in want:
            self.assertEqual(table[field], off, field)

    def test_word_indices(self):
        self.assertEqual((L.Q_MAGIC, L.Q_INSTANCE, L.Q_PUB, L.Q_STATE, L.Q_REQ_ACCEPTED, L.Q_REQ_ACK, L.Q_HB_SEQ),
                         (0, 0xA8 // 8, 0x208 // 8, 0x200 // 8, 0x228 // 8, 0x230 // 8, 0x300 // 8))
        ctl = L.struct_offsets("iqsnap_ctl_t")
        self.assertEqual(L.CQ_REQ * 8, ctl["req_seq"])
        self.assertEqual(L.CI_PAUSE * 4, ctl["host_pause"])
        self.assertEqual(L.CQ_RHB * 8, ctl["reader_hb_ns"])
        self.assertEqual(L.CQ_CUR * 8, ctl["reader_cursor"])
        self.assertEqual(L.CQ_PHB * 8, ctl["pause_hb_ns"])
        self.assertEqual(L.CQ_OWNER * 8, ctl["pause_owner"])
        self.assertEqual(struct.unpack("<Q", L.MAGIC_BYTES)[0], L.MAGIC_U64)

    def test_ctypes_mirror_of_c_structs(self):
        """spec 5.2 transcribed as ctypes (natural x86-64 alignment = GCC's), compared field by field."""
        u8, u16, u32, u64 = ctypes.c_uint8, ctypes.c_uint16, ctypes.c_uint32, ctypes.c_uint64
        i32, i64, f64, ch = ctypes.c_int32, ctypes.c_int64, ctypes.c_double, ctypes.c_char

        class SlotDesc(ctypes.Structure):
            _fields_ = [("ticks", i64), ("abs_slot", i64), ("wall_ns", i64), ("frame", u32), ("hfn", u32),
                        ("slot", u16), ("rx_slot_type", u8), ("sflags", u8), ("iq_shift", i32), ("len", u32),
                        ("offset", u32), ("read_block_size", i32), ("rsv", u32), ("copy_tsc", u64)]

        class EntryHdr(ctypes.Structure):
            _fields_ = [("seq", u64), ("pub_index", u64), ("status", u32), ("flags", u32), ("req_id", u64),
                        ("nsamps", u32), ("nslots", u32), ("n_ant", u32), ("dev_type", u32), ("rxshift", i32),
                        ("first_hfn", u32), ("first_frame", u32), ("first_slot", u32), ("epoch", u64),
                        ("t0_ticks", i64), ("first_ts", i64), ("wall_ns_first", i64), ("wall_ns_last", i64),
                        ("sample_rate_hz", f64), ("dl_carrier_hz", f64), ("rx_center_hz", f64),
                        ("tune_offset_hz", f64), ("rx_gain_requested_db", f64), ("rx_gain_offset_db", f64),
                        ("cont_fo_hz", f64), ("dl_doppler_hz", f64), ("sync_cfo_hz", i32),
                        ("rx_total_gain_db", u32), ("nid_cell", u32), ("card", u32), ("copy_tsc", u64),
                        ("tsc_first", u64), ("rx_gain_applied_db", f64), ("rsv0", u8 * (0x100 - 0xD0)),
                        ("slots", SlotDesc * 20), ("rsv1", u8 * (4096 - 0x600))]

        hdr_fields = [("magic", u64), ("ver_major", u16), ("ver_minor", u16), ("endian_tag", u32)]
        hdr_fields += [(n, u32) for n in "abi_sig hdr_size ctl_off entries_off entry_hdr_size slot_desc_size "
                       "n_entries n_ant".split()]
        hdr_fields += [("entry_stride", u64), ("file_size", u64)]
        hdr_fields += [(n, u32) for n in "cap_samples slots_per_entry sample_fmt max_slot_samples slots_per_frame "
                       "slots_per_subframe samples_per_subframe samples_per_frame".split()]
        hdr_fields += [("sample_rate_hz", f64)]
        hdr_fields += [(n, u32) for n in "numerology threequarter_fs ofdm_symbol_size nb_prefix_samples0 "
                       "nb_prefix_samples first_sym_samp n_rb_dl first_carrier_offset ssb_start_subcarrier "
                       "nb_antennas_rx period_ms dur_ms start_slot req_min_gap_ms".split()]
        hdr_fields += [("frame_mod", u16), ("frame_rem", u16), ("static_flags", u32), ("instance_id", u64),
                       ("created_realtime_ns", i64), ("writer_pid", i32), ("ue_mod_id", u32), ("src_tag", ch * 64),
                       ("minor_features", u64), ("file_gid", i32), ("file_mode", u32), ("pause_lease_ms", u32),
                       ("rsv_s0", u32), ("image", ch * 64), ("provenance", ch * 128), ("rsv_static", u8 * (0x200 - 0x1D8)),
                       ("state", u32), ("rsv_live0", u32)]
        hdr_fields += [(n, u64) for n in "pub_count captures_started captures_ok captures_aborted req_accepted "
                       "req_ack n_req_deferred epoch discont_events".split()]
        hdr_fields += [("last_disc_tick_delta", i64), ("last_disc_abs_delta", i64)]
        hdr_fields += [(n, u64) for n in "copy_tsc_max copy_tsc_sum clipped_slots shift_frames geom_skips".split()]
        hdr_fields += [("rsv_live", u8 * (0x300 - 0x288)), ("hb_seq", u64), ("hb_slots", u64), ("hb_ticks", i64),
                       ("hb_wall_ns", i64), ("hb_abs_slot", i64), ("hb_hfn", u32), ("hb_frame", u32),
                       ("hb_slot", u32), ("hb_flags", u32), ("hb_first_ts", i64), ("rsv_hb", u8 * (4096 - 0x340))]

        class Hdr(ctypes.Structure):
            _fields_ = hdr_fields

        class Ctl(ctypes.Structure):
            _fields_ = [("req_seq", u64), ("host_pause", u32), ("rsv0", u32), ("reader_pid", i64),
                        ("reader_hb_ns", i64), ("reader_cursor", u64), ("pause_hb_ns", i64), ("pause_owner", u64),
                        ("rsv", u8 * (4096 - 0x38))]

        for cname, ct in (("iqsnap_hdr_t", Hdr), ("iqsnap_ctl_t", Ctl), ("iqsnap_entry_hdr_t", EntryHdr),
                          ("iqsnap_slot_desc_t", SlotDesc)):
            self.assertEqual(ctypes.sizeof(ct), L.C_STRUCTS[cname]["sizeof"], cname)
            py = L.struct_offsets(cname)
            sizes = L.struct_sizes(cname)
            for f, _t in ct._fields_:
                if f.startswith("rsv") and f not in py:
                    continue                                    # padding: not a Python field
                self.assertIn(f, py, "%s.%s missing from the Python table" % (cname, f))
                self.assertEqual(getattr(ct, f).offset, py[f], "%s.%s offset" % (cname, f))
                self.assertEqual(getattr(ct, f).size, sizes[f], "%s.%s size" % (cname, f))
            names = set(f for f, _t in ct._fields_)
            for f in py:
                self.assertIn(f, names, "%s.%s is in the Python table but not in the C struct" % (cname, f))

    def test_abi_sig_and_constants(self):
        self.assertEqual(L.fnv1a(L.LAYOUT_STR), L.ABI_SIG_1)
        self.assertEqual(L.fnv1a("OAIQSNAP/1"), L.fnv1a("OAIQSNAP/1"))
        self.assertTrue(L.LAYOUT_STR.startswith("OAIQSNAP/%d " % L.VER_MAJOR))
        self.assertEqual(L.DEFAULT_CAP_SAMPLES, 48128)
        self.assertEqual(L.DEFAULT_STRIDE, 196608)
        self.assertEqual(L.DEFAULT_FILE_SIZE, 1581056)
        self.assertEqual(L.SNAPSHOT_BYTES_1MS, 184320)
        cap10 = L.cap_samples_for(20, 23040)
        self.assertEqual(L.entry_stride(1, cap10), 1855488)
        self.assertEqual(L.file_size_for(8, L.entry_stride(1, cap10)), 14852096)
        nparts = C.EXPECT_DUR_MS * 2                                   # 30 kHz: 2 slots per ms
        stride = L.entry_stride(1, L.cap_samples_for(nparts, L.SLOT_SAMPLES_MU1))
        self.assertEqual(C.EXPECT_RING_BYTES, L.file_size_for(8, stride))
        self.assertEqual(C.EXPECT_SNAPSHOT_BYTES, nparts * L.SLOT_SAMPLES_MU1 * 4)
        self.assertEqual(L.file_size_for(8, L.DEFAULT_STRIDE), L.DEFAULT_FILE_SIZE)
        self.assertIn("--iqsnap.dur_ms %d " % C.EXPECT_DUR_MS, C.IQSNAP_FLAGS)
        self.assertIn("--iqsnap.period_ms %d " % C.EXPECT_PERIOD_MS, C.IQSNAP_FLAGS)
        self.assertAlmostEqual(C.EXPECT_RATE_MBIT_S, C.EXPECT_SNAPSHOT_BYTES * 8e-3 / C.EXPECT_PERIOD_MS, places=6)

    def test_slot_type_matches_oai_header(self):
        """T0.3: SLOT_TYPE equals NR_DOWNLINK/UPLINK/MIXED_SLOT in impl_defs_nr.h."""
        hdr = os.path.join(REPO, "ran", "as-built", "openairinterface5g", "openair1", "PHY", "impl_defs_nr.h")
        if not os.path.exists(hdr):
            self.skipTest("impl_defs_nr.h not in this checkout")
        text = readf(hdr)
        got = {}
        for name, label in (("NR_DOWNLINK_SLOT", "DL"), ("NR_UPLINK_SLOT", "UL"), ("NR_MIXED_SLOT", "MIX")):
            m = re.search(r"#define\s+%s\s+\((0x[0-9A-Fa-f]+)\)" % name, text)
            got[int(m.group(1), 16)] = label
        self.assertEqual(got, L.SLOT_TYPE)
        self.assertEqual(L.slot_type_label(7, L.SF_CFG_RECEIVED), "UNK")
        self.assertEqual(L.slot_type_label(1, 0), "DL?")

    def test_c_layout_json(self):
        """T0.3: the C side's offsetof/sizeof dump (ue_image/iqsnap_layout.json) equals iqsnap_layout.py."""
        if not os.path.exists(C_JSON):
            loud("C-LAYOUT CROSS-CHECK SKIPPED: %s does not exist (the C side has not produced it)" % C_JSON)
            self.skipTest("C layout JSON missing: " + C_JSON)
        d = jload(C_JSON)
        self.assertEqual(int(str(d["abi_sig"]), 16), L.ABI_SIG_1)
        self.assertEqual(d["layout_str"], L.LAYOUT_STR)
        self.assertEqual(int(str(d["magic_u64"]), 16), L.MAGIC_U64)
        self.assertEqual(d.get("endianness", "little"), "little")
        checked = 0
        for cname in L.C_STRUCTS:
            cs = d["structs"][cname]
            self.assertEqual(cs["size"], L.C_STRUCTS[cname]["sizeof"], cname + " sizeof")
            py, sizes = L.struct_offsets(cname), L.struct_sizes(cname)
            cnames = set()
            for f in cs["fields"]:
                cnames.add(f["name"])
                if f["name"] not in py:
                    self.assertTrue(f["name"].startswith("rsv"), "%s.%s (C) has no Python field" % (cname, f["name"]))
                    continue
                self.assertEqual(f["offset"], py[f["name"]], "%s.%s offset (C %d, Python %d)"
                                 % (cname, f["name"], f["offset"], py[f["name"]]))
                self.assertEqual(f["size"], sizes[f["name"]], "%s.%s size" % (cname, f["name"]))
                checked += 1
            for f in py:
                self.assertIn(f, cnames, "%s.%s (Python) not in the C dump" % (cname, f))
        for blk in L.BLOCKS:
            pb = d["python_blocks"][blk.name]
            self.assertEqual(pb["fmt"], blk.fmt, blk.name)
            self.assertEqual(pb["size"], blk.size, blk.name)
            if isinstance(pb["at"], int):
                self.assertEqual(pb["at"], blk.at, blk.name)
        for k, v in d["word_index"].items():
            self.assertEqual(getattr(L, k), v, k)
        consts = d["constants"]
        for k, v in consts.items():
            if hasattr(L, k) and not k.endswith("_HEX"):
                self.assertEqual(getattr(L, k), v, k)
        self.assertEqual(int(str(consts.get("FEATURES_1_0", "0x0")), 16), L.KNOWN_FEATURES)
        g = d.get("default_geometry", {})
        if g:
            self.assertEqual(g["cap_samples"], L.DEFAULT_CAP_SAMPLES)
            self.assertEqual(g["entry_stride"], L.DEFAULT_STRIDE)
            self.assertEqual(g["file_size"], L.DEFAULT_FILE_SIZE)
        self.assertGreater(checked, 120)
        sys.stderr.write("\n  [C layout JSON cross-check ran: %d fields, compiler %s]\n" % (checked, d.get("compiler")))


# ===================================================================================== reader (6.2, 13.2-13.4)
class Reader(Base):
    def test_attach_and_deliver(self):
        w = self.writer()
        w.tick(5)
        for _ in range(3):
            w.capture()
        r = self.attached(cur=0)
        self.assertEqual(r.state, "ATTACHED")
        got = collect(r)
        self.assertEqual([s.pub_index for s in got], [0, 1, 2])
        self.assertEqual(r.read_ok, 3)
        self.assertEqual((r.lost, r.torn, r.corrupt), (0, 0, 0))
        for s in got:
            self.assertEqual(len(s.data), 1)
            self.assertEqual(len(s.data[0]), 2 * 23040 * 4)
            self.assertEqual(s.data[0], stamp(s.pub_index, 2 * 23040))
            self.assertEqual(s.eh.nslots, 2)
            self.assertEqual([d.offset for d in s.sd], [0, 23040])
            self.assertEqual(s.sd[1].ticks, s.eh.t0_ticks + 23040)
        self.assertTrue(got[0].eh.flags & L.F_FIRST_IN_EPOCH)
        self.assertFalse(got[1].eh.flags & L.F_FIRST_IN_EPOCH)

    def test_torn_read_detected(self):
        """The writer laps entry k while the reader is copying it: s2 != s1, counted torn, not delivered."""
        w = self.writer(n_entries=2, slot_len=1024)
        w.capture()
        w.capture()
        r = self.attached(cur=0)
        fired = []

        def hook(k):
            if not fired:
                fired.append(k)
                w.open()                               # entry k+N starts: odd seq lands in k's slot
        r.test_hook = hook
        got = collect(r)
        self.assertEqual(r.torn, 1)
        self.assertEqual([s.pub_index for s in got], [1])

    def test_wrap_and_loss(self):
        w = self.writer(n_entries=4, slot_len=512)
        r = self.attached(cur=0)
        for _ in range(9):                             # reader stalled while 9 > N are published
            w.capture()
        got = collect(r)
        self.assertEqual(r.lost, 5)                    # 9 - 4: the gap
        self.assertEqual([s.pub_index for s in got], [5, 6, 7, 8])
        for s in got:
            self.assertEqual(s.data[0], stamp(s.pub_index, 1024))
        w.capture()
        self.assertEqual([s.pub_index for s in collect(r)], [9])

    def test_from_oldest_no_spurious_loss(self):
        w = self.writer(n_entries=8, slot_len=512)
        for _ in range(3):
            w.capture()
        cur, src = S.choose_cursor(3, 8, w.instance_id, None, None, None, True)
        self.assertEqual((cur, src), (0, "default"))
        r = self.attached(cur=cur)
        self.assertEqual(len(collect(r)), 3)
        self.assertEqual(r.lost, 0)
        self.assertEqual(S.choose_cursor(3, 8, 1, None, None, None, False), (3, "default"))

    def test_abandoned_odd_entry_never_read_never_spins(self):
        w = self.writer(slot_len=512)
        w.capture()
        w.open()                                       # stays odd forever (UE unsynced / died mid-capture)
        w.add_slot()
        r = self.attached(cur=0)
        t0 = time.process_time()
        for _ in range(200):
            collect(r)
        self.assertEqual(r.read_ok, 1)
        self.assertEqual(r.cur, 1)
        self.assertLess(time.process_time() - t0, 0.5)

    def test_corrupt_entry_counted(self):
        w = self.writer(slot_len=512)
        w.open()
        w.add_slot()
        w.add_slot()
        w.publish(pub_index=77)                        # a writer bug: pub_index != k
        r = self.attached(cur=0)
        self.assertEqual(collect(r), [])
        self.assertEqual(r.corrupt, 1)

    def test_aborted_and_resync_flags(self):
        w = self.writer(slot_len=512)
        w.capture()
        w.open()
        w.add_slot()
        w.discontinuity()                              # ABORTED_DISCONT published at the first synced slot
        w.capture()                                    # FIRST_IN_EPOCH
        r = self.attached(cur=0)
        got = collect(r)
        self.assertEqual([s.pub_index for s in got], [0, 2])
        self.assertEqual(r.aborted[L.ENTRY_ABORTED_DISCONT], 1)
        self.assertTrue(got[1].eh.flags & L.F_FIRST_IN_EPOCH)
        self.assertEqual(got[1].eh.epoch, 2)
        r2 = self.attached(cur=0, send_aborted=True)
        got2 = collect(r2)
        self.assertEqual([s.pub_index for s in got2], [0, 1, 2])
        self.assertEqual(got2[1].eh.status, L.ENTRY_ABORTED_DISCONT)
        self.assertEqual(got2[1].eh.nslots, 1)

    def test_seqlock_under_load(self):
        """T1.4/T2: a writer thread at full rate, small ring: 0 inconsistent entries accepted, and torn+lost > 0."""
        w = self.writer(n_entries=2, slot_len=256)
        r = self.attached(cur=0)
        bad = []
        good = [0]

        def deliver(s):
            if s.data[0] != stamp(s.pub_index, 512) or s.eh.pub_index != s.pub_index:
                bad.append(s.pub_index)
            good[0] += 1
        stop = threading.Event()

        def run_writer():
            while not stop.is_set():
                w.capture()
        old = sys.getswitchinterval()
        sys.setswitchinterval(1e-5)
        try:
            t = threading.Thread(target=run_writer)
            t.start()
            end = time.monotonic() + 1.0
            while time.monotonic() < end:
                r.consume(deliver)
            stop.set()
            t.join()
        finally:
            sys.setswitchinterval(old)
        self.assertEqual(bad, [])
        self.assertGreater(good[0], 10)
        self.assertGreater(r.torn + r.lost, 0, "detection never ran")
        self.assertEqual(r.corrupt, 0)

    def test_refuses_bad_dirs_and_versions(self):
        w = self.writer()
        os.chmod(self.ring_dir, 0o777)
        r = self.ring()
        self.assertFalse(r.attach())
        self.assertEqual(r.state, "REFUSED")
        os.chmod(self.ring_dir, 0o755)
        r2 = self.ring(expected_uid=0 if UID else 12345)          # ring not owned by the expected uid
        self.assertFalse(r2.attach())
        self.assertEqual(r2.state, "REFUSED")
        struct.pack_into("<H", w.mv, 8, 2)                          # ver_major 2
        r3 = self.ring()
        self.assertFalse(r3.attach())
        self.assertIn("iqsnap 2.0", r3.attach_note)
        self.assertIn("this reader is iqsnap 1.x", r3.attach_note)

    def test_missing_ring(self):
        r = self.ring()
        self.assertFalse(r.attach())
        self.assertEqual(r.state, "MISSING")


# ===================================================================================== liveness (13.5)
class Liveness(Base):
    def up_ring(self, w, **kw):
        r = self.attached(cur=0, **kw)
        r.consume(lambda s: None)
        w.tick()
        r.liveness(lambda s: None)
        return r

    def test_up_then_no_sync_then_dead(self):
        w = self.writer(slot_len=512)
        w.tick()
        r = self.up_ring(w)
        self.assertEqual(r.state, "UP")
        r.last_hb_change = time.monotonic() - 5             # heartbeat frozen, lock still held
        r.liveness(lambda s: None)
        self.assertEqual(r.state, "UP_NO_SYNC")
        w.close(L.STATE_CLOSED)
        r.liveness(lambda s: None)
        self.assertEqual(r.state, "DEAD_CLEAN")

    def test_dead_states_by_state_word(self):
        for word, want in ((L.STATE_RUNNING, "DEAD_KILLED"), (L.STATE_ASSERTED, "DEAD_ASSERT"),
                           (L.STATE_EXITING, "DEAD_EXIT")):
            w = MockWriter(self.path, slot_len=512)
            self.writers.append(w)
            r = self.attached(cur=0)
            w.close(word)
            r.liveness(lambda s: None)
            self.assertEqual(r.state, want)
            r.detach("CLOSED")
            os.remove(self.path)

    def test_starting_and_stale_ring(self):
        w = self.writer(slot_len=512, created_ns=time.time_ns() - 3600 * S.NS)
        w.release()                                     # an old ring, no writer

        def fmt(ns):
            return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ns // S.NS)) + ".%09dZ" % (ns % S.NS)
        r = self.attached(cur=0, use_docker=True)
        r.docker = lambda c, f: "true " + fmt(time.time_ns() - 10 * S.NS)
        r.liveness(lambda s: None)
        self.assertEqual(r.state, "STARTING")
        r.docker_cache = (None, -1e9)
        r.docker = lambda c, f: "true " + fmt(time.time_ns() - 120 * S.NS)
        r.liveness(lambda s: None)
        self.assertEqual(r.state, "STALE_RING")
        r.docker_cache = (None, -1e9)
        r.docker = lambda c, f: None                     # docker not permitted
        r.liveness(lambda s: None)
        self.assertEqual(r.state, "DEAD_KILLED")

    def test_shrink_detached_and_stale_corrupt(self):
        w = self.writer(slot_len=512)
        w.capture()
        r = self.attached(cur=0)
        os.ftruncate(w.fd, 4096)                       # root shrinks the ring while the UE holds its lock
        collect(r)                                     # fstat first: never touches the mapping
        self.assertEqual(r.state, "DETACHED")
        self.assertFalse(r.attached)
        r2 = self.ring()                               # attach after the shrink: pread path, no map
        self.assertFalse(r2.attach())
        self.assertEqual(r2.state, "DETACHED")
        w.release()                                    # UE gone: no lock
        r3 = self.ring()
        self.assertFalse(r3.attach())
        self.assertEqual(r3.state, "STALE_CORRUPT")

    def test_same_size_refill_detached(self):
        w = self.writer(slot_len=512)
        w.capture()
        r = self.attached(cur=0)
        self.assertEqual(len(collect(r)), 1)
        os.ftruncate(w.fd, 0)                          # truncate -s 0; truncate -s <size>
        os.ftruncate(w.fd, w.size)
        got = collect(r)
        self.assertEqual(got, [])
        self.assertEqual(r.state, "DETACHED")

    def test_saved_copy_refill_detached(self):
        w = self.writer(slot_len=512)
        w.capture()
        other = os.path.join(self.tmp, "other.ring")
        w2 = MockWriter(other, slot_len=512)
        self.writers.append(w2)
        saved = bytes(w2.mv)
        r = self.attached(cur=0)
        collect(r)
        os.pwrite(w.fd, saved, 0)                      # same-size copy of another instance's ring
        collect(r)
        self.assertEqual(r.state, "DETACHED")

    def test_pub_count_backwards_detached(self):
        w = self.writer(slot_len=512)
        w.capture()
        w.capture()
        r = self.attached(cur=0)
        collect(r)
        w.q[L.Q_PUB] = 1
        collect(r)
        self.assertEqual(r.state, "DETACHED")

    def test_stray_locks_are_not_a_writer(self):
        w = self.writer(slot_len=512)
        w.release()
        fd = os.open(self.path, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)      # a stray tool's flock
            fd2 = os.open(self.path, os.O_RDONLY)
            fcntl.fcntl(fd2, F_OFD_SETLK, struct.pack("hhqqi4x", fcntl.F_RDLCK, 0, 0, 0, 0))   # an OFD read lock
            r = self.attached(cur=0)
            self.assertFalse(S.writer_alive(r.fd))
            r.liveness(lambda s: None)
            self.assertNotEqual(r.state, "UP_NO_SYNC")
            os.close(fd2)
        finally:
            os.close(fd)

    def test_orphan_then_dead(self):
        w = self.writer(slot_len=512)
        w.capture()
        r = self.attached(cur=0)
        self.assertEqual(len(collect(r)), 1)
        os.remove(self.path)                           # rm of the ring while the UE writes it
        r.liveness(lambda s: None)
        self.assertEqual(r.state, "ORPHANED")
        w.capture()
        w.capture()
        got = collect(r)                               # keeps delivering from the unlinked inode
        self.assertEqual([s.pub_index for s in got], [1, 2])
        w.capture()
        w.release()                                    # UE killed: lock gone
        got = []
        r.liveness(got.append)                         # drains, then classifies by the state word
        self.assertEqual([s.pub_index for s in got], [3])
        self.assertEqual(r.state, "DEAD_KILLED")
        self.assertEqual(r.orphaned, 1)

    def test_orphan_then_replaced(self):
        w = self.writer(slot_len=512)
        r = self.attached(cur=0)
        os.remove(self.path)
        r.liveness(lambda s: None)
        self.assertEqual(r.state, "ORPHANED")
        w.capture()
        w2 = self.writer(slot_len=512)                 # UE restart: a new ring renamed onto the path
        for _ in range(3):
            w2.capture()
        got = []
        r.liveness(got.append)                         # drain the orphan first, then attach the new instance
        self.assertEqual([(s.instance_id, s.pub_index) for s in got], [(w.instance_id, 0)])
        self.assertEqual(r.instance_id, w2.instance_id)
        self.assertEqual(r.cur, 0)                     # max(0, pub_count - N)
        self.assertEqual([s.pub_index for s in collect(r)], [0, 1, 2])
        self.assertEqual(r.instances, 2)

    def test_replaced_starts_at_pub_minus_n(self):
        w = self.writer(n_entries=4, slot_len=512)
        r = self.attached(cur=0)
        w.capture()
        w2 = self.writer(n_entries=4, slot_len=512)
        for _ in range(6):
            w2.capture()
        got = []
        r.liveness(got.append)
        self.assertEqual([s.pub_index for s in got], [0])
        self.assertEqual(r.cur, 2)                     # 6 - 4
        self.assertEqual([s.pub_index for s in collect(r)], [2, 3, 4, 5])
        self.assertEqual(r.lost, 0)

    def test_missing_after_rm_without_writer(self):
        w = self.writer(slot_len=512)
        r = self.attached(cur=0)
        w.release()
        os.remove(self.path)
        r.liveness(lambda s: None)
        self.assertEqual(r.state, "MISSING")
        self.assertFalse(r.attached)


# ===================================================================================== requests and pause (13.6)
class RequestsPause(Base):
    def test_request_handshake_and_coalescing(self):
        w = self.writer(slot_len=512)
        r = self.attached(cur=0, rw=True)
        self.assertEqual(r.request(), 1)
        self.assertEqual(w.ctl_req(), 1)
        w.serve_request()
        got = collect(r)
        self.assertEqual(len(got), 1)
        self.assertTrue(got[0].eh.flags & L.F_REQUESTED)
        self.assertEqual(got[0].eh.req_id, 1)
        self.assertEqual((r.req_sent, r.req_ok), (1, 1))
        self.assertEqual(r.q[L.Q_REQ_ACK], 1)
        r.request()
        r.request()                                   # two before the next eligible start: one capture
        self.assertEqual(w.ctl_req(), 3)
        w.serve_request()
        collect(r)
        self.assertEqual((r.req_sent, r.req_ok), (3, 3))

    def test_abort_then_retry(self):
        w = self.writer(slot_len=512)
        r = self.attached(cur=0, rw=True)
        r.request()
        w.serve_request(status=L.ENTRY_ABORTED_DISCONT)   # served advances only on OK: the UE retries itself
        collect(r)
        self.assertEqual(r.req_ok, 0)
        self.assertEqual(len(r.pending_reqs), 1)
        w.serve_request()
        collect(r)
        self.assertEqual(r.req_ok, 1)
        self.assertEqual(r.req_timeout, 0)

    def test_deferred_until_resync_never_times_out(self):
        w = self.writer(slot_len=512)
        w.tick()
        r = self.attached(cur=0, rw=True)
        r.request()
        r.last_hb_change = time.monotonic() - 5           # heartbeat frozen, lock held: UP_NO_SYNC
        r.liveness(lambda s: None)
        self.assertEqual(r.state, "UP_NO_SYNC")
        for _ in range(50):
            r.update_requests(1.0)
        self.assertEqual(r.req_unsynced, 1)
        self.assertEqual(r.req_timeout, 0)
        self.assertTrue(any("deferred until resync" in m for m in LOGS))

    def test_timeout_while_up(self):
        w = self.writer(slot_len=512)
        r = self.attached(cur=0, rw=True)
        r.request()
        t = r.request_timeout_s()
        self.assertAlmostEqual(t, (20 + 1 + 100 + 40 + 100) / 1000.0)
        for _ in range(3):
            r.last_hb_change = time.monotonic()
            r.update_requests(t + 0.01)
        self.assertEqual(r.req_timeout, 1)
        self.assertEqual(r.pending_reqs, [])
        self.assertEqual(w.ctl_req(), 3)                  # re-issued twice before failing

    def test_read_only_reader_cannot_request(self):
        self.writer(slot_len=512)
        r = self.attached(cur=0)
        self.assertIsNone(r.request())

    def test_pause_ownership(self):
        w = self.writer(slot_len=512, pause_lease_ms=5000)
        a = self.attached(cur=0, rw=True, pause_level=2)          # pauser A
        self.assertEqual(a.cq[L.CQ_OWNER], a.nonce)
        self.assertEqual(a.ci[L.CI_PAUSE], 2)
        b = self.attached(cur=0, rw=True)                         # a requester that never pauses
        for _ in range(3):
            collect(b)
        b.request()
        self.assertEqual(b.ci[L.CI_PAUSE], 2)
        self.assertEqual(b.cq[L.CQ_OWNER], a.nonce)
        c = self.attached(cur=0, rw=True, pause_level=1)          # second pauser: conflict, no write
        self.assertGreaterEqual(c.pause_conflicts, 1)
        self.assertEqual(c.ci[L.CI_PAUSE], 2)
        w.heartbeat()
        self.assertEqual((w.q[L.Q_HB_SEQ] and L.HB.unpack_from(w.mv, L.HB.at).hb_flags & L.HB_PAUSE_MASK) >> 1, 2)
        # A is killed: its lease expires
        w.q[(L.CTL_OFF + 0x28) // 8] = time.time_ns() - 10 * S.NS
        collect(c)
        self.assertEqual(c.cq[L.CQ_OWNER], c.nonce)
        self.assertEqual(c.ci[L.CI_PAUSE], 1)
        a.pause_release()                                         # not the owner any more: no effect
        self.assertEqual(c.ci[L.CI_PAUSE], 1)
        c.pause_release()
        self.assertEqual((c.ci[L.CI_PAUSE], c.cq[L.CQ_PHB], c.cq[L.CQ_OWNER]), (0, 0, 0))

    def test_pause_lease_rule_on_writer(self):
        w = self.writer(slot_len=512, pause_lease_ms=1000)
        a = self.attached(cur=0, rw=True, pause_level=1)
        self.assertEqual(w.pause_honoured(time.time_ns()), (1, False))
        w.q[(L.CTL_OFF + 0x28) // 8] = time.time_ns() - 3 * S.NS      # stale
        self.assertEqual(w.pause_honoured(time.time_ns()), (0, True))
        w.q[(L.CTL_OFF + 0x28) // 8] = 0                                 # zero never pauses
        self.assertEqual(w.pause_honoured(time.time_ns())[0], 0)
        w.q[(L.CTL_OFF + 0x28) // 8] = time.time_ns() + 5 * S.NS        # > 1 s in the future
        self.assertEqual(w.pause_honoured(time.time_ns())[0], 0)
        a.pause_refresh()
        self.assertEqual(w.pause_honoured(time.time_ns()), (1, False))

    def test_pause_reapplied_after_replaced(self):
        w = self.writer(slot_len=512)
        p = self.attached(cur=0, rw=True, pause_level=1)
        self.assertEqual(p.ci[L.CI_PAUSE], 1)
        w2 = self.writer(slot_len=512)                                   # UE restart: fresh ctl page
        self.assertEqual(w2.q[(L.CTL_OFF + 8) // 8] & 0xFFFFFFFF, 0)
        p.liveness(lambda s: None)                                       # REPLACED -> attach -> pause_refresh
        self.assertEqual(p.instance_id, w2.instance_id)
        self.assertEqual(w2.q[(L.CTL_OFF + 8) // 8] & 0xFFFFFFFF, 1)
        w2.heartbeat()                                                   # the UE shows it within one poll
        hb = L.HB.unpack_from(w2.mv, L.HB.at)
        self.assertEqual((hb.hb_flags & L.HB_PAUSE_MASK) >> L.HB_PAUSE_SHIFT, 1)

    def test_restarted_sender_never_clears_foreign_pause(self):
        w = self.writer(slot_len=512)
        a = self.attached(cur=0, rw=True, pause_level=2)
        nonce = a.nonce
        s = self.attached(cur=0, rw=True)                                # iq_sender restarted without --pause
        collect(s)
        s.pause_release()
        self.assertEqual(w.q[(L.CTL_OFF + 8) // 8] & 0xFFFFFFFF, 2)
        self.assertEqual(w.q[(L.CTL_OFF + 0x30) // 8], nonce)


# ===================================================================================== transport + server (14)
class ServerThread(object):
    def __init__(self, root, port=0, report_site="edge", nersc_url=None, **store_kw):
        self.store = SV.Store(root, **store_kw)
        self.srv = SV.Server("127.0.0.1", port, self.store, report_site=report_site,
                             nersc_url=nersc_url or C.NERSC_BACKEND)
        self.port = self.srv.port
        self.t = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.t.start()

    def stop(self):
        self.srv.stop.set()
        if self.srv.forwarder:
            self.srv.forwarder.close()
        self.t.join(timeout=2)


def raw_frame(meta, payload, crc=None):
    mj = json.dumps(meta).encode()
    if crc is None:
        crc = zlib.crc32(payload) & 0xFFFFFFFF
    return b"IQS1" + struct.pack("<IQI", len(mj), len(payload), crc) + mj + payload


def recv_ack(sock):
    b = b""
    while len(b) < 16:
        chunk = sock.recv(16 - len(b))
        if not chunk:
            raise ConnectionError("closed")
        b += chunk
    assert b[:4] == b"IQK1", b[:4]
    return struct.unpack("<QI", b[4:])


class Transport(Base):
    def setUp(self):
        Base.setUp(self)
        self.root = os.path.join(self.tmp, "runtime")
        self.servers = []
        self.transports = []
        self._backoff = C.BACKOFF_MIN_S

    def tearDown(self):
        for t in self.transports:
            t.stop()
            t.join(timeout=2)
        for s in self.servers:
            s.stop()
        C.BACKOFF_MIN_S = self._backoff
        Base.tearDown(self)

    def server(self, **kw):
        kw.setdefault("min_free", 0)
        s = ServerThread(self.root, **kw)
        self.servers.append(s)
        return s

    def transport(self, port):
        t = S.Transport("127.0.0.1", port, bind_ip="127.0.0.1")
        t.start()
        self.transports.append(t)
        return t

    def pipeline(self, w, r, t, captures):
        def deliver(snap):
            meta = S.build_meta(r, snap, "selftest-host")
            payload = b"".join(snap.data)
            t.push(S.Frame(snap.instance_id, snap.pub_index, S.encode_snapshot(meta, payload), len(payload)))
        for _ in range(captures):
            w.capture()
            r.consume(deliver)
        return deliver

    def wait_drained(self, t, timeout=5.0):
        end = time.monotonic() + timeout
        while t.pending() and time.monotonic() < end:
            time.sleep(0.02)
        self.assertEqual(t.pending(), 0, "transport did not drain")

    def metas(self):
        return sorted(glob.glob(os.path.join(self.root, "sigmf", "*", "*.sigmf-meta")))

    def test_loopback_delivery_and_sigmf_pairs(self):
        srv = self.server()
        w = self.writer(slot_len=23040)
        r = self.attached(cur=0)
        t = self.transport(srv.port)
        t.announce(w.instance_id, S.encode_hello(r, "selftest-host"))
        self.assertEqual(t.wait_reply(S.hex16(w.instance_id), 3.0), -1)
        self.pipeline(w, r, t, 5)
        self.wait_drained(t)
        self.assertEqual((t.sent, t.acked, t.queued_drop), (5, 5, 0))
        self.assertEqual(t.bytes, 5 * 184320)
        metas = self.metas()
        self.assertEqual(len(metas), 5)
        for m in metas:
            name = os.path.basename(m)
            self.assertRegex(name, r"^iq_[0-9a-f]{16}_\d{9}\.sigmf-meta$")
            self.assertEqual(os.path.getsize(m[:-len("meta")] + "data"), 184320)
        self.assertEqual(srv.store.max_pub_index_seen(w.instance_id), 4)
        self.assertEqual(t.watermark(w.instance_id), 4)

    def test_sigmf_saved_on_ue_and_stored_unchanged(self):
        srv = self.server()
        w = self.writer(slot_len=23040)
        r = self.attached(cur=0)
        t = self.transport(srv.port)
        ue_dir = os.path.join(self.tmp, "ue_sigmf")
        t.announce(w.instance_id, S.encode_hello(r, "selftest-host"))
        self.assertEqual(t.wait_reply(S.hex16(w.instance_id), 3.0), -1)
        local = S.LocalSigmf(ue_dir, keep=3)
        self.assertEqual(S.LocalSigmf(os.path.dirname(self.path) + "/x", forbidden_dir=os.path.dirname(self.path)).dir, "")
        for _ in range(5):
            w.capture()
            r.consume(lambda snap: t.push(S.snapshot_frame(r, snap, "selftest-host", local)))
        self.wait_drained(t)
        self.assertEqual((t.sent, t.acked, local.saved, local.errors), (5, 5, 5, 0))
        ue_metas = sorted(glob.glob(os.path.join(ue_dir, "*.sigmf-meta")))
        self.assertEqual(len(ue_metas), 3)                              # keep=3: the oldest two were deleted
        self.assertEqual(len(glob.glob(os.path.join(ue_dir, "*.sigmf-data"))), 3)
        self.assertEqual(glob.glob(os.path.join(ue_dir, "*.tmp")), [])
        srv_metas = {os.path.basename(m): m for m in self.metas()}
        self.assertEqual(len(srv_metas), 5)
        for m in ue_metas:                                              # the server's copy is byte-identical
            sm = srv_metas[os.path.basename(m)]
            with open(m, "rb") as a, open(sm, "rb") as b:
                self.assertEqual(a.read(), b.read())
            with open(m[:-len("meta")] + "data", "rb") as a, open(sm[:-len("meta")] + "data", "rb") as b:
                self.assertEqual(a.read(), b.read())
            self.assertEqual(jload(m)["global"]["core:datatype"], "ci16_le")
        self.assertEqual(srv.store.c["sigmf_from_ue"], 5)
        self.assertEqual(srv.store.c["sigmf_built_here"], 0)

    def test_sigmf_off_on_ue_still_sent(self):
        srv = self.server()
        w = self.writer(slot_len=512)
        r = self.attached(cur=0)
        t = self.transport(srv.port)
        t.announce(w.instance_id, S.encode_hello(r, "selftest-host"))
        self.assertEqual(t.wait_reply(S.hex16(w.instance_id), 3.0), -1)
        local = S.LocalSigmf("")
        w.capture()
        r.consume(lambda snap: t.push(S.snapshot_frame(r, snap, "selftest-host", local)))
        self.wait_drained(t)
        self.assertEqual((t.acked, local.saved), (1, 0))
        self.assertEqual(srv.store.c["sigmf_from_ue"], 1)

    def test_signal_reports_come_back_and_are_saved(self):
        if np is None:
            self.skipTest("numpy not installed")
        srv = self.server()
        w = self.writer(slot_len=23040)
        r = self.attached(cur=0)
        t = self.transport(srv.port)
        t.announce(w.instance_id, S.encode_hello(r, "selftest-host"))
        self.assertEqual(t.wait_reply(S.hex16(w.instance_id), 3.0), -1)
        ue_dir = os.path.join(self.tmp, "ue_sigmf")
        local = S.LocalSigmf(ue_dir, keep=10)
        got = []
        t.on_report = lambda rp: (got.append(rp), local.save_report(rp))
        for _ in range(3):
            w.capture()
            r.consume(lambda snap: t.push(S.snapshot_frame(r, snap, "selftest-host", local)))
        self.wait_drained(t)
        end = time.monotonic() + 5
        while t.reports < 3 and time.monotonic() < end:
            time.sleep(0.02)
        self.assertEqual((t.acked, t.reports, len(got)), (3, 3, 3))
        self.assertEqual(sorted(g["pub_index"] for g in got), [0, 1, 2])
        for k in ("power_dbfs", "clip_fraction", "clipping", "cfo_residual_hz", "occupancy", "prb_snr_db", "headroom_db"):
            self.assertIn(k, got[0])
        self.assertEqual(len(glob.glob(os.path.join(self.root, "sigmf", "*", "*.report.json"))), 3)
        self.assertEqual(len(glob.glob(os.path.join(ue_dir, "iq_*.report.json"))), 3)
        self.assertEqual(jload(os.path.join(ue_dir, "latest.report.json"))["pub_index"], 2)
        self.assertEqual(srv.srv.c["reports_sent"], 3)

    def run_reports(self, srv, n=3):
        w = self.writer(slot_len=23040)
        r = self.attached(cur=0)
        t = self.transport(srv.port)
        t.announce(w.instance_id, S.encode_hello(r, "selftest-host"))
        self.assertEqual(t.wait_reply(S.hex16(w.instance_id), 3.0), -1)
        local = S.LocalSigmf(os.path.join(self.tmp, "ue_sigmf"), keep=10)
        got = []
        t.on_report = got.append
        for _ in range(n):
            w.capture()
            r.consume(lambda snap: t.push(S.snapshot_frame(r, snap, "selftest-host", local)))
        self.wait_drained(t)
        end = time.monotonic() + 8
        while len(got) < n and time.monotonic() < end:
            time.sleep(0.02)
        self.assertEqual(len(got), n)
        return got

    def test_reports_computed_at_nersc(self):
        if np is None:
            self.skipTest("numpy not installed")
        import iq_nersc as NL
        wroot = os.path.join(self.tmp, "nersc")
        wsrv = NL.Worker(wroot).serve(0)
        th = threading.Thread(target=wsrv.serve_forever, daemon=True)
        th.start()
        try:
            port = wsrv.server_address[1]
            self.assertTrue(NL.ping("127.0.0.1", port)["ok"])
            srv = self.server(report_site="nersc", nersc_url="tcp://127.0.0.1:%d" % port)
            got = self.run_reports(srv)
            self.assertEqual({g["computed_at"] for g in got}, {"nersc"})
            self.assertTrue(all(g["nersc_rtt_ms"] >= 0 and "nersc_node" in g for g in got))
            stored = glob.glob(os.path.join(wroot, "sigmf", "*", "*"))       # the pairs and reports, stored at NERSC
            self.assertEqual(sum(f.endswith(".sigmf-data") for f in stored), 3)
            self.assertEqual(sum(f.endswith(".report.json") for f in stored), 3)
            edge = sorted(glob.glob(os.path.join(self.root, "sigmf", "*", "*.sigmf-meta")))
            for m in edge:                                                  # the NERSC copy equals the edge copy
                nm = os.path.join(wroot, "sigmf", os.path.basename(os.path.dirname(m)), os.path.basename(m))
                with open(m, "rb") as a, open(nm, "rb") as b:
                    self.assertEqual(a.read(), b.read())
            self.assertEqual(len(glob.glob(os.path.join(self.root, "sigmf", "*", "*.report.json"))), 3)
            self.assertEqual(srv.srv.c["reports_nersc"], 3)
        finally:
            wsrv.shutdown()
            wsrv.server_close()

    def test_reports_fall_back_to_edge_without_nersc(self):
        if np is None:
            self.skipTest("numpy not installed")
        sk = socket.socket()
        sk.bind(("127.0.0.1", 0))
        dead = sk.getsockname()[1]
        sk.close()                                                          # nothing listens there
        srv = self.server(report_site="nersc", nersc_url="tcp://127.0.0.1:%d" % dead)
        got = self.run_reports(srv)
        self.assertEqual({g["computed_at"] for g in got}, {"edge"})
        self.assertTrue(all("NERSC" in g["nersc_error"] for g in got))
        self.assertEqual(srv.srv.c["reports_edge"], 3)

    def test_crc_error_resend(self):
        srv = self.server()
        w = self.writer(slot_len=512)
        r = self.attached(cur=0)
        t = self.transport(srv.port)
        t.announce(w.instance_id, S.encode_hello(r, "h"))
        t.wait_reply(S.hex16(w.instance_id), 3.0)

        class Flaky(S.Frame):
            def __init__(self, *a):
                self.n_sends = 0
                S.Frame.__init__(self, *a)

            @property
            def data(self):
                self.n_sends += 1
                d = self._good
                return d[:-1] + bytes([d[-1] ^ 0xFF]) if self.n_sends == 1 else d

            @data.setter
            def data(self, v):
                self._good = v
        w.capture()

        def deliver(snap):
            meta = S.build_meta(r, snap, "h")
            payload = b"".join(snap.data)
            t.push(Flaky(snap.instance_id, snap.pub_index, S.encode_snapshot(meta, payload), len(payload)))
        r.consume(deliver)
        self.wait_drained(t)
        self.assertEqual(t.crc_err, 1)
        self.assertEqual(t.acked, 1)
        self.assertEqual(t.resend, 1)
        self.assertEqual(len(self.metas()), 1)

    def test_dedupe(self):
        srv = self.server()
        w = self.writer(slot_len=512)
        r = self.attached(cur=0)
        t = self.transport(srv.port)
        t.announce(w.instance_id, S.encode_hello(r, "h"))
        w.capture()
        frames = []
        r.consume(lambda s: frames.append(s))
        meta = S.build_meta(r, frames[0], "h")
        payload = b"".join(frames[0].data)
        for _ in range(2):
            t.push(S.Frame(w.instance_id, 0, S.encode_snapshot(meta, payload), len(payload)))
        self.wait_drained(t)
        self.assertEqual((t.acked, t.dup), (2, 1))
        self.assertEqual(len(self.metas()), 1)

    def test_reconnect_with_resend(self):
        """A server that takes frames but never acks, then dies: the client reconnects and resends."""
        C.BACKOFF_MIN_S = 0.1
        hole = socket.socket()
        hole.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        hole.bind(("127.0.0.1", 0))
        hole.listen(1)
        port = hole.getsockname()[1]
        got = {"bytes": 0}

        def black_hole():
            c, _ = hole.accept()
            c.settimeout(2)
            hdr = c.recv(8)
            n = struct.unpack("<I", hdr[4:8])[0]
            body = b""
            while len(body) < n:
                body += c.recv(n - len(body))
            j = json.dumps({"ok": True, "err": "", "max_pub_index_seen": -1}).encode()
            c.sendall(b"IQA1" + struct.pack("<I", len(j)) + j)
            end = time.monotonic() + 0.6
            while time.monotonic() < end:
                try:
                    b = c.recv(1 << 20)
                except socket.timeout:
                    break
                if not b:
                    break
                got["bytes"] += len(b)
            c.close()
            hole.close()
        bh = threading.Thread(target=black_hole, daemon=True)
        bh.start()
        w = self.writer(slot_len=512)
        r = self.attached(cur=0)
        t = self.transport(port)
        t.announce(w.instance_id, S.encode_hello(r, "h"))
        self.pipeline(w, r, t, 3)
        bh.join(timeout=3)
        self.assertGreater(got["bytes"], 0)
        srv = self.server(port=port)                   # the real server comes back on the same port
        self.wait_drained(t, timeout=8.0)
        self.assertGreaterEqual(t.reconnects, 1)
        self.assertGreaterEqual(t.resend, 1)
        self.assertEqual(t.acked, 3)
        self.assertEqual(len(self.metas()), 3)
        self.assertEqual(srv.store.c["dup"], 0)

    def test_bad_meta_disk_guard_and_retention(self):
        srv = self.server(max_pairs=3)
        w = self.writer(slot_len=512)
        r = self.attached(cur=0)
        snaps = []
        for _ in range(5):
            w.capture()
        r.consume(snaps.append)
        s = socket.create_connection(("127.0.0.1", srv.port))
        s.settimeout(3)
        try:
            s.sendall(raw_frame({"pub_index": 9, "instance_id": "zz"}, b"abcd"))
            self.assertEqual(recv_ack(s), (9, SV.ACK_BADMETA))
            m0 = S.build_meta(r, snaps[0], "h")
            p0 = b"".join(snaps[0].data)
            s.sendall(raw_frame(m0, p0, crc=1))
            self.assertEqual(recv_ack(s), (0, SV.ACK_CRC))
            for sn in snaps:
                s.sendall(raw_frame(S.build_meta(r, sn, "h"), b"".join(sn.data)))
                self.assertEqual(recv_ack(s), (sn.pub_index, SV.ACK_WRITTEN))
            self.assertEqual(len(self.metas()), 3)                # retention: oldest first
            names = [os.path.basename(m) for m in self.metas()]
            self.assertTrue(names[0].endswith("_000000002.sigmf-meta"), names)
            self.assertEqual(srv.store.c["retention_deleted"], 2)
            srv.store.min_free = 1 << 62                           # disk guard
            w.capture()
            r.consume(snaps.append)
            s.sendall(raw_frame(S.build_meta(r, snaps[-1], "h"), b"".join(snaps[-1].data)))
            self.assertEqual(recv_ack(s), (5, SV.ACK_DISK))
            s.sendall(b"NOPE")                                     # framing error: server closes
            self.assertEqual(s.recv(16), b"")
        finally:
            s.close()

    def test_server_restart_rebuild_and_resume(self):
        srv = self.server()
        w = self.writer(slot_len=512)
        r = self.attached(cur=0)
        t = self.transport(srv.port)
        t.announce(w.instance_id, S.encode_hello(r, "h"))
        self.pipeline(w, r, t, 4)
        self.wait_drained(t)
        open(os.path.join(os.path.dirname(self.metas()[0]), "junk.sigmf-data.tmp"), "w").close()
        t.stop()
        srv.stop()
        srv2 = self.server()                                       # rebuilt from the files
        self.assertEqual(srv2.store.max_pub_index_seen(w.instance_id), 3)
        self.assertEqual(srv2.store.c["tmp_removed"], 1)
        t2 = self.transport(srv2.port)
        t2.announce(w.instance_id, S.encode_hello(r, "h"))
        seen = t2.wait_reply(S.hex16(w.instance_id), 3.0)
        self.assertEqual(seen, 3)
        for _ in range(3):
            w.capture()                                            # pub_count 7
        self.assertEqual(S.choose_cursor(7, 8, w.instance_id, seen, None, None, False), (4, "server"))
        self.assertEqual(S.choose_cursor(20, 8, w.instance_id, seen, None, None, False), (12, "server"))
        self.assertEqual(S.choose_cursor(7, 8, w.instance_id, -1, w.instance_id, 5, False), (6, "state"))
        self.assertEqual(S.choose_cursor(7, 8, w.instance_id, None, 999, 5, False), (7, "default"))

    def test_state_file(self):
        sf = S.StateFile(os.path.join(self.tmp, "state"), "ue")
        sf.write(0xFEDCBA9876543210, 41)
        self.assertEqual(sf.read(), (0xFEDCBA9876543210, 41))
        self.assertEqual(oct(os.stat(sf.dir).st_mode & 0o777), "0o700")
        text = readf(sf.path)
        self.assertIn('"fedcba9876543210"', text)
        bad = S.StateFile("/proc/iq_selftest_no_such_dir", "ue")
        bad.write(1, 2)
        bad.last_t = 0.0
        bad.write(1, 3)
        self.assertEqual(sum("not written" in m for m in LOGS), 1)     # logs once, never raises

    def test_queue_bound_drops_oldest(self):
        t = S.Transport("127.0.0.1", 1, bind_ip="127.0.0.1", queue_max=4)   # never started
        for i in range(6):
            t.push(S.Frame(1, i, b"x", 1))
        self.assertEqual(t.queued_drop, 2)
        self.assertEqual([f.pub_index for f in t.outq], [2, 3, 4, 5])


# ===================================================================================== CLI end to end
SUMMARY_KEYS = ("instance image run_s published read_ok lost torn corrupt aborted req_sent req_ok req_timeout "
                "req_unsynced queued_drop sent acked bytes reconnects ue_state orphaned hb_age_ms epoch discont "
                "copy_us_max host_pause pause_age_ms pause_honoured pause_owner pause_conflicts resumed_from "
                "resume_src").split()


def parse_summary(text):
    for line in text.splitlines():
        if line.startswith("SUMMARY iq_sender "):
            return line, dict(kv.split("=", 1) for kv in line.split()[2:])
    return None, {}


class EndToEnd(Base):
    def setUp(self):
        Base.setUp(self)
        self.root = os.path.join(self.tmp, "runtime")
        self.srv = ServerThread(self.root, min_free=0)

    def tearDown(self):
        self.srv.stop()
        Base.tearDown(self)

    def run_writer(self, w, stop, hz=20.0):
        nxt = time.monotonic()
        while not stop.is_set():
            w.tick()
            if time.monotonic() >= nxt:
                w.capture()
                nxt += 1.0 / hz
            time.sleep(0.005)

    def argv(self, duration, extra=(), bind=("--bind-ip", "127.0.0.1")):
        return ["--ring", self.path, "--server", "127.0.0.1:%d" % self.srv.port] + list(bind) + [
                "--duration", str(duration), "--no-pin", "--no-docker", "--trust-uid", str(UID),
                "--state-dir", os.path.join(self.tmp, "state"), "--drain-s", "5",
                "--sigmf-dir", os.path.join(self.tmp, "ue_sigmf")] + list(extra)

    def test_cli_in_process(self):
        w = self.writer(slot_len=23040)
        stop = threading.Event()
        th = threading.Thread(target=self.run_writer, args=(w, stop))
        th.start()
        out = io.StringIO()
        old = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGUSR1)}
        saved_log = S.log
        S.log = lambda m: out.write("LOG " + m + "\n")
        try:
            with contextlib.redirect_stdout(out):
                rc = S.main(self.argv(2.5, ["--from-oldest"]))
        finally:
            S.log = saved_log
            for s, h in old.items():
                signal.signal(s, h)
            stop.set()
            th.join()
        line, kv = parse_summary(out.getvalue())
        self.assertEqual(rc, 0, out.getvalue()[-2000:])
        self.assertIsNotNone(line, out.getvalue()[-2000:])
        for k in SUMMARY_KEYS:
            self.assertIn(k, kv, k)
        self.assertEqual(line.split()[2:2 + len(SUMMARY_KEYS)], ["%s=%s" % (k, kv[k]) for k in SUMMARY_KEYS])
        self.assertEqual(kv["instance"], S.hex16(w.instance_id))
        self.assertEqual(kv["ue_state"], "UP")
        self.assertEqual(kv["resume_src"], "default")
        self.assertEqual((kv["lost"], kv["torn"], kv["corrupt"], kv["queued_drop"]), ("0", "0", "0", "0"))
        n = int(kv["read_ok"])
        self.assertGreaterEqual(n, 30)
        self.assertEqual(int(kv["sent"]), n)
        self.assertEqual(int(kv["acked"]), n)
        self.assertEqual(int(kv["bytes"]), n * 184320)
        self.assertEqual(len(glob.glob(os.path.join(self.root, "sigmf", "*", "*.sigmf-meta"))), n)
        self.assertEqual(int(kv["sigmf_saved"]), n)
        self.assertEqual(kv["sigmf_save_err"], "0")
        self.assertEqual(len(glob.glob(os.path.join(self.tmp, "ue_sigmf", "*.sigmf-meta"))), min(n, C.UE_SIGMF_KEEP_PAIRS))
        self.assertNotEqual(kv["copy_us_max"], "")
        st = jload(os.path.join(self.tmp, "state", "ue.json"))
        self.assertEqual(st["instance_id"], S.hex16(w.instance_id))
        self.assertEqual(st["last_acked_pub_index"], n - 1 + int(kv["resumed_from"]))

    def subprocess_run(self, python, bind=("--bind-ip", "127.0.0.1")):
        w = self.writer(slot_len=23040)
        stop = threading.Event()
        th = threading.Thread(target=self.run_writer, args=(w, stop))
        th.start()
        try:
            res = subprocess.run([python, "-B", os.path.join(IQ, "client", "iq_sender.py")] + self.argv(2.0, bind=bind),
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30,
                                 universal_newlines=True)
        finally:
            stop.set()
            th.join()
        line, kv = parse_summary(res.stdout)
        self.assertEqual(res.returncode, 0, res.stdout[-2000:])
        self.assertIsNotNone(line, res.stdout[-2000:])
        self.assertEqual(kv["ue_state"], "UP")
        self.assertGreaterEqual(int(kv["acked"]), 20)
        self.assertEqual(kv["acked"], kv["read_ok"])
        self.assertEqual(kv["lost"], "0")
        return kv

    def test_cli_subprocess_python3(self):
        self.subprocess_run(sys.executable)

    def test_cli_tunnel_lookup_path(self):
        """Tomorrow's code path: no --bind-ip, the source address comes from the interface (SIOCGIFADDR) on every
        connect. 'lo' stands in for oaitun_ue1p5."""
        kv = self.subprocess_run(sys.executable, bind=("--tunnel", "lo"))
        self.assertEqual(kv["tunnel_ip"], "127.0.0.1")
        self.assertEqual(S.address_of_interface("lo"), "127.0.0.1")
        with self.assertRaises(OSError):
            S.address_of_interface("oaitun_nosuch")

    def test_cli_subprocess_python39(self):
        py39 = shutil.which("python3.9")
        if not py39:
            self.skipTest("python3.9 not installed")
        self.subprocess_run(py39)

    def test_resume_from_state_when_server_down(self):
        w = self.writer(slot_len=512)
        for _ in range(6):
            w.capture()
        st = S.StateFile(os.path.join(self.tmp, "state"), "ue")
        st.write(w.instance_id, 3)
        self.srv.stop()
        saved = C.HELLO_WAIT_S
        C.HELLO_WAIT_S = 0.3
        out = io.StringIO()
        old = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGUSR1)}
        saved_log = S.log
        S.log = lambda m: out.write("LOG " + m + "\n")
        try:
            with contextlib.redirect_stdout(out):
                S.main(self.argv(0.6, ["--drain-s", "0.2"]))
        finally:
            C.HELLO_WAIT_S = saved
            S.log = saved_log
            for s, h in old.items():
                signal.signal(s, h)
        _line, kv = parse_summary(out.getvalue())
        self.assertEqual((kv["resume_src"], kv["resumed_from"]), ("state", "4"), out.getvalue()[-1500:])
        self.assertEqual(kv["read_ok"], "2")
        self.assertEqual(kv["acked"], "0")


# ===================================================================================== SigMF and JSON (14)
class SigMF(Base):
    def make(self, types=(1, 2, 3, 7), cfg=True, nparts=4):
        w = self.writer(slot_len=512, nparts=nparts)
        w.open(L.F_PERIODIC, req_id=(1 << 60) + 5)
        for tp in types:
            w.add_slot(rx_slot_type=tp, cfg=cfg)
        w.publish()
        r = self.attached(cur=0)
        snaps = collect(r)
        meta = S.build_meta(r, snaps[0], "selftest-host")
        return w, r, snaps[0], meta

    def test_sigmf_fields_and_labels(self):
        root = os.path.join(self.tmp, "rt")
        store = SV.Store(root, min_free=0)
        w, r, snap, meta = self.make()
        payload = b"".join(snap.data)
        self.assertIsNone(SV.validate_meta(meta, len(payload)))
        self.assertEqual(store.write(meta, payload), SV.ACK_WRITTEN)
        mpath = glob.glob(os.path.join(root, "sigmf", "*", "*.sigmf-meta"))[0]
        sm = jload(mpath)
        g, cap, anns = sm["global"], sm["captures"][0], sm["annotations"]
        for k in ("core:datatype", "core:sample_rate", "core:version", "core:num_channels", "core:recorder",
                  "core:hw", "core:extensions"):
            self.assertIn(k, g)
        self.assertEqual(g["core:datatype"], "ci16_le")
        self.assertEqual(g["core:version"], "1.0.0")
        self.assertEqual(g["core:hw"], "USRP X3xx rxshift=2")
        self.assertEqual(g["core:extensions"], [{"name": "oai", "version": "1.0.0", "optional": True}])
        self.assertEqual(g["oai:full_scale"], 8192)
        self.assertEqual(g["oai:rx_gain_applied_db"], g["oai:rx_gain_requested_db"] - g["oai:rx_gain_offset_db"])
        self.assertEqual(g["oai:instance_id"], S.hex16(w.instance_id))
        self.assertEqual(g["oai:req_id"], str((1 << 60) + 5))
        self.assertIn("PERIODIC", g["oai:flags"])
        self.assertEqual(cap["core:frequency"], 5508.3e6)
        self.assertRegex(cap["core:datetime"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z$")
        self.assertEqual(cap["core:global_index"], snap.eh.first_ts + snap.eh.t0_ticks)
        self.assertEqual([a["core:label"].split()[1] for a in anns], ["DL", "UL", "MIX", "UNK"])
        data = mpath[:-len("meta")] + "data"
        self.assertEqual(os.path.getsize(data), snap.eh.nsamps * 4)
        self.assertEqual(sum(a["core:sample_count"] for a in anns) * 4, os.path.getsize(data))

    def test_sigmf_meta_must_match_snapshot(self):
        _w, _r, snap, meta = self.make()
        payload = b"".join(snap.data)
        meta["sigmf_meta"] = [SV.SM.encode(SV.build_sigmf(meta, 0)).decode()]
        self.assertIsNone(SV.validate_meta(meta, len(payload)))
        other = dict(meta, pub_index=meta["pub_index"] + 1)
        bad = dict(meta, sigmf_meta=[SV.SM.encode(SV.build_sigmf(other, 0)).decode()])
        self.assertIn("does not match", SV.validate_meta(bad, len(payload)))
        self.assertIn("list of n_ant", SV.validate_meta(dict(meta, sigmf_meta=[]), len(payload)))

    def test_label_without_config(self):
        _w, _r, _snap, meta = self.make(types=(1, 1), cfg=False, nparts=2)
        sm = SV.build_sigmf(meta, 0)
        self.assertEqual([a["core:label"].split()[1] for a in sm["annotations"]], ["DL?", "DL?"])
        self.assertIn("CFG_PENDING", sm["global"]["oai:flags"])

    def test_json_64bit_rule(self):
        w, r, snap, meta = self.make()
        hello = S.encode_hello(r, "selftest-host")[8:]
        sig = json.dumps(SV.build_sigmf(meta, 0))
        docs = {"hello": hello.decode(), "iqs1": json.dumps(meta), "sigmf": sig,
                "state": S.encode_json({"instance_id": S.hex16(w.instance_id), "last_acked_pub_index": 3}).decode()}

        def walk(o, path=""):
            if isinstance(o, bool):
                return
            if isinstance(o, int):
                self.assertLess(abs(o), 1 << 53, "JSON number >= 2^53 at " + path)
            elif isinstance(o, dict):
                for k, v in o.items():
                    walk(v, path + "/" + k)
            elif isinstance(o, list):
                for i, v in enumerate(o):
                    walk(v, "%s[%d]" % (path, i))
        for name, text in docs.items():
            walk(json.loads(text), name)
        self.assertGreater(w.instance_id, 1 << 53)
        self.assertGreater(int(meta["tsc_first"]), 1 << 53)
        jq = shutil.which("jq")
        if not jq:
            loud("jq not installed: JSON 64-bit round trip through jq skipped (Python walk still ran)")
            return
        for name, text in docs.items():
            out = subprocess.run([jq, "-c", "."], input=text, stdout=subprocess.PIPE, universal_newlines=True,
                                 timeout=10).stdout
            a, b = json.loads(text), json.loads(out)
            for key in ("instance_id", "minor_features", "wall_ns_first", "wall_ns_last", "wall_naive_ns",
                        "wall_cal_ns", "tsc_first", "req_id"):
                if key in a:
                    self.assertEqual(a[key], b[key], "%s.%s changed through jq" % (name, key))
            if name == "sigmf":
                for key in ("oai:instance_id", "oai:wall_ns_first", "oai:tsc_first", "oai:req_id"):
                    self.assertEqual(a["global"][key], b["global"][key])
                self.assertEqual(a["annotations"][0]["oai:wall_ns"], b["annotations"][0]["oai:wall_ns"])
            if name == "hello":
                self.assertEqual(a["instance_id"], b["instance_id"])
            self.assertEqual(a, b, "%s changed through jq" % name)


# ===================================================================================== THP madvise (spec 11)
class THP(Base):
    class FakeMmapModule(object):
        def __init__(self, with_madv):
            self.MAP_SHARED, self.PROT_READ, self.PROT_WRITE = mmap.MAP_SHARED, mmap.PROT_READ, mmap.PROT_WRITE
            self.calls = []
            if with_madv:
                self.MADV_NOHUGEPAGE = mmap.MADV_NOHUGEPAGE
            calls = self.calls

            class Rec(mmap.mmap):
                def madvise(self, *a):
                    calls.append(a)
                    return mmap.mmap.madvise(self, *a)
            self.mmap = Rec

    def check(self, with_madv, rw):
        w = self.writer(slot_len=512)
        w.capture()
        fake = self.FakeMmapModule(with_madv)
        real = S.mmap
        S.mmap = fake
        try:
            r = self.attached(cur=0, rw=rw)
            self.assertEqual(len(collect(r)), 1)
        finally:
            S.mmap = real
        return fake.calls

    def test_madvise_called(self):
        if not hasattr(mmap, "MADV_NOHUGEPAGE"):
            self.skipTest("this Python has no MADV_NOHUGEPAGE")
        self.assertEqual(self.check(True, False), [(mmap.MADV_NOHUGEPAGE,)])
        self.assertEqual(self.check(True, True), [(mmap.MADV_NOHUGEPAGE,)] * 2)

    def test_madvise_absent_is_skipped(self):
        self.assertEqual(self.check(False, False), [])


# ===================================================================================== T0.5 static grep
class StaticGrep(unittest.TestCase):
    FILES = [os.path.join(IQ, "client", "iq_sender.py"), os.path.join(IQ, "tools", "iq_read.py")]
    FORBIDDEN = ["O_TRUNC", "O_CREAT", "truncate", "fallocate", ".resize(", "unlink", "'<Q'", '"<Q"', "flock(",
                 "lockf(", "F_SETLK", "F_SETLKW", "F_OFD_SETLK", "F_OFD_SETLKW", "'w'", '"w"', "'wb'", '"wb"']

    def test_forbidden_tokens(self):
        for f in self.FILES:
            text = readf(f)
            for tok in self.FORBIDDEN:
                self.assertNotIn(tok, text, "%s contains %r (T0.5)" % (os.path.basename(f), tok))

    def test_file_removal_only_for_the_state_temp_file(self):
        src = readf(self.FILES[0])
        tree = ast.parse(src)
        for fn in ast.walk(tree):
            if isinstance(fn, (ast.FunctionDef,)):
                body = ast.get_source_segment(src, fn) or ""
                if "os.remove(" in body or "os.rmdir(" in body:
                    self.assertEqual(fn.name, "write", "file removal outside StateFile.write: " + fn.name)

    def test_pause_words_written_only_by_the_owner(self):
        """Stores into ci[CI_PAUSE]/cq[CQ_PHB]/cq[CQ_OWNER] (or ci[2]/cq[5]/cq[6]) only in pause_refresh/release."""
        src = readf(self.FILES[0])
        tree = ast.parse(src)
        guarded = {("ci", "CI_PAUSE"), ("cq", "CQ_PHB"), ("cq", "CQ_OWNER"), ("ci", "2"), ("cq", "5"), ("cq", "6")}
        found = []
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.FunctionDef):
                continue
            for node in ast.walk(fn):
                targets = node.targets if isinstance(node, ast.Assign) else (
                    [node.target] if isinstance(node, (ast.AugAssign, ast.AnnAssign)) else [])
                for t in targets:
                    if not isinstance(t, ast.Subscript):
                        continue
                    base = t.value.attr if isinstance(t.value, ast.Attribute) else getattr(t.value, "id", "")
                    idx = t.slice.value if hasattr(ast, "Index") and isinstance(t.slice, ast.Index) else t.slice
                    key = idx.attr if isinstance(idx, ast.Attribute) else (
                        str(idx.value) if isinstance(idx, ast.Constant) else getattr(idx, "id", ""))
                    if (base, key) in guarded:
                        found.append(fn.name)
                        self.assertIn(fn.name, ("pause_refresh", "pause_release"),
                                      "pause word written in %s" % fn.name)
        self.assertEqual(sorted(set(found)), ["pause_refresh", "pause_release"])

    def test_python39_syntax(self):
        py39 = shutil.which("python3.9")
        if not py39:
            self.skipTest("python3.9 not installed")
        for f in (os.path.join(IQ, "client", "iq_sender.py"), os.path.join(IQ, "iqsnap_layout.py"),
                  os.path.join(IQ, "config_iq.py"), os.path.join(IQ, "server", "iq_server.py")):
            res = subprocess.run([py39, "-c", "import ast,sys; ast.parse(open(sys.argv[1]).read())", f],
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
            self.assertEqual(res.returncode, 0, res.stdout)


# ===================================================================================== run scripts
class Scripts(unittest.TestCase):
    def test_bash_syntax(self):
        for f in ("client/run_iq_sender.sh", "server/run_iq_server.sh", "hpc/iq_nersc_up.sh", "hpc/iq_nersc_job.slurm"):
            res = subprocess.run(["bash", "-n", os.path.join(IQ, f)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 universal_newlines=True)
            self.assertEqual(res.returncode, 0, res.stdout)

    def test_sender_script_refuses_softmodem_and_generator_cores(self):
        script = os.path.join(IQ, "client", "run_iq_sender.sh")
        for cores in ("8-13", "12-15", "0", "3,16"):
            env = dict(os.environ, IQ_SENDER_CORES=cores)
            res = subprocess.run(["bash", script, "1"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env,
                                 universal_newlines=True, timeout=10)
            self.assertEqual(res.returncode, 2, cores + ": " + res.stdout)
            self.assertIn("refusing", res.stdout)
        res = subprocess.run(["bash", script], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             universal_newlines=True, timeout=10)
        self.assertEqual(res.returncode, 2)
        self.assertIn("usage", res.stdout)


# ===================================================================================== iq_read (numpy)
@unittest.skipIf(np is None, "numpy not installed: iq_read.py not tested")
class IqRead(Base):
    def ofdm_slot(self, rng, cfo_hz, fs=46080000.0, n=1536, cp0=132, cp=108, amp=900.0, n0=0):
        syms = []
        for k in range(14):
            X = np.zeros(n, complex)
            used = np.r_[1:637, n - 636:n]
            X[used] = (rng.choice([-1, 1], used.size) + 1j * rng.choice([-1, 1], used.size)) / np.sqrt(2)
            x = np.fft.ifft(X) * np.sqrt(n)
            c = cp0 if k == 0 else cp
            syms.append(np.r_[x[-c:], x])
        x = np.concatenate(syms)
        t = (n0 + np.arange(x.size)) / fs
        x = x * np.exp(2j * np.pi * cfo_hz * t) * amp / np.sqrt(np.mean(np.abs(x) ** 2))
        iq = np.empty(2 * x.size, "<i2")
        iq[0::2] = np.round(x.real)
        iq[1::2] = np.round(x.imag)
        return iq.tobytes()

    def test_load_cfo_power_png(self):
        rng = np.random.default_rng(7)
        w = self.writer(slot_len=23040)
        p = [self.ofdm_slot(rng, 1200.0), self.ofdm_slot(rng, 1200.0, n0=23040)]
        w.capture(payloads=p)
        r = self.attached(cur=0)
        snap = collect(r)[0]
        root = os.path.join(self.tmp, "rt")
        SV.Store(root, min_free=0).write(S.build_meta(r, snap, "h"), b"".join(snap.data))
        mpath = glob.glob(os.path.join(root, "sigmf", "*", "*.sigmf-meta"))[0]
        x, meta = R.load(mpath)
        self.assertEqual(x.dtype, np.complex64)
        self.assertEqual(x.size, 46080)
        self.assertEqual(R.int_field(meta["global"], "oai:wall_ns_first"), snap.eh.wall_ns_first)
        self.assertEqual(len(R.symbols(meta)), 28)
        auto = R.analyse(mpath, "auto")
        self.assertEqual(auto["derotated_hz"], 0.0)                   # cont_fo 0, sync CFO never applied
        self.assertAlmostEqual(auto["cfo_cp_residual_hz"], 1200.0, delta=30.0)
        self.assertGreater(auto["cp_rho"], 0.95)
        self.assertAlmostEqual(auto["power_dbfs"], 20 * np.log10(900.0 / 8192), delta=0.3)
        self.assertGreater(auto["occupancy"]["inband_fraction"], 0.98)
        cp = R.analyse(mpath, "cp")
        self.assertAlmostEqual(cp["derotated_hz"], 1200.0, delta=30.0)
        self.assertLess(abs(cp["cfo_cp_residual_hz"]), 30.0)
        man = R.analyse(mpath, "1200")
        self.assertLess(abs(man["cfo_cp_residual_hz"]), 30.0)
        try:
            import matplotlib  # noqa: F401
            png = os.path.join(self.tmp, "x.png")
            R.plot(auto, png)
            self.assertGreater(os.path.getsize(png), 1000)
        except ImportError:
            pass
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(R.main([mpath]), 0)
        self.assertIn("cfo_cp=1", out.getvalue())

    def test_size_mismatch_rejected(self):
        w = self.writer(slot_len=512)
        w.capture()
        r = self.attached(cur=0)
        snap = collect(r)[0]
        root = os.path.join(self.tmp, "rt")
        SV.Store(root, min_free=0).write(S.build_meta(r, snap, "h"), b"".join(snap.data))
        mpath = glob.glob(os.path.join(root, "sigmf", "*", "*.sigmf-meta"))[0]
        with open(mpath[:-len("meta")] + "data", "ab") as fh:
            fh.write(b"\x00\x00\x00\x00")
        with self.assertRaises(ValueError):
            R.load(mpath)


# ===================================================================================== a C-written ring
def find_c_writer():
    """The C side's mock_writer (unmodified iqsnap_ring_create + real-time functions driving a synthetic UE)."""
    cand = [os.environ.get("IQSNAP_C_WRITER", ""), os.path.join(SCRATCH_C, "bin", "mock_writer"),
            os.path.join(IQ, "ue_image", "test", "mock_writer")]
    for c in cand:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return None


def sim_word(t, a):
    """ue_image/test/iqs_sim.h sim_sample(): the 32-bit word of antenna a at device tick t."""
    return ((t * 2654435761) & 0xFFFFFFFF) ^ ((a * 0x9E3779B9) & 0xFFFFFFFF)


class CWriter(Base):
    """The Python reader against rings written by the C code (ue_image/src/executables via test/mock_writer)."""

    def setUp(self):
        Base.setUp(self)
        self.exe = find_c_writer()
        self.ns = os.path.join(IQ, "ue_image", "test", "run_in_ns.sh")
        if self.exe is None or not os.path.exists(self.ns):
            loud("C-WRITER INTEROP TESTS SKIPPED: no C mock writer binary (or run_in_ns.sh) found; "
                 "set IQSNAP_C_WRITER=/path/to/mock_writer")
            self.skipTest("no C mock writer binary")
        if shutil.which("unshare") is None:
            loud("C-WRITER INTEROP TESTS SKIPPED: unshare(1) not available")
            self.skipTest("no unshare")

    def in_ns(self, script, *args, timeout=60):
        env = dict(os.environ, MNT=tempfile.mkdtemp(prefix="ns.", dir=self.tmp), SIZE="64m")
        return subprocess.run([self.ns, "sh", "-c", script, "sh"] + list(args), stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, universal_newlines=True, timeout=timeout, env=env)

    def check_payload(self, eh, data, sd):
        n = eh.nsamps
        words = struct.unpack("<%dI" % n, data[0][: 4 * n])
        for i in list(range(0, n, 997)) + [n - 1]:
            self.assertEqual(words[i], sim_word(eh.t0_ticks + i, 0), "sample %d of entry %d" % (i, eh.pub_index))
        self.assertEqual(sum(d.len for d in sd), n)

    def test_offline_snapshot_of_c_ring(self):
        snap = os.path.join(self.tmp, "c_ring.bin")
        res = self.in_ns('"$1" --dir "$IQSNAP_TEST_DIR/ue" --captures 11 --resync-at 30000 --leave-odd '
                         '--exit-state closed --snapshot "$2"', self.exe, snap)
        self.assertEqual(res.returncode, 0, res.stdout[-1500:])
        info = json.loads([ln for ln in res.stdout.splitlines() if ln.startswith("{")][-1])
        shutil.copyfile(snap, self.path)                       # an ordinary uid-owned file: the UE is gone
        r = self.attached(cur=0)
        self.assertEqual(S.hex16(r.instance_id), info["instance_id"])
        self.assertEqual(r.h.file_size, L.DEFAULT_FILE_SIZE)
        got = []
        r.consume(got.append)
        pub = r.q[L.Q_PUB]
        self.assertEqual(pub, info["pub_count"])
        self.assertEqual(r.read_ok, min(pub, 8))
        self.assertEqual(r.lost, max(0, pub - 8))
        self.assertEqual((r.torn, r.corrupt), (0, 0))
        self.assertGreater(len(got), 3)
        for s in got:
            self.check_payload(s.eh, s.data, s.sd)
            self.assertEqual([d.slot for d in s.sd], [0, 1])
            self.assertEqual(s.sd[0].rx_slot_type, L.SLOT_DL)
        self.assertGreaterEqual(sum(r.aborted.values()), 1)     # the resync abort and/or the CLOSED abort-publish
        r.liveness(lambda s: None)
        self.assertEqual(r.state, "DEAD_CLEAN")                 # state word CLOSED, no write lock
        meta = S.build_meta(r, got[-1], "h")
        self.assertIsNone(SV.validate_meta(meta, len(b"".join(got[-1].data))))
        sm = SV.build_sigmf(meta, 0)
        self.assertEqual(sm["global"]["oai:rx_gain_applied_db"], 18)
        self.assertEqual(sm["annotations"][0]["core:label"].split()[1], "DL")

    def test_live_c_writer_with_sender_in_namespace(self):
        """The C writer (real create: root-owned tmpfs, OFD lock, heartbeat, requests) and the CLI sender run
        together in a private user namespace, where the sender's uid-0 and directory checks run unmodified."""
        root = os.path.join(self.tmp, "runtime")
        srv = ServerThread(root, min_free=0)
        try:
            script = ('"$1" --dir "$IQSNAP_TEST_DIR/ue" --realtime --seconds 4 --period-ms 100 > "$IQSNAP_TEST_DIR/w.out" 2>&1 & '
                      'sleep 0.5; "$2" -B "$3" --ring "$IQSNAP_TEST_DIR/ue/iqsnap.ring" --server 127.0.0.1:"$4" '
                      '--bind-ip 127.0.0.1 --duration 2.5 --no-pin --no-docker --request-every 0.4 '
                      '--state-dir "$IQSNAP_TEST_DIR/state" --drain-s 3; rc=$?; wait; exit $rc')
            res = self.in_ns(script, self.exe, sys.executable, os.path.join(IQ, "client", "iq_sender.py"),
                             str(srv.port))
        finally:
            srv.stop()
        line, kv = parse_summary(res.stdout)
        self.assertEqual(res.returncode, 0, res.stdout[-2500:])
        self.assertIsNotNone(line, res.stdout[-2500:])
        self.assertEqual(kv["ue_state"], "UP", line)
        self.assertEqual((kv["lost"], kv["torn"], kv["corrupt"], kv["queued_drop"]), ("0", "0", "0", "0"), line)
        self.assertGreaterEqual(int(kv["acked"]), 15, line)
        self.assertEqual(kv["acked"], kv["sent"], line)
        self.assertGreaterEqual(int(kv["req_ok"]), 2, line)
        self.assertEqual(kv["req_timeout"], "0", line)
        self.assertNotEqual(kv["copy_us_max"], "na", line)
        metas = sorted(glob.glob(os.path.join(root, "sigmf", "*", "*.sigmf-meta")))
        self.assertEqual(len(metas), int(kv["acked"]))
        sm = jload(metas[-1])
        t0 = sm["global"]["oai:t0_ticks"]
        with open(metas[-1][:-len("meta")] + "data", "rb") as fh:
            raw = fh.read()
        words = struct.unpack("<%dI" % (len(raw) // 4), raw)
        for i in range(0, len(words), 1009):
            self.assertEqual(words[i], sim_word(t0 + i, 0))
        self.assertTrue(any("REQUESTED" in jload(m)["global"]["oai:flags"] for m in metas))
        for m in metas[-5:]:                                   # spec 13.7: calibrated clock sits below the stamp
            g = jload(m)["global"]
            first, naive, cal = int(g["oai:wall_ns_first"]), int(g["oai:wall_naive_ns"]), int(g["oai:wall_cal_ns"])
            self.assertTrue(0 < first - cal < 50000000, (first, cal))
            self.assertLess(abs(naive - cal), 10000000)
            self.assertGreaterEqual(g["oai:wall_cal_spread_us"], 0.0)
            self.assertLess(abs(cal - time.time_ns()), 120 * S.NS)
        sys.stderr.write("\n  [C writer live interop: %s]\n" % line[:160])


# ===================================================================================== latest-first (2026-10-01)
def collect_latest(ring, room=1):
    got = []
    ring.consume_latest(got.append, lambda: room)
    return got


class LatestMode(Base):
    """--latest: the newest complete OK entry is sent; older unsent ones are skipped (never lost); ABORTED, torn and
    corrupt entries are never sent; every sent snapshot is whole slots."""

    def check_whole(self, s, nslots=2, slot_len=23040):
        self.assertEqual(s.eh.status, L.ENTRY_OK)
        self.assertEqual(s.eh.nslots, nslots)
        self.assertEqual([d.len for d in s.sd], [slot_len] * nslots)
        self.assertEqual(len(s.data[0]), nslots * slot_len * 4)
        self.assertEqual(s.data[0], stamp(s.pub_index, nslots * slot_len))

    def test_newest_first_and_skip_accounting(self):
        w = self.writer(slot_len=23040)
        w.tick(5)
        for _ in range(5):
            w.capture()
        r = self.attached(cur=0)
        got = collect_latest(r)
        self.assertEqual([s.pub_index for s in got], [4])           # the newest, not the oldest
        self.assertEqual((r.skipped, r.lost, r.torn), (4, 0, 0))
        self.check_whole(got[0])
        for _ in range(3):
            w.capture()
        self.assertEqual([s.pub_index for s in collect_latest(r, room=0)], [])   # no room: nothing sent, nothing decided
        got = collect_latest(r)
        self.assertEqual([s.pub_index for s in got], [7])
        self.assertEqual(r.skipped, 6)
        self.assertEqual([s.pub_index for s in collect_latest(r)], [])           # nothing newer: nothing sent
        self.check_whole(got[0])

    def test_aged_out_entries_are_skipped_not_lost(self):
        w = self.writer(n_entries=4, slot_len=512)
        for _ in range(10):                                         # 6 entries overwritten before the reader looks
            w.capture()
        r = self.attached(cur=0)
        got = collect_latest(r)
        self.assertEqual([s.pub_index for s in got], [9])
        self.assertEqual((r.skipped, r.lost), (9, 0))
        self.check_whole(got[0], slot_len=512)

    def test_aborted_newest_never_sent(self):
        w = self.writer(slot_len=512)
        w.capture()                                                 # 0: OK
        w.open()
        w.add_slot()
        w.discontinuity()                                           # 1: ABORTED_DISCONT, 1 slot
        r = self.attached(cur=0)
        got = collect_latest(r)
        self.assertEqual([s.pub_index for s in got], [0])           # falls back to the newest OK one
        self.assertEqual(r.aborted[L.ENTRY_ABORTED_DISCONT], 1)
        self.check_whole(got[0], slot_len=512)

    def test_torn_newest_falls_back_to_older_complete(self):
        w = self.writer(n_entries=2, slot_len=1024)
        w.capture()
        w.capture()
        r = self.attached(cur=0)
        fired = []

        def hook(k):
            if not fired:
                fired.append(k)
                w.open()                                            # lands in entry 0's slot... see below
        r.test_hook = hook
        got = collect_latest(r)
        # the newest (1) is read first; the writer opening entry 2 overwrites slot 0 (entry 0), not entry 1, so entry 1
        # is still complete and is sent; entry 0 is then not needed. No torn data is ever delivered.
        self.assertEqual([s.pub_index for s in got], [1])
        self.check_whole(got[0], slot_len=1024)


class LatestEndToEnd(EndToEnd):
    def test_cli_latest_100hz(self):
        """100 captures/s, --latest: only whole OK snapshots arrive, in increasing pub_index, all 2 x 23,040 samples;
        sent + skipped + aborted + torn + corrupt account for every entry published after the start cursor."""
        w = self.writer(slot_len=23040)
        stop = threading.Event()
        th = threading.Thread(target=self.run_writer, args=(w, stop, 100.0))
        th.start()
        out = io.StringIO()
        old = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGUSR1)}
        saved_log = S.log
        S.log = lambda m: out.write("LOG " + m + "\n")
        try:
            with contextlib.redirect_stdout(out):
                rc = S.main(self.argv(2.5, ["--latest", "--inflight", "2"]))
        finally:
            S.log = saved_log
            for s, h in old.items():
                signal.signal(s, h)
            stop.set()
            th.join()
        line, kv = parse_summary(out.getvalue())
        self.assertEqual(rc, 0, out.getvalue()[-2000:])
        self.assertIsNotNone(line, out.getvalue()[-2000:])
        for k in SUMMARY_KEYS:
            self.assertIn(k, kv, k)
        for k in ("mode", "skipped", "sent_per_s", "age_ack_ms_p50", "age_ack_ms_p95", "age_send_ms_p50"):
            self.assertIn(k, kv, k)
        self.assertEqual(kv["mode"], "latest")
        self.assertEqual(kv["resume_src"], "latest")
        self.assertEqual((kv["lost"], kv["corrupt"], kv["queued_drop"]), ("0", "0", "0"))
        sent, acked = int(kv["sent"]), int(kv["acked"])
        self.assertGreaterEqual(acked, 20)
        self.assertEqual(sent, acked)
        self.assertEqual(int(kv["bytes"]), sent * 184320)
        handled = sent + int(kv["skipped"]) + int(kv["aborted"]) + int(kv["torn"]) + int(kv["corrupt"])
        self.assertLessEqual(handled, int(kv["published"]) - int(kv["resumed_from"]))
        self.assertGreaterEqual(handled, int(kv["published"]) - int(kv["resumed_from"]) - 3)   # the last passes
        metas = sorted(glob.glob(os.path.join(self.root, "sigmf", "*", "*.sigmf-meta")))
        self.assertEqual(len(metas), acked)
        idx = []
        for m in metas:
            j = jload(m)
            idx.append(int(j["global"]["oai:pub_index"]))
            self.assertEqual(j["global"]["oai:status_name"], "OK")
            self.assertEqual([a["core:sample_count"] for a in j["annotations"]], [23040, 23040])
            self.assertEqual(os.path.getsize(m.replace(".sigmf-meta", ".sigmf-data")), 184320)
        self.assertEqual(sorted(idx), sorted(set(idx)))                 # no duplicates
        self.assertNotEqual(kv["age_ack_ms_p50"], "na")


# ===================================================================================== signal report (DL of the IQ slice)
@unittest.skipIf(np is None, "numpy not installed")
class SignalReport(unittest.TestCase):
    N, CP0, CP, FS, FSC, FCO, NRB = 1536, 132, 108, 46.08e6, 8192.0, 900, 106

    def build(self, cfo_hz=300.0, used_prbs=range(0, 50), clip=False):
        """2 DL slots + 1 UL slot of synthetic OFDM: QPSK on used_prbs, noise elsewhere, a CFO, optional clipping."""
        import signal_report as SR
        rng = np.random.default_rng(1)
        ann, chunks, off = [], [], 0
        for k, kind in enumerate(("DL", "DL", "UL")):
            slot = []
            for sym in range(14):
                X = np.zeros(self.N, complex)
                if kind == "DL":
                    for p in used_prbs:
                        b = (self.FCO + 12 * p + np.arange(12)) % self.N
                        X[b] = (rng.choice([-1, 1], 12) + 1j * rng.choice([-1, 1], 12))
                x = np.fft.ifft(X) * self.N / 40.0 * 60
                cp = self.CP0 if sym == 0 else self.CP
                slot.append(np.concatenate([x[-cp:], x]))
            v = np.concatenate(slot)
            assert v.size == 23040, v.size
            ann.append({"core:sample_start": off, "core:sample_count": v.size, "core:label": "f0.s%d %s" % (k, kind)})
            chunks.append(v)
            off += v.size
        x = np.concatenate(chunks)
        x = x + (rng.standard_normal(x.size) + 1j * rng.standard_normal(x.size)) * 2.0     # noise floor
        x = x * np.exp(2j * np.pi * cfo_hz * np.arange(x.size) / self.FS)
        if clip:
            x[1000:1100] = self.FSC * (1 + 1j)
        raw = np.empty(2 * x.size, "<i2")
        raw[0::2] = np.clip(np.round(x.real), -self.FSC, self.FSC - 1)
        raw[1::2] = np.clip(np.round(x.imag), -self.FSC, self.FSC - 1)
        meta = {"global": {"core:sample_rate": self.FS, "oai:full_scale": self.FSC, "oai:ofdm_symbol_size": self.N,
                           "oai:nb_prefix_samples0": self.CP0, "oai:nb_prefix_samples": self.CP, "oai:n_rb_dl": self.NRB,
                           "oai:first_carrier_offset": self.FCO, "oai:rx_gain_applied_db": 70.0, "oai:cont_fo_hz": 250.0,
                           "oai:static_flags": 0x04, "oai:sync_cfo_hz": 260, "oai:instance_id": "00000000000000ab",
                           "oai:pub_index": 7, "oai:antenna": 0, "oai:n_ant": 1},
                "captures": [{"core:frequency": 5508.3e6, "core:datetime": "2026-10-07T00:00:00.000000Z"}],
                "annotations": ann}
        return SR, meta, raw.tobytes()

    def test_known_signal(self):
        SR, meta, payload = self.build()
        r = SR.report(meta, payload)
        self.assertEqual((r["dl_slots"], r["dl_symbols"]), (2, 28))          # the UL slot is left out
        self.assertAlmostEqual(r["cfo_raw_hz"], 300.0, delta=30)
        self.assertAlmostEqual(r["ue_fo_applied_hz"], 250.0)
        self.assertAlmostEqual(r["cfo_residual_hz"], 50.0, delta=30)          # how far off the UE's own correction is
        self.assertEqual(len(r["prb_snr_db"]), 106)
        self.assertGreater(min(r["prb_snr_db"][:50]), 20)                    # used PRBs well above the floor
        self.assertLess(max(r["prb_snr_db"][50:]), 6)                        # unused PRBs at the floor
        self.assertGreater(min(r["prb_occupancy"][:50]), 0.95)
        self.assertLess(max(r["prb_occupancy"][50:]), 0.05)
        self.assertAlmostEqual(r["occupancy"], 50 / 106.0, delta=0.03)
        self.assertAlmostEqual(r["occupied_snr_db"], 29.3, delta=1.5)        # 2*N*(1.5)^2/8 per bin
        self.assertFalse(r["clipping"])
        self.assertGreater(r["headroom_db"], 0)
        self.assertAlmostEqual(r["input_power_rel_db"], r["power_dbfs"] - 70.0, places=1)
        self.assertIsNone(r["input_power_dbm"])                              # not calibrated
        json.dumps(r, allow_nan=False)                                       # JSON-safe
        self.assertLess(len(json.dumps(r)), 4096)

    def test_clipping_flagged(self):
        SR, meta, payload = self.build(clip=True)
        r = SR.report(meta, payload)
        self.assertTrue(r["clipping"])
        self.assertGreater(r["clip_samples"], 100)
        self.assertLess(r["headroom_db"], 0.1)


if __name__ == "__main__":
    unittest.main(verbosity=1)
