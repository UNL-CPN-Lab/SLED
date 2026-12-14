#!/usr/bin/env python3
# Code written by Anthropic Claude (Claude Code), direction by Avhi Biswas (2026).
"""iq_sender.py: the IQ slice's host reader and sender (UE host, outside the softmodem container).

Reads the iqsnap ring that nr-uesoftmodem writes into host tmpfs (/dev/shm/iqsnap/ue/iqsnap.ring), saves every
published snapshot as a SigMF pair on this host (config_iq.UE_SIGMF_DIR, tmpfs), and sends the same bytes over the
IQ slice's PDU session (oaitun_ue1p5, SD5) to iq_server.py at 10.55.0.10:9520, which stores the pair unchanged.
The server answers each recording with a signal report (power, clipping, frequency offset, spectrum per PRB,
occupancy: signal_report.py) on the same connection, the IQ slice's downlink; it is saved beside the pair here.

Spec: docs/three_slices/IQSNAP_SPEC_v1.0.md rev 3, sections 6.2 (reader), 13 (host reader protocol) and
14 (transport). Section numbers in the comments below refer to that file.

Standard library only, Python 3.9+ (the UE host has 3.12). It needs iqsnap_layout.py and config_iq.py, found
next to this file or one directory up (the iq_slice/ layout), and sigmf_meta.py beside them.

What it does to the ring (spec 12, 13.2, T0.5):
  * maps the whole file read-only and never changes its size or name, never creates it, never locks it;
  * only with --request-every or --pause does it open the file read-write, and then it maps page 1 (the host
    control page) only, and writes only: req_seq, reader_hb_ns, reader_cursor, and (pause owner only) the
    three pause words;
  * liveness uses F_OFD_GETLK only, which reports the UE's write lock and acquires nothing.

Run it through run_iq_sender.sh (pins to cores 14-19). Prints one SUMMARY line at the end.
"""
import argparse
import collections
import errno
import fcntl
import json
import math
import mmap
import os
import platform
import select
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zlib

_HERE = os.path.dirname(os.path.abspath(__file__))
for _d in (_HERE, os.path.dirname(_HERE)):
    if all(os.path.exists(os.path.join(_d, f)) for f in ("iqsnap_layout.py", "config_iq.py", "sigmf_meta.py")):
        if _d not in sys.path:
            sys.path.insert(0, _d)
        break
else:
    sys.stderr.write("iq_sender: iqsnap_layout.py, config_iq.py and sigmf_meta.py not found next to %s or one level up.\n"
                     "Copy the iq_slice/ directory (client/ plus those two files), not client/ alone.\n" % _HERE)
    sys.exit(2)

import config_iq as C          # noqa: E402
import iqsnap_layout as L      # noqa: E402
import sigmf_meta as SM        # noqa: E402

PROTO = 1
F_OFD_GETLK = getattr(fcntl, "F_OFD_GETLK", 36)   # 36 on Linux; fcntl exports it from Python 3.9 (F33)
_FLOCK_FMT = "hhqqi4x"                              # native struct flock, 32 B (F33)
NS = 1000000000

# ack codes (spec 14)
ACK_WRITTEN, ACK_DUP, ACK_CRC, ACK_DISK, ACK_BADMETA = 0, 1, 2, 3, 4


def log(msg):
    sys.stdout.write("%s iq_sender: %s\n" % (time.strftime("%H:%M:%S"), msg))
    sys.stdout.flush()


def writer_alive(fd):
    """True while some process holds a write lock on the ring: the UE (spec D-10, 13.1).
    Works on a read-only fd, acquires nothing, and sees only write locks."""
    fl = struct.pack(_FLOCK_FMT, fcntl.F_RDLCK, os.SEEK_SET, 0, 0, 0)
    return struct.unpack(_FLOCK_FMT, fcntl.fcntl(fd, F_OFD_GETLK, fl))[0] != fcntl.F_UNLCK


def address_of_interface(name):
    """IPv4 address on an interface (same ioctl as app_layer/common/protocol.py:328). Tunnel addresses change
    on every re-attach, so this is resolved again on every connect."""
    sioc_gifaddr = 0x8915
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        packed = struct.pack("256s", name.encode()[:15])
        return socket.inet_ntoa(fcntl.ioctl(sock.fileno(), sioc_gifaddr, packed)[20:24])
    except OSError as error:
        raise OSError("no IPv4 address on %r: %s (is the PDU session up?)" % (name, error))
    finally:
        sock.close()


def finite(x):
    """JSON has no NaN/Infinity: map them to None."""
    return x if (isinstance(x, float) and math.isfinite(x)) or not isinstance(x, float) else None


def hex16(v):
    return "%016x" % (v & 0xFFFFFFFFFFFFFFFF)


def parse_cpuset(text):
    """'0-7,10' -> {0..7, 10}."""
    out = set()
    for part in text.strip().split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            out.update(range(int(a), int(b) + 1))
        else:
            out.add(int(part))
    return out


def docker_inspect(container, fmt, timeout=5.0):
    """Container metadata only (never exec). Returns the output, or None if docker is not usable here."""
    try:
        res = subprocess.run(["docker", "inspect", "-f", fmt, container], stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, timeout=timeout, universal_newlines=True)
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    return res.stdout.strip()


def parse_docker_time_ns(text):
    """'2026-10-01T05:27:00.123456789Z' -> epoch ns (UTC)."""
    text = text.strip()
    if text.endswith("Z"):
        text = text[:-1]
    frac = "0"
    if "." in text:
        text, frac = text.split(".", 1)
    base = time.strptime(text, "%Y-%m-%dT%H:%M:%S")
    secs = int(_timegm(base))
    frac = (frac + "000000000")[:9]
    return secs * NS + int(frac)


def _timegm(tm):
    import calendar
    return calendar.timegm(tm)


# ===================================================================================== clock (spec 13.7)
class ClockCal(object):
    """Calibrated wall clock: the lower envelope, over a 10 s window, of wall_ns - end_tick_ns, where end_tick is
    the last sample of the read that preceded the CLOCK_REALTIME stamp (ticks + first_sym + read_block_size).
    Offsets are kept as Python ints: epoch ns (~1.8e18) does not fit a double exactly."""

    def __init__(self, fs, first_sym, window_s):
        self.fs = float(fs)
        self.first_sym = int(first_sym)
        self.window_ns = int(window_s * NS)
        self.samples = collections.deque()      # (wall_ns, offset_ns)

    def tick_ns(self, ticks):
        return int(round(ticks * 1e9 / self.fs))

    def add(self, wall_ns, ticks, rbs):
        if self.fs <= 0 or wall_ns <= 0:
            return
        off = wall_ns - self.tick_ns(ticks + self.first_sym + rbs)
        self.samples.append((wall_ns, off))
        while self.samples and self.samples[0][0] < wall_ns - self.window_ns:
            self.samples.popleft()

    def ready(self):
        return bool(self.samples)

    def offset(self):
        return min(o for _w, o in self.samples)

    def spread_us(self):
        """Median minus minimum of the window, in microseconds: how far a typical stamp sits above the envelope."""
        offs = sorted(o for _w, o in self.samples)
        return (offs[len(offs) // 2] - offs[0]) / 1000.0

    def wall_of_tick(self, ticks):
        return self.offset() + self.tick_ns(ticks)


class TscCal(object):
    """TSC frequency from (tsc_first, slot-0 wall_ns) pairs of consumed entries (for copy_us_max, spec 13.8)."""

    def __init__(self):
        self.first = None
        self.last = None

    def add(self, tsc, wall_ns):
        if tsc <= 0 or wall_ns <= 0:
            return
        if self.first is None:
            self.first = (tsc, wall_ns)
        self.last = (tsc, wall_ns)

    def hz(self):
        if self.first is None or self.last is None:
            return None
        dw = self.last[1] - self.first[1]
        dt = self.last[0] - self.first[0]
        if dw < NS // 2 or dt <= 0:
            return None
        return dt * 1e9 / dw


# ===================================================================================== the ring (spec 13.2-13.6)
class Snapshot(object):
    __slots__ = ("instance_id", "pub_index", "eh", "sd", "data")

    def __init__(self, instance_id, eh, sd, data):
        self.instance_id = instance_id
        self.pub_index = eh.pub_index
        self.eh = eh
        self.sd = sd
        self.data = data


class Ring(object):
    """One attached ring file. The methods are synchronous and single-threaded; the CLI drives them."""

    def __init__(self, path, rw=False, expected_uid=0, check_dirs=True, container=C.UE_CONTAINER,
                 send_aborted=False, pause_level=0, force=False, docker=docker_inspect, use_docker=True,
                 poll_ms=C.POLL_MS):
        self.path = path
        self.rw = rw
        self.expected_uid = expected_uid
        self.check_dirs = check_dirs
        self.container = container
        self.send_aborted = send_aborted
        self.pause_level = pause_level
        self.force = force
        self.docker = docker
        self.use_docker = use_docker
        self.poll_ms = poll_ms
        self.nonce = 0
        if pause_level:
            while self.nonce == 0:
                self.nonce = int.from_bytes(os.urandom(8), "little")
        # mapping
        self.fd = None
        self.mm = None
        self.mv = None
        self.q = None
        self.ctl = None
        self.cmv = None
        self.cq = None
        self.ci = None
        self.h = None                   # HDR_STATIC tuple from the attach copy
        self.instance_id = None
        self.st_dev = self.st_ino = None
        self.file_size = 0
        self.n_entries = self.stride = self.cap = self.spe = self.n_ant = self.ant_bytes = 0
        self.last_pub = 0
        self.cur = None                 # next pub_index to read; None until resume decides
        self.ever_attached = False
        self.prev_instance = None
        self.state = "INIT"
        self.attach_note = ""
        self.last_attach_try = -1e9
        self.orphan_warned = False
        self.was_orphan = False
        self.first_consumed = False
        # heartbeat
        self.hb = None                  # last consistent HB tuple
        self.hb_read_mono = None
        self.last_hb_slots = None
        self.last_hb_change = None      # monotonic time hb_slots last advanced
        self.writer_alive_cached = False
        self.docker_cache = (None, -1e9)
        # counters (spec 13.8)
        self.published = 0
        self.read_ok = self.lost = self.torn = self.corrupt = 0
        self.skipped = 0                # --latest: published entries never sent because a newer one was chosen
        self.aborted = collections.Counter()
        self.delivered = 0
        self.orphaned = 0
        self.instances = 0
        self.req_sent = self.req_ok = self.req_timeout = self.req_unsynced = 0
        self.pending_reqs = []          # [{r, attempts, elapsed, deferred, issued}]
        self.last_sent = 0
        self.pause_conflicts = 0
        self.conflict_owners = set()
        self.corrupt_notes = 0
        self.test_hook = None           # selftest: called between the data copy and the second seq load
        self.on_new_instance = None     # callback(ring) after an attach to an instance not seen before
        self.clock = None
        self.tsc = TscCal()

    # ------------------------------------------------------------------ attach (13.2)
    def _dir_ok(self, d):
        try:
            st = os.lstat(d)
        except FileNotFoundError:
            return "missing directory %s" % d
        if not stat.S_ISDIR(st.st_mode):
            return "%s is not a real directory (symlink or file)" % d
        if st.st_uid != self.expected_uid:
            return "%s is owned by uid %d, expected %d" % (d, st.st_uid, self.expected_uid)
        if st.st_mode & 0o022:
            return "%s is group- or world-writable (mode %o)" % (d, st.st_mode & 0o777)
        return None

    def attach(self):
        """Returns True when attached. Otherwise self.state says why (MISSING, DETACHED, STALE_CORRUPT, REFUSED)."""
        self.last_attach_try = time.monotonic()
        if self.check_dirs:
            ring_dir = os.path.dirname(self.path)
            for d in (os.path.dirname(ring_dir), ring_dir):
                why = self._dir_ok(d)
                if why:
                    return self._attach_fail("MISSING" if why.startswith("missing") else "REFUSED", why)
        flags = (os.O_RDWR if self.rw else os.O_RDONLY) | os.O_CLOEXEC | os.O_NOFOLLOW
        try:
            fd = os.open(self.path, flags)
        except FileNotFoundError:
            return self._attach_fail("MISSING", "no ring at %s" % self.path)
        except OSError as e:
            if e.errno in (errno.EACCES, errno.EPERM) and self.rw:
                return self._attach_fail("REFUSED", "requests/pause need write access to the ring (root, or the "
                                                    "trusted file_gid with mode 0660/0664): %s" % e)
            if e.errno == errno.ELOOP:
                return self._attach_fail("REFUSED", "%s is a symlink" % self.path)
            return self._attach_fail("REFUSED", "open %s: %s" % (self.path, e))
        ok = False
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                return self._attach_fail("REFUSED", "%s is not a regular file" % self.path)
            if st.st_uid != self.expected_uid:
                return self._attach_fail("REFUSED", "ring owned by uid %d, expected %d" % (st.st_uid, self.expected_uid))
            page0 = os.pread(fd, L.HDR_SIZE, 0)       # a pread cannot SIGBUS; page 0 so the state word is included
            if (len(page0) < L.HDR_SIZE or page0[0:8] == b"\x00" * 8 or st.st_size < L.ENTRIES_OFF
                    or st.st_size % L.PAGE != 0):
                return self._attach_fail("DETACHED" if writer_alive(fd) else "STALE_CORRUPT",
                                         "short, empty or odd-sized ring (size %d)" % st.st_size)
            h = L.HDR_STATIC.unpack_from(page0, 0)
            live = L.HDR_LIVE.unpack_from(page0, 0x200)
            if h.magic != L.MAGIC_U64:
                return self._attach_fail("DETACHED" if writer_alive(fd) else "STALE_CORRUPT",
                                         "magic %016x is not OAIQSNAP" % h.magic)
            kind, why = L.validate_static(h, live, st_size=None)
            if kind is not None:
                return self._attach_fail("REFUSED", why)
            if h.file_size != st.st_size:
                return self._attach_fail("DETACHED" if writer_alive(fd) else "STALE_CORRUPT",
                                         "file_size %d != st_size %d" % (h.file_size, st.st_size))
            mm = mmap.mmap(fd, st.st_size, flags=mmap.MAP_SHARED, prot=mmap.PROT_READ)
            if hasattr(mmap, "MADV_NOHUGEPAGE"):          # spec 11 guard 2 (Python 3.8+)
                try:
                    mm.madvise(mmap.MADV_NOHUGEPAGE)
                except (OSError, ValueError):
                    pass
            mv = memoryview(mm)
            q = mv.cast("Q")
            if q[L.Q_MAGIC] != L.MAGIC_U64 or q[L.Q_INSTANCE] != h.instance_id:
                q.release()
                mv.release()
                mm.close()
                return self._attach_fail("DETACHED" if writer_alive(fd) else "STALE_CORRUPT",
                                         "page 0 changed between the copy and the mapping")
            ctl = cmv = cq = ci = None
            if self.rw:
                ctl = mmap.mmap(fd, L.CTL_SIZE, flags=mmap.MAP_SHARED, prot=mmap.PROT_READ | mmap.PROT_WRITE,
                                offset=L.CTL_OFF)
                if hasattr(mmap, "MADV_NOHUGEPAGE"):
                    try:
                        ctl.madvise(mmap.MADV_NOHUGEPAGE)
                    except (OSError, ValueError):
                        pass
                cmv = memoryview(ctl)
                cq = cmv.cast("Q")
                ci = cmv.cast("I")
            ok = True
        finally:
            if not ok:
                os.close(fd)
        new_instance = h.instance_id != self.prev_instance
        self.fd, self.mm, self.mv, self.q = fd, mm, mv, q
        self.ctl, self.cmv, self.cq, self.ci = ctl, cmv, cq, ci
        self.h = h
        self.instance_id = h.instance_id
        self.st_dev, self.st_ino = st.st_dev, st.st_ino
        self.file_size = h.file_size
        self.n_entries, self.stride, self.cap = h.n_entries, h.entry_stride, h.cap_samples
        self.spe, self.n_ant, self.ant_bytes = h.slots_per_entry, h.n_ant, h.cap_samples * 4
        pub = q[L.Q_PUB]
        self.last_pub = pub
        self.published = pub
        if not self.ever_attached:
            self.cur = None                                   # resume (13.9) decides
        elif new_instance:
            self.cur = max(0, pub - self.n_entries)           # every entry of a new instance is unseen (spec 12)
        else:
            self.cur = min(pub, max(self.cur if self.cur is not None else pub, pub - self.n_entries, 0))
        if new_instance:
            self.instances += 1
            self.clock = ClockCal(h.sample_rate_hz, h.first_sym_samp, C.CLOCK_WINDOW_S)
            self.tsc = TscCal()
            self.hb = None
            self.last_hb_slots = None
            self.last_hb_change = None
            self.first_consumed = False
            self.last_sent = 0                                # req_seq starts at 0 in a new file (13.6)
        self.ever_attached = True
        self.prev_instance = h.instance_id
        self.orphan_warned = False
        self.was_orphan = False
        self.state = "ATTACHED"
        self.attach_note = ""
        log("attached %s instance=%s image=%s entries=%d stride=%d size=%d pub_count=%d mode=%s"
            % (self.path, hex16(h.instance_id), L.cstr(h.image), h.n_entries, h.entry_stride, h.file_size, pub,
               "rw" if self.rw else "ro"))
        if self.rw:
            if self.pause_level:
                self.pause_refresh()                          # right after every attach and every REPLACED
            if new_instance:
                for req in self.pending_reqs:                 # re-issue outstanding requests into the new file
                    req["r"] = self._next_req()
                    self.cq[L.CQ_REQ] = req["r"]
                    self.last_sent = req["r"]
                    req["elapsed"] = 0.0
        if new_instance and self.on_new_instance is not None:
            self.on_new_instance(self)
        return True

    def _attach_fail(self, state, why):
        if state != self.state or why != self.attach_note:
            log("ring not attached: %s (%s)" % (state, why))
        self.state = state
        self.attach_note = why
        return False

    @property
    def attached(self):
        return self.mm is not None

    def detach(self, state, why=""):
        """Drop every view and close. Never touches the mapping again."""
        for v in (self.q, self.mv, self.cq, self.ci, self.cmv):
            if v is not None:
                try:
                    v.release()
                except Exception:
                    pass
        for m in (self.mm, self.ctl):
            if m is not None:
                try:
                    m.close()
                except Exception:
                    pass
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
        self.fd = self.mm = self.mv = self.q = self.ctl = self.cmv = self.cq = self.ci = None
        if state != self.state:
            log("detached: %s %s" % (state, why))
        self.state = state
        self.attach_note = why

    # ------------------------------------------------------------------ consume (13.4)
    def _gone(self, why):
        self.detach("DETACHED" if writer_alive(self.fd) else "STALE_CORRUPT", why)

    def _insane(self, k, eh, sd):
        """Spec 6.2 checks. Cannot fail unless a writer or reader has a bug."""
        if eh.pub_index != k:
            return "pub_index %d != %d" % (eh.pub_index, k)
        if eh.status not in L.STATUS_NAMES or eh.status == L.ENTRY_WRITING:
            return "status %d" % eh.status
        if eh.nslots > self.spe:
            return "nslots %d > slots_per_entry %d" % (eh.nslots, self.spe)
        if eh.nsamps > self.cap:
            return "nsamps %d > cap %d" % (eh.nsamps, self.cap)
        if eh.n_ant != self.n_ant:
            return "n_ant %d != %d" % (eh.n_ant, self.n_ant)
        off = 0
        for i, d in enumerate(sd):
            if d.offset != off:
                return "slot %d offset %d != %d" % (i, d.offset, off)
            if d.ticks != eh.t0_ticks + d.offset:
                return "slot %d ticks %d != t0+offset %d" % (i, d.ticks, eh.t0_ticks + d.offset)
            off += d.len
        if off != eh.nsamps:
            return "nsamps %d != sum(len) %d" % (eh.nsamps, off)
        return None

    def consume(self, deliver):
        """One pass. deliver(Snapshot) is called for every OK entry (and aborted ones with --send-aborted)."""
        if self.mm is None:
            return
        if os.fstat(self.fd).st_size != self.file_size:        # one syscall per pass (13.4)
            return self._gone("file size changed")
        q = self.q
        if q[L.Q_MAGIC] != L.MAGIC_U64 or q[L.Q_INSTANCE] != self.instance_id:
            return self._gone("page 0 no longer this instance (same-size refill?)")
        pub = q[L.Q_PUB]
        if pub < self.last_pub:
            return self._gone("pub_count went backwards %d -> %d" % (self.last_pub, pub))
        self.last_pub = pub
        self.published = pub
        self._read_hb_for_clock()
        if self.cur is None:
            return
        n = self.n_entries
        if pub - self.cur > n:
            self.lost += pub - n - self.cur
            self.cur = pub - n
        mv = self.mv
        while self.cur < pub:
            k = self.cur
            base = L.ENTRIES_OFF + (k % n) * self.stride
            s1 = q[base // 8]
            if s1 != 2 * k + 2:                                 # overwritten, or being overwritten by k+N
                self.lost += 1
                self.cur += 1
                continue
            eh = L.ENTRY.unpack_from(mv, base)
            ns = min(eh.nslots, self.spe)                       # clamp before slicing: a torn header is not an error
            sd = [L.SLOT.unpack_from(mv, base + L.SLOTS_OFF + 64 * i) for i in range(ns)]
            nsamps = min(eh.nsamps, self.cap)
            nant = min(eh.n_ant, self.n_ant)
            d0 = base + L.ENTRY_DATA_OFF
            data = [bytes(mv[d0 + a * self.ant_bytes: d0 + a * self.ant_bytes + nsamps * 4]) for a in range(nant)]
            if self.test_hook is not None:
                self.test_hook(k)
            s2 = q[base // 8]
            if s2 != s1:
                self.torn += 1
                self.cur += 1
                continue
            why = self._insane(k, eh, sd)
            if why:
                self.corrupt += 1
                if self.corrupt_notes < 5:
                    self.corrupt_notes += 1
                    log("corrupt entry %d: %s" % (k, why))
                self.cur += 1
                continue
            self.read_ok += 1
            self.first_consumed = True
            for d in sd:
                if self.clock is not None:
                    self.clock.add(d.wall_ns, d.ticks, d.read_block_size)
            if sd:
                self.tsc.add(eh.tsc_first, sd[0].wall_ns)
            if eh.status == L.ENTRY_OK:
                self._request_seen(eh)
            else:
                self.aborted[eh.status] += 1
            if eh.status == L.ENTRY_OK or self.send_aborted:
                self.delivered += 1
                deliver(Snapshot(self.instance_id, eh, sd, data))
            self.cur += 1
        if self.rw and self.mm is not None:
            self.cq[L.CQ_RHB] = time.time_ns()
            self.cq[L.CQ_CUR] = self.cur
            if self.pause_level:
                self.pause_refresh()

    # ------------------------------------------------------------------ latest-first (2026-10-01)
    def _read_one(self, k):
        """Seqlock read of entry k (the same steps as consume): ("ok", eh, sd, data), or ("lost"|"torn"|"corrupt",)."""
        q, n, mv = self.q, self.n_entries, self.mv
        base = L.ENTRIES_OFF + (k % n) * self.stride
        s1 = q[base // 8]
        if s1 != 2 * k + 2:                                     # overwritten, or being overwritten by k+N
            return ("lost",)
        eh = L.ENTRY.unpack_from(mv, base)
        ns = min(eh.nslots, self.spe)
        sd = [L.SLOT.unpack_from(mv, base + L.SLOTS_OFF + 64 * i) for i in range(ns)]
        nsamps = min(eh.nsamps, self.cap)
        nant = min(eh.n_ant, self.n_ant)
        d0 = base + L.ENTRY_DATA_OFF
        data = [bytes(mv[d0 + a * self.ant_bytes: d0 + a * self.ant_bytes + nsamps * 4]) for a in range(nant)]
        if self.test_hook is not None:
            self.test_hook(k)
        if q[base // 8] != s1:
            return ("torn",)
        why = self._insane(k, eh, sd)
        if why:
            if self.corrupt_notes < 5:
                self.corrupt_notes += 1
                log("corrupt entry %d: %s" % (k, why))
            return ("corrupt",)
        return ("ok", eh, sd, data)

    def consume_latest(self, deliver, room):
        """--latest: when room() > 0, deliver the NEWEST published entry with status OK that is newer than the last one
        delivered. Unsent older entries are counted as skipped (by design), never as lost. Only complete OK entries
        are ever delivered (same seqlock and sanity checks as consume); ABORTED, torn and corrupt ones are never sent."""
        if self.mm is None:
            return
        if os.fstat(self.fd).st_size != self.file_size:
            return self._gone("file size changed")
        q = self.q
        if q[L.Q_MAGIC] != L.MAGIC_U64 or q[L.Q_INSTANCE] != self.instance_id:
            return self._gone("page 0 no longer this instance (same-size refill?)")
        pub = q[L.Q_PUB]
        if pub < self.last_pub:
            return self._gone("pub_count went backwards %d -> %d" % (self.last_pub, pub))
        self.last_pub = pub
        self.published = pub
        self._read_hb_for_clock()
        if self.cur is None:
            return
        n = self.n_entries
        if pub - self.cur > n:                                  # aged out of the ring before we wanted them
            self.skipped += pub - n - self.cur
            self.cur = pub - n
        if pub > self.cur and room() > 0:
            for k in range(pub - 1, self.cur - 1, -1):          # newest first
                r = self._read_one(k)
                if r[0] != "ok":
                    if r[0] == "torn":
                        self.torn += 1
                    elif r[0] == "corrupt":
                        self.corrupt += 1
                    else:
                        self.skipped += 1
                    continue
                _ok, eh, sd, data = r
                self.read_ok += 1
                self.first_consumed = True
                for d in sd:
                    if self.clock is not None:
                        self.clock.add(d.wall_ns, d.ticks, d.read_block_size)
                if sd:
                    self.tsc.add(eh.tsc_first, sd[0].wall_ns)
                if eh.status != L.ENTRY_OK:                     # never send an aborted capture in latest mode
                    self.aborted[eh.status] += 1
                    continue
                self._request_seen(eh)
                self.skipped += k - self.cur                    # older entries not yet examined: left behind
                self.delivered += 1
                deliver(Snapshot(self.instance_id, eh, sd, data))
                break
            self.cur = pub                                      # everything up to pub has been decided
        if self.rw and self.mm is not None:
            self.cq[L.CQ_RHB] = time.time_ns()
            self.cq[L.CQ_CUR] = self.cur
            if self.pause_level:
                self.pause_refresh()

    # ------------------------------------------------------------------ heartbeat (13.5)
    def read_heartbeat(self):
        q = self.q
        for _ in range(3):
            s1 = q[L.Q_HB_SEQ]
            if s1 & 1:
                continue
            hb = L.HB.unpack_from(self.mv, L.HB.at)
            s2 = q[L.Q_HB_SEQ]
            if s1 == s2:
                return hb
        return None

    def _read_hb_for_clock(self):
        hb = self.read_heartbeat()
        if hb is None:
            return
        now = time.monotonic()
        self.hb = hb
        self.hb_read_mono = now
        if self.last_hb_slots is None:
            self.last_hb_slots = hb.hb_slots
        elif hb.hb_slots != self.last_hb_slots:
            self.last_hb_slots = hb.hb_slots
            self.last_hb_change = now
        if self.clock is not None and hb.hb_slots and hb.hb_slot != self.h.slots_per_frame - 1:
            self.clock.add(hb.hb_wall_ns, hb.hb_ticks, self.h.max_slot_samples)   # nominal read block

    def refresh_hb(self):
        """Re-read the heartbeat for the summary, only if the mapping is still this instance at full size."""
        if self.mm is None:
            return
        if (os.fstat(self.fd).st_size != self.file_size or self.q[L.Q_MAGIC] != L.MAGIC_U64
                or self.q[L.Q_INSTANCE] != self.instance_id):
            return
        self._read_hb_for_clock()

    def hb_up(self, now=None):
        now = time.monotonic() if now is None else now
        return self.last_hb_change is not None and now - self.last_hb_change <= C.UP_HB_WINDOW_S

    def live(self):
        return L.HDR_LIVE.unpack_from(self.mv, L.HDR_LIVE.at)

    # ------------------------------------------------------------------ liveness (13.5)
    def _container_state(self):
        """('STARTING'|'STALE_RING'|None, note). Cached for 5 s. Metadata only."""
        if not self.use_docker:
            return None, " (container state unknown)"
        res, t = self.docker_cache
        if time.monotonic() - t < 5.0:
            return res
        out = self.docker(self.container, "{{.State.Running}} {{.State.StartedAt}}")
        res = (None, " (container state unknown)")
        if out:
            try:
                running, started = out.split(None, 1)
                started_ns = parse_docker_time_ns(started)
                if running == "true" and started_ns > self.h.created_realtime_ns:
                    if time.time_ns() - started_ns <= 60 * NS:
                        res = ("STARTING", "")
                    else:
                        res = ("STALE_RING", "")
                else:
                    res = (None, "")
            except (ValueError, IndexError):
                res = (None, " (container state unknown)")
        self.docker_cache = (res, time.monotonic())
        return res

    def _dead_state(self):
        st = self.q[L.Q_STATE] & 0xFFFFFFFF
        return {L.STATE_RUNNING: "DEAD_KILLED", L.STATE_ASSERTED: "DEAD_ASSERT", L.STATE_EXITING: "DEAD_EXIT",
                L.STATE_CLOSED: "DEAD_CLEAN"}.get(st, "DEAD_KILLED")

    def _set_state(self, state, note=""):
        if state != self.state:
            log("ue_state %s -> %s%s" % (self.state, state, note))
        self.state = state

    def liveness(self, deliver):
        """Every 1 s. Classifies the UE and handles REPLACED / ORPHANED / MISSING / DETACHED."""
        if self.mm is None:
            if time.monotonic() - self.last_attach_try >= 1.0:
                self.attach()
            return self.state
        # 1. the path
        try:
            pst = os.stat(self.path)
        except FileNotFoundError:
            pst = None
        if pst is not None and (pst.st_dev, pst.st_ino) != (self.st_dev, self.st_ino):
            self.consume(deliver)                                     # drain the old mapping first
            old = self.instance_id
            if self.mm is not None:
                self.detach("REPLACED", "a new ring is at the path (old instance %s)" % hex16(old))
            self.state = "REPLACED"
            self.attach()
            return self.state
        if pst is None:
            alive = writer_alive(self.fd)
            if alive and os.fstat(self.fd).st_size == self.file_size:
                if not self.orphan_warned:
                    log("WARNING ring path is gone but the UE still writes the nameless inode: ORPHANED, "
                        "still consuming it (only this attached reader can)")
                    self.orphan_warned = True
                    self.orphaned += 1
                self.was_orphan = True
                self.writer_alive_cached = True
                self._set_state("ORPHANED")
                return self.state
            self.consume(deliver)                                     # drain
            if self.mm is None:
                return self.state
            if self.was_orphan:
                dead = self._dead_state()
                self._set_state(dead, " (orphan writer gone)")
                self.detach(dead, "orphan drained")
                return self.state
            self.detach("MISSING", "ring path gone and no live writer")
            return self.state
        # 2. size and identity
        if (os.fstat(self.fd).st_size != self.file_size or self.q[L.Q_MAGIC] != L.MAGIC_U64
                or self.q[L.Q_INSTANCE] != self.instance_id):
            self._gone("size or identity changed")
            return self.state
        # 3. UP
        self._read_hb_for_clock()
        alive = writer_alive(self.fd)
        self.writer_alive_cached = alive
        if self.hb_up():
            self._set_state("UP")
            return self.state
        # 4. UP_NO_SYNC: the UE holds its write lock but is not ticking
        if alive:
            self._set_state("UP_NO_SYNC")
            return self.state
        # 5. STARTING / STALE_RING
        cstate, note = self._container_state()
        if cstate is not None:
            self._set_state(cstate, " (UE up without iqsnap? see: docker logs %s | grep 'iqsnap: DISABLED')"
                            % self.container if cstate == "STALE_RING" else "")
            return self.state
        # 6. dead, by the state word
        self._set_state(self._dead_state(), note)
        return self.state

    # ------------------------------------------------------------------ requests (13.6)
    def _next_req(self):
        return max(self.cq[L.CQ_REQ], self.q[L.Q_REQ_ACCEPTED], self.q[L.Q_REQ_ACK], self.last_sent) + 1

    def request(self):
        """Ask the UE for one capture at its next eligible start. Needs rw."""
        if not self.rw or self.mm is None:
            return None
        r = self._next_req()
        self.cq[L.CQ_REQ] = r                                       # one aligned native 8-byte store
        self.last_sent = r
        self.req_sent += 1
        self.pending_reqs.append({"r": r, "attempts": 1, "elapsed": 0.0, "deferred": False,
                                  "issued": time.monotonic()})
        return r

    def request_timeout_s(self):
        h = self.h
        return (10 * h.frame_mod + h.dur_ms + h.req_min_gap_ms + 2 * self.poll_ms + 100) / 1000.0

    def _request_seen(self, eh):
        if not (eh.flags & L.F_REQUESTED) or not self.pending_reqs:
            return
        keep = []
        for req in self.pending_reqs:
            if eh.req_id >= req["r"]:
                self.req_ok += 1
            else:
                keep.append(req)
        self.pending_reqs = keep

    def update_requests(self, dt):
        """Advance request timers. The clock runs only while the UE is UP (13.6)."""
        if not self.pending_reqs or self.mm is None:
            return
        up = self.hb_up()
        t_limit = self.request_timeout_s()
        keep = []
        for req in self.pending_reqs:
            if up:
                req["elapsed"] += dt
            else:
                req["elapsed"] = 0.0                                    # restarts when hb_slots advances again
                if not req["deferred"] and (self.writer_alive_cached or self.state in ("UP_NO_SYNC", "STARTING")):
                    req["deferred"] = True
                    self.req_unsynced += 1
                    log("request %d deferred until resync (UE not ticking)" % req["r"])
            if req["elapsed"] > t_limit:
                hb_age = self.hb_age_ms()
                log("request %d not served in %.2f s: hb_age_ms=%s host_pause=%d pause_age_ms=%s "
                    "n_req_deferred=%d writer_alive=%s"
                    % (req["r"], t_limit, hb_age, self.host_pause(), self.pause_age_ms(),
                       self.live().n_req_deferred, writer_alive(self.fd)))
                if req["attempts"] >= 3:
                    self.req_timeout += 1
                    continue
                req["attempts"] += 1
                req["elapsed"] = 0.0
                req["r"] = self._next_req()
                self.cq[L.CQ_REQ] = req["r"]
                self.last_sent = req["r"]
            keep.append(req)
        self.pending_reqs = keep

    # ------------------------------------------------------------------ pause (13.6): the owner only
    def pause_refresh(self):
        now = time.time_ns()
        owner = self.cq[L.CQ_OWNER]
        age = now - self.cq[L.CQ_PHB]
        lease_ns = self.h.pause_lease_ms * 1000000
        if owner not in (0, self.nonce) and -NS <= age <= lease_ns + NS and not self.force:
            if owner not in self.conflict_owners:
                self.conflict_owners.add(owner)
                log("pause conflict: owner %s holds a live lease (age %.1f s); not writing" % (hex16(owner), age / 1e9))
            self.pause_conflicts += 1
            return
        if owner != self.nonce:
            if owner not in (0, self.nonce):
                log("taking the pause lease from owner %s (%s)" % (hex16(owner), "force" if self.force else "expired"))
            self.cq[L.CQ_OWNER] = self.nonce
        self.cq[L.CQ_PHB] = now                                         # renew first ...
        self.ci[L.CI_PAUSE] = self.pause_level                          # ... then the level, on every refresh

    def pause_release(self):
        if self.cq is not None and self.cq[L.CQ_OWNER] == self.nonce:
            self.ci[L.CI_PAUSE] = 0
            self.cq[L.CQ_PHB] = 0
            self.cq[L.CQ_OWNER] = 0

    # ------------------------------------------------------------------ views for the summary
    def host_pause(self):
        if self.mm is None:
            return 0
        return self.q[(L.CTL_OFF + 8) // 8] & 0xFFFFFFFF

    def pause_hb_ns(self):
        return 0 if self.mm is None else self.q[(L.CTL_OFF + 0x28) // 8]

    def pause_owner(self):
        return 0 if self.mm is None else self.q[(L.CTL_OFF + 0x30) // 8]

    def pause_age_ms(self):
        phb = self.pause_hb_ns()
        return "na" if phb == 0 else "%d" % ((time.time_ns() - phb) // 1000000)

    def hb_age_ms(self):
        if self.hb is None or not self.hb.hb_wall_ns:
            return "na"
        return "%d" % ((time.time_ns() - self.hb.hb_wall_ns) // 1000000)


# ===================================================================================== snapshot meta (spec 14)
def build_meta(ring, snap, host):
    h, eh, sd = ring.h, snap.eh, snap.sd
    fs = eh.sample_rate_hz if eh.sample_rate_hz > 0 else h.sample_rate_hz
    naive = None
    if sd:
        naive = sd[0].wall_ns - int(round((h.first_sym_samp + sd[0].read_block_size) * 1e9 / fs))
    cal = ring.clock.wall_of_tick(eh.t0_ticks) if (ring.clock is not None and ring.clock.ready()) else naive
    spread = ring.clock.spread_us() if (ring.clock is not None and ring.clock.ready()) else None
    meta = {
        "proto": PROTO, "layout": "1", "ver_major": h.ver_major, "ver_minor": h.ver_minor,
        "minor_features": hex16(h.minor_features), "abi_sig": h.abi_sig,
        "instance_id": hex16(snap.instance_id), "pub_index": eh.pub_index, "epoch": eh.epoch,
        "status": eh.status, "status_name": L.STATUS_NAMES.get(eh.status, "UNK"),
        "flags": eh.flags, "flag_names": L.entry_flag_names(eh.flags), "req_id": str(eh.req_id),
        "nsamps": eh.nsamps, "nslots": eh.nslots, "n_ant": eh.n_ant, "dev_type": eh.dev_type, "rxshift": eh.rxshift,
        "first_hfn": eh.first_hfn, "first_frame": eh.first_frame, "first_slot": eh.first_slot,
        "t0_ticks": eh.t0_ticks, "first_ts": eh.first_ts, "global_index": eh.first_ts + eh.t0_ticks,
        "wall_ns_first": str(eh.wall_ns_first), "wall_ns_last": str(eh.wall_ns_last),
        "wall_naive_ns": None if naive is None else str(naive), "wall_cal_ns": None if cal is None else str(cal),
        "wall_cal_spread_us": spread,
        "sample_rate_hz": finite(eh.sample_rate_hz), "dl_carrier_hz": finite(eh.dl_carrier_hz),
        "rx_center_hz": finite(eh.rx_center_hz), "tune_offset_hz": finite(eh.tune_offset_hz),
        "rx_gain_requested_db": finite(eh.rx_gain_requested_db), "rx_gain_offset_db": finite(eh.rx_gain_offset_db),
        "rx_gain_applied_db": finite(eh.rx_gain_applied_db), "cont_fo_hz": finite(eh.cont_fo_hz),
        "dl_doppler_hz": finite(eh.dl_doppler_hz), "sync_cfo_hz": eh.sync_cfo_hz,
        "rx_total_gain_db": eh.rx_total_gain_db, "nid_cell": eh.nid_cell, "card": eh.card,
        "copy_tsc": eh.copy_tsc, "tsc_first": str(eh.tsc_first),
        "hdr": {
            "src_tag": L.cstr(h.src_tag), "image": L.cstr(h.image), "provenance": L.cstr(h.provenance),
            "n_entries": h.n_entries, "n_ant": h.n_ant, "entry_stride": h.entry_stride, "file_size": h.file_size,
            "cap_samples": h.cap_samples, "slots_per_entry": h.slots_per_entry, "max_slot_samples": h.max_slot_samples,
            "slots_per_frame": h.slots_per_frame, "slots_per_subframe": h.slots_per_subframe,
            "samples_per_subframe": h.samples_per_subframe, "samples_per_frame": h.samples_per_frame,
            "sample_rate_hz": finite(h.sample_rate_hz), "numerology": h.numerology,
            "threequarter_fs": h.threequarter_fs, "ofdm_symbol_size": h.ofdm_symbol_size,
            "nb_prefix_samples0": h.nb_prefix_samples0, "nb_prefix_samples": h.nb_prefix_samples,
            "first_sym_samp": h.first_sym_samp, "n_rb_dl": h.n_rb_dl, "first_carrier_offset": h.first_carrier_offset,
            "ssb_start_subcarrier": h.ssb_start_subcarrier, "nb_antennas_rx": h.nb_antennas_rx,
            "period_ms": h.period_ms, "dur_ms": h.dur_ms, "start_slot": h.start_slot,
            "req_min_gap_ms": h.req_min_gap_ms, "frame_mod": h.frame_mod, "frame_rem": h.frame_rem,
            "static_flags": h.static_flags, "created_realtime_ns": str(h.created_realtime_ns),
            "writer_pid": h.writer_pid, "ue_mod_id": h.ue_mod_id, "file_gid": h.file_gid, "file_mode": h.file_mode,
            "pause_lease_ms": h.pause_lease_ms,
        },
        "slots": [{
            "ticks": d.ticks, "abs_slot": d.abs_slot, "wall_ns": str(d.wall_ns), "frame": d.frame, "hfn": d.hfn,
            "slot": d.slot, "rx_slot_type": d.rx_slot_type, "sflags": d.sflags, "iq_shift": d.iq_shift,
            "len": d.len, "offset": d.offset, "read_block_size": d.read_block_size, "copy_tsc": d.copy_tsc,
        } for d in sd],
        "host": host,
    }
    return meta


LocalSigmf = SM.LocalSigmf      # the UE-side SigMF store lives in sigmf_meta.py: this file never writes files


def snapshot_frame(ring, snap, host, local):
    """Build the meta, save the SigMF pair on this host, and return the frame that sends the same bytes."""
    meta = build_meta(ring, snap, host)
    payload = b"".join(snap.data)
    texts = SM.meta_texts(meta)
    local.save(meta, payload, texts)
    meta["sigmf_meta"] = [t.decode() for t in texts]
    return Frame(snap.instance_id, snap.pub_index, encode_snapshot(meta, payload), len(payload),
                 wall_ns=snap.eh.wall_ns_last)


def encode_json(obj):
    return json.dumps(obj, separators=(",", ":"), sort_keys=True, allow_nan=False).encode()


def encode_snapshot(meta, payload):
    mj = encode_json(meta)
    return b"IQS1" + struct.pack("<IQI", len(mj), len(payload), zlib.crc32(payload) & 0xFFFFFFFF) + mj + payload


def encode_hello(ring, host):
    h = ring.h
    return encode_json_msg(b"IQH1", {
        "proto": PROTO, "instance_id": hex16(ring.instance_id), "layout": "1", "ver_minor": h.ver_minor,
        "want_reports": bool(C.SIGNAL_REPORTS),
        "minor_features": hex16(h.minor_features), "abi_sig": h.abi_sig, "sample_rate_hz": finite(h.sample_rate_hz),
        "host": host, "src_tag": L.cstr(h.src_tag), "image": L.cstr(h.image), "provenance": L.cstr(h.provenance)})


def encode_json_msg(magic, obj):
    j = encode_json(obj)
    return magic + struct.pack("<I", len(j)) + j


# ===================================================================================== transport (spec 14)
class Frame(object):
    __slots__ = ("instance_id", "pub_index", "data", "payload_len", "tries", "wall_ns")

    def __init__(self, instance_id, pub_index, data, payload_len, wall_ns=0):
        self.instance_id = instance_id
        self.pub_index = pub_index
        self.data = data
        self.payload_len = payload_len
        self.tries = 0
        self.wall_ns = wall_ns          # capture end (UE CLOCK_REALTIME = this host's clock): for the age statistics


class Transport(threading.Thread):
    """The sender thread: one TCP connection to iq_server, bound to the IQ tunnel's address, with a bounded queue,
    FIFO acks, resend of unacked frames after a reconnect, and 0.5-8 s backoff."""

    def __init__(self, host, port, tunnel=None, bind_ip=None, queue_max=C.QUEUE_MAX, send_timeout=C.SEND_TIMEOUT_S):
        threading.Thread.__init__(self, name="iq-transport", daemon=True)
        self.host, self.port = host, port
        self.tunnel, self.bind_ip = tunnel, bind_ip
        self.queue_max = queue_max
        self.send_timeout = send_timeout
        self.cv = threading.Condition()
        self.outq = collections.deque()
        self.inflight = collections.deque()
        self.hello = None               # (instance_id, bytes)
        self.hello_gen = 0
        self.replies = {}               # instance hex -> max_pub_index_seen
        self.stop_flag = False
        self.sock = None
        self.connected = False
        # counters
        self.sent = self.acked = self.bytes = 0
        self.reconnects = self.connects = self.connect_fail = 0
        self.queued_drop = self.dup = self.crc_err = self.bad_meta = self.disk_drop = 0
        self.ack_mismatch = self.resend = 0
        self.reports = self.reports_clipping = self.report_bytes = 0
        self.last_report = None
        self.on_report = None           # called (in this thread) with each signal report dict
        self.age_send_ms = []           # capture end -> first sendall start, per frame (ms)
        self.age_ack_ms = []            # capture end -> ack received, per acked frame (ms)
        self.max_acked = {}             # instance -> highest pub_index acked with code 0/1/3
        self.tunnel_ip = ""
        self.last_err = ""

    # -- called by the poller
    def announce(self, instance_id, hello_bytes):
        with self.cv:
            self.hello = (instance_id, hello_bytes)
            self.hello_gen += 1
            self.cv.notify_all()

    def wait_reply(self, instance_hex, timeout):
        end = time.monotonic() + timeout
        with self.cv:
            while instance_hex not in self.replies and not self.stop_flag:
                left = end - time.monotonic()
                if left <= 0:
                    return None
                self.cv.wait(left)
            return self.replies.get(instance_hex)

    def push(self, frame):
        with self.cv:
            while len(self.outq) + len(self.inflight) >= self.queue_max:
                if self.outq:
                    self.outq.popleft()
                else:
                    self.inflight.popleft()
                self.queued_drop += 1
            self.outq.append(frame)
            self.cv.notify_all()

    def pending(self):
        with self.cv:
            return len(self.outq) + len(self.inflight)

    def watermark(self, instance_id):
        """Highest pub_index p of this instance with nothing at or below it still queued (the in-order ack)."""
        with self.cv:
            top = self.max_acked.get(instance_id)
            if top is None:
                return None
            pend = [f.pub_index for f in list(self.inflight) + list(self.outq) if f.instance_id == instance_id]
            if pend:
                top = min(top, min(pend) - 1)
            return top if top >= 0 else None

    def stop(self):
        with self.cv:
            self.stop_flag = True
            self.cv.notify_all()
        s = self.sock
        if s is not None:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    # -- the thread
    def _connect(self):
        ip = self.bind_ip
        if ip is None and self.tunnel:
            ip = address_of_interface(self.tunnel)
        self.tunnel_ip = ip or ""
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if self.tunnel and os.geteuid() == 0 and self.bind_ip is None:
                try:
                    s.setsockopt(socket.SOL_SOCKET, getattr(socket, "SO_BINDTODEVICE", 25),
                                 self.tunnel.encode() + b"\x00")
                except OSError:
                    pass
            if ip:
                s.bind((ip, 0))
            s.settimeout(self.send_timeout)
            s.connect((self.host, self.port))
        except OSError:
            s.close()
            raise
        return s

    def run(self):
        backoff = C.BACKOFF_MIN_S
        buf = b""
        sent_hello_gen = -1
        while True:
            with self.cv:
                while not self.stop_flag and self.hello is None:
                    self.cv.wait(0.5)
                if self.stop_flag:
                    break
            if self.sock is None:
                try:
                    self.sock = self._connect()
                    self.connected = True
                    self.connects += 1
                    if self.connects > 1:
                        self.reconnects += 1
                    sent_hello_gen = -1
                    buf = b""
                    backoff = C.BACKOFF_MIN_S
                    log("connected %s -> %s:%d" % (self.tunnel_ip or "(any)", self.host, self.port))
                except OSError as e:
                    self.connect_fail += 1
                    if str(e) != self.last_err:
                        log("connect to %s:%d failed: %s (retrying, backoff up to %.0f s)"
                            % (self.host, self.port, e, C.BACKOFF_MAX_S))
                        self.last_err = str(e)
                    with self.cv:
                        if not self.stop_flag:
                            self.cv.wait(backoff)
                    backoff = min(backoff * 2, C.BACKOFF_MAX_S)
                    continue
            try:
                frame = None
                with self.cv:
                    hello_gen, hello = self.hello_gen, self.hello
                    if hello_gen == sent_hello_gen and self.outq:
                        frame = self.outq.popleft()
                        self.inflight.append(frame)
                if hello_gen != sent_hello_gen:
                    self.sock.sendall(hello[1])
                    sent_hello_gen = hello_gen
                elif frame is not None:
                    frame.tries += 1
                    if frame.tries > 1:
                        self.resend += 1
                    elif frame.wall_ns:
                        self.age_send_ms.append((time.time_ns() - frame.wall_ns) / 1e6)
                    self.sock.sendall(frame.data)
                    self.sent += 1
                    self.bytes += frame.payload_len
                with self.cv:
                    more = bool(self.outq)
                r, _w, _x = select.select([self.sock], [], [], 0 if more else 0.05)
                if r:
                    chunk = self.sock.recv(65536)
                    if not chunk:
                        raise ConnectionError("server closed the connection")
                    buf += chunk
                    buf = self._parse(buf)
            except (OSError, ConnectionError, ValueError) as e:
                with self.cv:
                    stopping = self.stop_flag
                    while self.inflight:                            # resend unacked frames, in order
                        self.outq.appendleft(self.inflight.pop())
                try:
                    self.sock.close()
                except OSError:
                    pass
                self.sock = None
                self.connected = False
                if stopping:
                    break
                log("connection lost: %s (unacked frames will be resent)" % e)
                with self.cv:
                    self.cv.wait(backoff)
                backoff = min(backoff * 2, C.BACKOFF_MAX_S)
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None

    def _parse(self, buf):
        while len(buf) >= 4:
            magic = buf[:4]
            if magic == b"IQK1":
                if len(buf) < 16:
                    break
                pub_index, code = struct.unpack_from("<QI", buf, 4)
                buf = buf[16:]
                self._ack(pub_index, code)
            elif magic == b"IQA1":
                if len(buf) < 8:
                    break
                (n,) = struct.unpack_from("<I", buf, 4)
                if n > 1 << 20:
                    raise ValueError("reply too long")
                if len(buf) < 8 + n:
                    break
                reply = json.loads(buf[8:8 + n].decode())
                buf = buf[8 + n:]
                with self.cv:
                    inst = reply.get("instance_id") or (hex16(self.hello[0]) if self.hello else "")
                    seen = reply.get("max_pub_index_seen", -1)
                    self.replies[inst] = int(seen) if seen is not None else -1
                    self.cv.notify_all()
                if not reply.get("ok", False):
                    log("server refused the hello: %s" % reply.get("err"))
                elif reply.get("reports_unavailable"):
                    log("server sends no signal reports: %s" % reply["reports_unavailable"])
            elif magic == b"IQR1":                                  # signal report for a recording (downlink)
                if len(buf) < 8:
                    break
                (n,) = struct.unpack_from("<I", buf, 4)
                if n > 1 << 20:
                    raise ValueError("report too long")
                if len(buf) < 8 + n:
                    break
                rep = json.loads(buf[8:8 + n].decode())
                buf = buf[8 + n:]
                with self.cv:
                    self.reports += 1
                    self.report_bytes += 8 + n
                    self.reports_clipping += 1 if rep.get("clipping") else 0
                    self.last_report = rep
                if self.on_report is not None:
                    self.on_report(rep)
            else:
                raise ValueError("protocol error: unexpected %r from server" % magic)
        return buf

    def _ack(self, pub_index, code):
        with self.cv:
            if not self.inflight:
                self.ack_mismatch += 1
                return
            frame = self.inflight.popleft()                 # the server answers in order on one connection
            if frame.pub_index != pub_index:
                self.ack_mismatch += 1
            if code in (ACK_WRITTEN, ACK_DUP, ACK_DISK):
                if frame.wall_ns and code in (ACK_WRITTEN, ACK_DUP):
                    self.age_ack_ms.append((time.time_ns() - frame.wall_ns) / 1e6)
                if code == ACK_WRITTEN:
                    self.acked += 1
                elif code == ACK_DUP:
                    self.acked += 1
                    self.dup += 1
                else:
                    self.disk_drop += 1
                prev = self.max_acked.get(frame.instance_id, -1)
                if frame.pub_index > prev:
                    self.max_acked[frame.instance_id] = frame.pub_index
            elif code == ACK_CRC:
                self.crc_err += 1
                if frame.tries < 3:
                    self.outq.appendleft(frame)
                    self.cv.notify_all()
            else:
                self.bad_meta += 1


# ===================================================================================== resume state file (13.9)
def default_state_dir():
    if os.geteuid() == 0:
        return "/var/lib/iqsnap"
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, "iqsnap")


class StateFile(object):
    """<state-dir>/<container>.json = {"instance_id": "<16 hex>", "last_acked_pub_index": n}. Fallback only."""

    def __init__(self, state_dir, container):
        self.dir = state_dir
        self.path = os.path.join(state_dir, container + ".json")
        self.failed_once = False
        self.last_written = None
        self.last_t = 0.0

    def read(self):
        try:
            with open(self.path) as fh:
                obj = json.load(fh)
            return int(obj["instance_id"], 16), int(obj["last_acked_pub_index"])
        except (OSError, ValueError, KeyError, TypeError):
            return None, None

    def write(self, instance_id, last_acked):
        now = time.monotonic()
        val = (instance_id, last_acked)
        if val == self.last_written or now - self.last_t < 1.0:
            return
        self.last_t = now
        tmp = None
        try:
            os.makedirs(self.dir, mode=0o700, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".state.", dir=self.dir)
            try:
                os.write(fd, encode_json({"instance_id": hex16(instance_id), "last_acked_pub_index": last_acked}))
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp, self.path)
            tmp = None
            self.last_written = val
        except OSError as e:
            if not self.failed_once:
                log("WARNING state file %s not written (%s); continuing without it" % (self.path, e))
                self.failed_once = True
        finally:
            if tmp is not None:
                try:
                    os.remove(tmp)
                except OSError:
                    pass


def choose_cursor(pub, n, instance_id, server_seen, state_instance, state_last, from_oldest):
    """Spec 13.9: (cursor, source). The server's max_pub_index_seen wins, then the local state file for the same
    instance, then pub_count (or max(0, pub_count-N) with --from-oldest)."""
    if server_seen is not None and server_seen >= 0:
        return min(pub, max(server_seen + 1, pub - n, 0)), "server"
    if state_instance == instance_id and state_last is not None:
        return min(pub, max(state_last + 1, pub - n, 0)), "state"
    return (max(0, pub - n) if from_oldest else pub), "default"


# ===================================================================================== CLI
def pin_cores(cores, container, use_docker):
    """Pin to the sender cores and refuse anything that touches 0-13 or the UE cpuset (13.1, Gate 0)."""
    online = set(range(os.cpu_count() or 1))
    want = set(cores) & online
    if not want:
        return "none of the sender cores %s exist on this host (%d CPUs)" % (sorted(cores), len(online))
    os.sched_setaffinity(0, want)
    aff = os.sched_getaffinity(0)
    bad = aff & set(C.FORBIDDEN_CORES)
    if bad:
        return "affinity %s overlaps the softmodem/generator cores %s" % (sorted(aff), sorted(bad))
    if use_docker:
        cs = docker_inspect(container, "{{.HostConfig.CpusetCpus}}")
        if cs:
            ue = parse_cpuset(cs)
            if aff & ue:
                return "affinity %s overlaps the UE container cpuset %s" % (sorted(aff), cs)
            log("UE container %s cpuset %s; sender on %s" % (container, cs, sorted(aff)))
        else:
            log("UE container cpuset not readable (docker inspect not permitted?); checked against 0-13 only")
    try:
        os.nice(C.NICE_IQ)
    except OSError:
        pass
    return None


def _pct(vals, p):
    if not vals:
        return "na"
    v = sorted(vals)
    return "%.1f" % v[min(len(v) - 1, int(round(p / 100.0 * (len(v) - 1))))]


def summary_line(ring, tr, run_s, resumed_from, resume_src, tsc_hz, latest=False, local=None):
    live = ring.live() if ring.mm is not None else None
    hb = ring.hb
    copy_us = "na"
    if live is not None and tsc_hz:
        copy_us = "%.1f" % (live.copy_tsc_max / tsc_hz * 1e6)
    image = L.cstr(ring.h.image).replace(" ", "_") if ring.h is not None else "na"
    fields = [
        ("instance", hex16(ring.instance_id) if ring.instance_id is not None else "0" * 16),
        ("image", image), ("run_s", "%.1f" % run_s), ("published", ring.published), ("read_ok", ring.read_ok),
        ("lost", ring.lost), ("torn", ring.torn), ("corrupt", ring.corrupt), ("aborted", sum(ring.aborted.values())),
        ("req_sent", ring.req_sent), ("req_ok", ring.req_ok), ("req_timeout", ring.req_timeout),
        ("req_unsynced", ring.req_unsynced), ("queued_drop", tr.queued_drop), ("sent", tr.sent),
        ("acked", tr.acked), ("bytes", tr.bytes), ("reconnects", tr.reconnects), ("ue_state", ring.state),
        ("orphaned", ring.orphaned), ("hb_age_ms", ring.hb_age_ms()),
        ("epoch", live.epoch if live else "na"), ("discont", live.discont_events if live else "na"),
        ("copy_us_max", copy_us), ("host_pause", ring.host_pause()), ("pause_age_ms", ring.pause_age_ms()),
        ("pause_honoured", ((hb.hb_flags & L.HB_PAUSE_MASK) >> L.HB_PAUSE_SHIFT) if hb else "na"),
        ("pause_owner", hex16(ring.pause_owner())), ("pause_conflicts", ring.pause_conflicts),
        ("resumed_from", resumed_from), ("resume_src", resume_src),
        # extensions after the spec fields (13.8 order kept above)
        ("delivered", ring.delivered), ("instances", ring.instances), ("srv_dup", tr.dup),
        ("srv_crc", tr.crc_err), ("srv_badmeta", tr.bad_meta), ("srv_diskdrop", tr.disk_drop),
        ("resent", tr.resend), ("connect_fail", tr.connect_fail), ("unacked", tr.pending()),
        ("tunnel_ip", tr.tunnel_ip or "na"),
        ("payload_mbit_s", "%.3f" % (tr.bytes * 8 / 1e6 / run_s if run_s > 0 else 0.0)),
        ("sigmf_saved", local.saved if local else "na"), ("sigmf_save_err", local.errors if local else "na"),
        ("sigmf_dir", (local.dir or "off") if local else "na"),
    ]
    rp = tr.last_report or {}
    fields += [                                             # the IQ slice's downlink: signal reports from the server
        ("reports", tr.reports), ("report_bytes", tr.report_bytes), ("reports_clipping", tr.reports_clipping),
        ("last_power_dbfs", rp.get("power_dbfs", "na")), ("last_headroom_db", rp.get("headroom_db", "na")),
        ("last_cfo_residual_hz", rp.get("cfo_residual_hz", "na")), ("last_occupied_snr_db", rp.get("occupied_snr_db", "na")),
        ("last_occupancy", rp.get("occupancy", "na")),
    ]
    if latest:
        fields += [
            ("mode", "latest"), ("skipped", ring.skipped),
            ("sent_per_s", "%.2f" % (tr.sent / run_s if run_s > 0 else 0.0)),
            ("age_send_ms_p50", _pct(tr.age_send_ms, 50)), ("age_send_ms_p95", _pct(tr.age_send_ms, 95)),
            ("age_ack_ms_p50", _pct(tr.age_ack_ms, 50)), ("age_ack_ms_p95", _pct(tr.age_ack_ms, 95)),
            ("age_ack_ms_max", _pct(tr.age_ack_ms, 100)),
        ]
    return "SUMMARY iq_sender " + " ".join("%s=%s" % kv for kv in fields)


def status_once(args):
    ring = Ring(args.ring, rw=False, expected_uid=args.trust_uid, check_dirs=not args.no_dir_check,
                container=args.container, use_docker=not args.no_docker)
    if not ring.attach():
        print("STATUS state=%s note=%s" % (ring.state, ring.attach_note))
        return 1
    ring.consume(lambda s: None)
    time.sleep(1.2)
    state = ring.liveness(lambda s: None)
    if ring.mm is None:
        print("STATUS state=%s note=%s" % (state, ring.attach_note))
        return 1
    live, h, hb = ring.live(), ring.h, ring.hb
    print("STATUS state=%s instance=%s image=%s provenance=%s created_ns=%d size=%d entries=%d n_ant=%d "
          "period_ms=%d dur_ms=%d start_slot=%d frame=%d/%d" % (
              state, hex16(h.instance_id), L.cstr(h.image), L.cstr(h.provenance), h.created_realtime_ns,
              h.file_size, h.n_entries, h.n_ant, h.period_ms, h.dur_ms, h.start_slot, h.frame_mod, h.frame_rem))
    print("STATUS ue_state_word=%s pub_count=%d started=%d ok=%d aborted=%d req_accepted=%d req_ack=%d deferred=%d "
          "epoch=%d discont=%d last_disc_tick_delta=%d shift_frames=%d clipped=%d geom_skips=%d" % (
              L.STATE_NAMES.get(live.state, live.state), live.pub_count, live.captures_started, live.captures_ok,
              live.captures_aborted, live.req_accepted, live.req_ack, live.n_req_deferred, live.epoch,
              live.discont_events, live.last_disc_tick_delta, live.shift_frames, live.clipped_slots, live.geom_skips))
    if hb is not None:
        print("STATUS hb_slots=%d hb_age_ms=%s hb_frame=%d hb_slot=%d cfg_received=%d pause_honoured=%d "
              "pause_expired=%d host_pause=%d pause_owner=%s writer_alive=%s" % (
                  hb.hb_slots, ring.hb_age_ms(), hb.hb_frame, hb.hb_slot, hb.hb_flags & L.HB_CFG_RECEIVED,
                  (hb.hb_flags & L.HB_PAUSE_MASK) >> L.HB_PAUSE_SHIFT, int(bool(hb.hb_flags & L.HB_PAUSE_EXPIRED)),
                  ring.host_pause(), hex16(ring.pause_owner()), writer_alive(ring.fd)))
    ring.detach("CLOSED")
    return 0 if state == "UP" else 1


def main(argv=None):
    ap = argparse.ArgumentParser(description="iqsnap host reader + sender (IQ slice SD5)")
    ap.add_argument("--duration", type=float, default=C.DURATION_S, help="seconds to run (default %(default)s)")
    ap.add_argument("--ring", default=C.RING_PATH, help="ring file (default %(default)s)")
    ap.add_argument("--container", default=C.UE_CONTAINER, help="UE container name (docker inspect, state file)")
    ap.add_argument("--server", default="%s:%d" % (C.SERVER_HOST, C.SERVER_PORT), help="HOST:PORT of iq_server")
    ap.add_argument("--tunnel", default=C.IQ_TUNNEL, help="bind to this interface's IPv4 (default %(default)s)")
    ap.add_argument("--bind-ip", default=None, help="bind to this address instead of looking up --tunnel")
    ap.add_argument("--allow-other-slice", action="store_true",
                    help="send even if the bound address is outside the IQ slice's UE subnet (%s); the run is then "
                         "NOT an IQ-slice measurement" % C.IQ_UE_SUBNET)
    ap.add_argument("--request-every", type=float, default=0.0,
                    help="issue an on-request capture every S seconds (needs write access: root or file_gid)")
    ap.add_argument("--pause", type=int, choices=(0, 1, 2), default=0,
                    help="hold a pause lease: 1 = no periodic captures, 2 = no captures (needs write access)")
    ap.add_argument("--force", action="store_true", help="take the pause lease from another live owner")
    ap.add_argument("--send-aborted", action="store_true", help="also send ABORTED entries")
    ap.add_argument("--from-oldest", action="store_true", help="with no resume info, start at max(0, pub_count-N)")
    ap.add_argument("--sigmf-dir", default=C.UE_SIGMF_DIR,
                    help="save each snapshot as a SigMF pair here before sending; '' = keep no files (default %(default)s)")
    ap.add_argument("--state-dir", default=None, help="resume state directory (default per uid, spec 13.9)")
    ap.add_argument("--poll-ms", type=int, default=None, help="consume pass interval (default %d; 2 with --latest)"
                    % C.POLL_MS)
    ap.add_argument("--latest", action="store_true",
                    help="latest-first: always send the newest complete snapshot; older unsent ones are skipped")
    ap.add_argument("--inflight", type=int, default=2,
                    help="--latest: at most N snapshots queued or unacked at once (default %(default)s)")
    ap.add_argument("--drain-s", type=float, default=C.DRAIN_S, help="wait for outstanding acks at the end")
    ap.add_argument("--status", action="store_true", help="print the ring/UE state once and exit")
    ap.add_argument("--no-docker", action="store_true", help="never call docker inspect")
    # test-only switches (the selftest uses them; run_iq_sender.sh never does)
    ap.add_argument("--no-pin", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--trust-uid", type=int, default=0, help=argparse.SUPPRESS)
    ap.add_argument("--no-dir-check", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    if args.poll_ms is None:
        args.poll_ms = 2 if args.latest else C.POLL_MS
    if args.latest and args.inflight < 1:
        log("refusing to run: --inflight must be >= 1")
        return 2

    if platform.machine() != "x86_64" or sys.byteorder != "little":     # spec 6.2, 13.1
        log("refusing to run: the seqlock argument needs x86-64 little-endian (this is %s/%s)"
            % (platform.machine(), sys.byteorder))
        return 2
    if args.status:
        return status_once(args)
    if not args.no_pin:
        why = pin_cores(C.SENDER_CORES, args.container, not args.no_docker)
        if why:
            log("refusing to run: " + why)
            return 2
    else:
        log("WARNING not pinned (test mode)")

    # Slice check (2026-10-01): the tunnel NAME does not identify the slice -- the UE names its FIRST pdu_sessions entry
    # oaitun_ue1 whatever its PDU id (nr_nas_msg.c:1571), so IQ is oaitun_ue1p5 at s4_iq but oaitun_ue1 at s2_iq_tel,
    # where oaitun_ue1 is the camera slice at N=3. The UE subnet does identify it (IQ = upf-s5 = 10.49/16). Loopback is
    # exempt (the selftest's stand-in; a UE tunnel never has one).
    import ipaddress
    _ip = args.bind_ip or address_of_interface(args.tunnel)
    if _ip is None:
        log("WARNING slice check: %s has no IPv4 now; the transport will retry, the check runs only at start" % args.tunnel)
    else:
        _a = ipaddress.ip_address(_ip)
        if _a.is_loopback:
            log("slice check: %s is loopback (test stand-in), not checked" % _ip)
        elif _a in ipaddress.ip_network(C.IQ_UE_SUBNET):
            log("slice check: OK %s (%s) is in the IQ slice's subnet %s" % (_ip, args.bind_ip and "bind-ip" or args.tunnel,
                                                                          C.IQ_UE_SUBNET))
        elif args.allow_other_slice:
            log("WARNING slice check: %s is NOT in %s; --allow-other-slice given, so this is NOT an IQ-slice run"
                % (_ip, C.IQ_UE_SUBNET))
        else:
            log("REFUSE slice check: %s (%s) is not in the IQ slice's subnet %s. Pick the tunnel that holds a 10.49 address "
                "(`ip -o -4 addr | grep 10.49.`; at s2_iq_tel it is oaitun_ue1), or pass --allow-other-slice."
                % (_ip, args.bind_ip and "bind-ip" or args.tunnel, C.IQ_UE_SUBNET))
            return 2

    host_s, port_s = args.server.rsplit(":", 1)
    rw = args.request_every > 0 or args.pause > 0
    ring = Ring(args.ring, rw=rw, expected_uid=args.trust_uid, check_dirs=not args.no_dir_check,
                container=args.container, send_aborted=args.send_aborted, pause_level=args.pause, force=args.force,
                use_docker=not args.no_docker, poll_ms=args.poll_ms)
    tr = Transport(host_s, int(port_s), tunnel=None if args.bind_ip else args.tunnel, bind_ip=args.bind_ip)
    statef = StateFile(args.state_dir or default_state_dir(), args.container)
    hostname = socket.gethostname()
    stop = {"flag": False, "req": False}

    def on_signal(signum, _frame):
        if signum == signal.SIGUSR1:
            stop["req"] = True
        else:
            stop["flag"] = True
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGUSR1):
        signal.signal(sig, on_signal)

    def on_new_instance(r):
        tr.announce(r.instance_id, encode_hello(r, hostname))
    ring.on_new_instance = on_new_instance

    local = SM.LocalSigmf(args.sigmf_dir, C.UE_SIGMF_KEEP_PAIRS, log=log, forbidden_dir=os.path.dirname(args.ring))

    def deliver(snap):
        tr.push(snapshot_frame(ring, snap, hostname, local))

    warned = {"t": 0.0}

    def on_report(rep):
        local.save_report(rep)
        if rep.get("clipping") and time.monotonic() - warned["t"] > 10.0:      # at most one warning per 10 s
            warned["t"] = time.monotonic()
            log("WARNING: the UE receiver is clipping (%.3f %% of I/Q values at full scale, pub_index %s); "
                "lower the UE RX gain" % (100.0 * rep.get("clip_fraction", 0.0), rep.get("pub_index")))
    tr.on_report = on_report

    tr.start()
    log("start: ring=%s server=%s tunnel=%s duration=%.0f s mode=%s pause=%d request_every=%.1f send=%s"
        % (args.ring, args.server, args.bind_ip or args.tunnel, args.duration, "rw" if rw else "ro", args.pause,
           args.request_every, "latest(inflight=%d, poll=%d ms)" % (args.inflight, args.poll_ms) if args.latest
           else "fifo"))
    t0 = time.monotonic()
    t_end = t0 + args.duration
    resumed_from, resume_src = "na", "na"
    next_live = t0
    next_req = t0 + args.request_every if args.request_every > 0 else None
    last = t0
    poll = args.poll_ms / 1000.0
    while not stop["flag"]:
        now = time.monotonic()
        if now >= t_end:
            break
        if now >= next_live:
            ring.liveness(deliver)
            next_live = now + C.LIVENESS_S
            if ring.instance_id is not None:
                wm = tr.watermark(ring.instance_id)
                if wm is not None:
                    statef.write(ring.instance_id, wm)
        if ring.attached and ring.cur is None:
            # first attach: the server is the resume authority, then the state file, then the default (13.9)
            inst = hex16(ring.instance_id)
            seen = tr.wait_reply(inst, C.HELLO_WAIT_S)
            pub = ring.q[L.Q_PUB]
            s_inst, s_last = statef.read()
            ring.cur, resume_src = choose_cursor(pub, ring.n_entries, ring.instance_id, seen, s_inst, s_last,
                                                 args.from_oldest)
            if args.latest:                                         # latest-first never catches up on the past
                ring.cur, resume_src = pub, "latest"
            resumed_from = ring.cur
            log("resume at pub_index %d (src=%s, pub_count=%d, server_seen=%s)" % (ring.cur, resume_src, pub, seen))
        elif ring.attached and not ring.first_consumed and resume_src not in ("server", "latest"):
            seen = tr.replies.get(hex16(ring.instance_id))                 # a late reply before anything was read
            if seen is not None and seen >= 0:
                pub = ring.q[L.Q_PUB]
                ring.cur, resume_src = min(pub, max(seen + 1, pub - ring.n_entries, 0)), "server"
                resumed_from = ring.cur
                log("late server reply: resume at %d" % ring.cur)
        if ring.attached:
            if args.latest:
                ring.consume_latest(deliver, lambda: args.inflight - tr.pending())
            else:
                ring.consume(deliver)
        if ring.attached and rw and (stop["req"] or (next_req is not None and now >= next_req)):
            r = ring.request()
            log("request %s issued" % r)
            stop["req"] = False
            if next_req is not None:
                next_req = now + args.request_every
        ring.update_requests(now - last)
        last = now
        time.sleep(poll)
    run_s = time.monotonic() - t0
    # drain: send what is queued, wait for acks
    end = time.monotonic() + args.drain_s
    while tr.pending() and time.monotonic() < end and tr.is_alive():
        time.sleep(0.05)
    if ring.instance_id is not None:
        wm = tr.watermark(ring.instance_id)
        if wm is not None:
            statef.last_t = 0.0
            statef.write(ring.instance_id, wm)
    tsc_hz = ring.tsc.hz()
    ring.refresh_hb()
    line = summary_line(ring, tr, run_s, resumed_from, resume_src, tsc_hz, latest=args.latest, local=local)
    if ring.attached and rw:
        ring.pause_release()
    tr.stop()
    tr.join(timeout=2.0)
    print(line)
    sys.stdout.flush()
    if ring.attached:
        ring.detach("CLOSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
