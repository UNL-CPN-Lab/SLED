#!/usr/bin/env python3
# Code written by Anthropic Claude (Claude Code), direction by Avhi Biswas (2026).
"""iq_server.py: the IQ slice's receiver. Runs in a container that joins the 5G core's network namespace
(run_iq_server.sh), listens on 10.55.0.10:9520 (config_iq.py), and writes one SigMF pair per snapshot.

Spec: docs/three_slices/IQSNAP_SPEC_v1.0.md rev 3, section 14 (framing, server, SigMF) and 13.9 (resume).

  * Framing: IQH1 hello -> IQA1 reply {ok, err, max_pub_index_seen}; IQS1 snapshot -> IQK1 ack {pub_index, code}.
    Ack codes: 0 written, 1 duplicate, 2 CRC error, 3 dropped (disk guard), 4 bad meta.
  * Dedupes on (instance_id, pub_index). max_pub_index_seen per instance is rebuilt from the files at start,
    so the reader's resume survives a server restart.
  * Files: <runtime>/sigmf/YYYYMMDD/ (UTC receive date) iq_<instance:016x>_<pub_index:09d>[_a<k>].sigmf-data|meta.
    Write order: every data file (temp, then rename), then every meta file (temp, then rename). A meta file
    appearing means its pair is complete.
  * SigMF meta: the sender builds it and saves the pair on the UE host first (IQS1 meta field "sigmf_meta",
    one exact .sigmf-meta text per antenna). The server writes those bytes unchanged, so both copies are
    identical. For a sender without that field, the server builds the meta itself (sigmf_meta.py).
  * Signal report (signal_report.py): when the sender's hello asks for it ("want_reports"), every newly written
    recording gets a report (power, clipping, frequency offset, spectrum per PRB, occupancy). Where it is computed is
    config_iq.REPORT_SITE: "nersc" forwards the pair to the worker on Perlmutter (hpc/iq_nersc.py), which also
    stores it there; "edge" computes it here. If NERSC is unreachable and REPORT_FALLBACK_EDGE is set, the edge
    computes it and says so ("computed_at"). The report is saved as <pair>.report.json beside the edge copy and sent
    back on the same connection, after the ack: IQR1 | u32 length | JSON. That is the IQ slice's downlink. The ack
    never waits for the report. Older senders never ask, so they never see IQR1.
  * Retention: at most 600 pairs and 2 GiB, oldest first. Below 2 GiB free on the runtime filesystem, a snapshot
    is dropped and acked with code 3.

Standard library only (runs in python:3.11-slim). Prints "IQ listening on ..." when ready and one SUMMARY line
on SIGTERM/SIGINT (docker stop).
"""
import argparse
import collections
import json
import os
import re
import signal
import socket
import struct
import sys
import threading
import time
import zlib

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_HERE))
import config_iq as C          # noqa: E402
import iqsnap_layout as L      # noqa: E402
import sigmf_meta as SM        # noqa: E402

build_sigmf = SM.build_sigmf   # older senders send no SigMF meta; the server builds it for them
sys.path.insert(0, os.path.join(os.path.dirname(_HERE), "hpc"))
import iq_nersc as NL          # noqa: E402  the link to the NERSC worker (standard library on this side)
try:                           # the edge report needs numpy (config_iq.SERVER_IMAGE has it); without it, no edge reports
    import signal_report as SR  # noqa: E402
    SR_MISSING = ""
except ImportError as _e:
    SR, SR_MISSING = None, str(_e)

ACK_WRITTEN, ACK_DUP, ACK_CRC, ACK_DISK, ACK_BADMETA = 0, 1, 2, 3, 4
NAME_RE = re.compile(r"^iq_([0-9a-f]{16})_(\d{9})(?:_a(\d+))?\.sigmf-meta$")
HEX16_RE = re.compile(r"^[0-9a-f]{16}$")
MAX_META = 4 << 20
MAX_PAYLOAD = 64 << 20
MAX_HELLO = 64 << 10


def log(msg):
    sys.stdout.write("%s iq_server: %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    sys.stdout.flush()


def validate_meta(m, payload_len):
    """None if the IQS1 meta is usable, else the reason (ack code 4)."""
    try:
        if not isinstance(m, dict):
            return "meta is not an object"
        if not HEX16_RE.match(str(m.get("instance_id", ""))):
            return "instance_id is not 16 lowercase hex"
        idx, n_ant, nsamps, nslots = int(m["pub_index"]), int(m["n_ant"]), int(m["nsamps"]), int(m["nslots"])
        if idx < 0 or idx > 999999999:
            return "pub_index %d out of range" % idx
        if not (1 <= n_ant <= L.MAX_ANT):
            return "n_ant %d" % n_ant
        if payload_len != n_ant * nsamps * 4:
            return "payload_len %d != n_ant*nsamps*4 = %d" % (payload_len, n_ant * nsamps * 4)
        slots = m["slots"]
        if len(slots) != nslots:
            return "len(slots) %d != nslots %d" % (len(slots), nslots)
        off = 0
        for d in slots:
            if int(d["offset"]) != off:
                return "slot offsets not contiguous"
            off += int(d["len"])
            int(d["frame"]), int(d["slot"]), int(d["rx_slot_type"])
        if off != nsamps:
            return "sum(len) %d != nsamps %d" % (off, nsamps)
        int(m["dev_type"]), int(m["rxshift"])
        if "sigmf_meta" in m:
            texts = m["sigmf_meta"]
            if not isinstance(texts, list) or len(texts) != n_ant:
                return "sigmf_meta is not a list of n_ant texts"
            for a, t in enumerate(texts):
                g = json.loads(t)["global"]
                if g.get("core:datatype") != "ci16_le" or g.get("oai:pub_index") != idx or g.get("oai:antenna") != a:
                    return "sigmf_meta[%d] does not match this snapshot" % a
    except (KeyError, TypeError, ValueError) as e:
        return "missing or bad field: %r" % (e,)
    return None


# ===================================================================================== the store
class Snap(object):
    __slots__ = ("instance_id", "pub_index", "metas", "datas", "nbytes", "npairs", "reports")

    def __init__(self, instance_id, pub_index, metas, datas, nbytes, reports=None):
        self.instance_id, self.pub_index = instance_id, pub_index
        self.metas, self.datas, self.nbytes = metas, datas, nbytes
        self.npairs = len(metas)
        self.reports = reports or []            # <pair>.report.json files, deleted with the pair


def _write_atomic(path, data):
    tmp = path + ".tmp"
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


class Store(object):
    def __init__(self, root, max_pairs=C.RETENTION_MAX_PAIRS, max_bytes=C.RETENTION_MAX_BYTES,
                 min_free=C.MIN_FREE_BYTES):
        self.root = root
        self.dir = os.path.join(root, C.SIGMF_SUBDIR)
        self.max_pairs, self.max_bytes, self.min_free = max_pairs, max_bytes, min_free
        self.lock = threading.Lock()
        self.seen = set()
        self.max_seen = {}
        self.snaps = collections.deque()            # write order, oldest first
        self.by_key = {}                            # (instance_id, pub_index) -> Snap
        self.total_pairs = 0
        self.total_bytes = 0
        self.c = collections.Counter()
        self.rebuild()

    def rebuild(self):
        os.makedirs(self.dir, exist_ok=True)
        groups = {}
        datas_seen = []
        reports_seen = []
        for day in sorted(os.listdir(self.dir)):
            ddir = os.path.join(self.dir, day)
            if not os.path.isdir(ddir):
                continue
            for name in os.listdir(ddir):
                p = os.path.join(ddir, name)
                if name.endswith(".tmp"):
                    os.remove(p)                                 # our own half-written temp file
                    self.c["tmp_removed"] += 1
                    continue
                if name.endswith(".sigmf-data"):
                    datas_seen.append(p)
                    continue
                if name.endswith(SM.REPORT_EXT):
                    reports_seen.append(p)
                    continue
                mt = NAME_RE.match(name)
                if mt:
                    key = (int(mt.group(1), 16), int(mt.group(2)))
                    groups.setdefault(key, {})[None if mt.group(3) is None else int(mt.group(3))] = p
        complete = []
        for (inst, idx), metas in groups.items():
            if None in metas:
                order = [metas[None]]
            else:
                n_ant = 0
                try:
                    with open(metas[min(metas)]) as fh:
                        n_ant = int(json.load(fh)["global"].get("oai:n_ant") or 0)
                except (OSError, ValueError, KeyError, TypeError):
                    n_ant = 0
                if n_ant < 1 or any(k not in metas for k in range(n_ant)):
                    continue                                     # incomplete multi-antenna snapshot: not seen
                order = [metas[k] for k in range(n_ant)]
            datas = [p[: -len(".sigmf-meta")] + ".sigmf-data" for p in order]
            nbytes = 0
            for p in order + datas:
                try:
                    nbytes += os.path.getsize(p)
                except OSError:
                    pass
            reps = [p[: -len(".sigmf-meta")] + SM.REPORT_EXT for p in order]
            reps = [p for p in reps if os.path.exists(p)]
            nbytes += sum(os.path.getsize(p) for p in reps)
            mtime = min(os.path.getmtime(p) for p in order)
            complete.append((mtime, os.path.basename(order[0]), Snap(inst, idx, order, datas, nbytes, reps)))
        complete.sort(key=lambda t: (t[0], t[1]))
        kept = set()
        for _mt, _nm, s in complete:
            self._add(s)
            kept.update(s.datas)
            kept.update(s.reports)
        for p in datas_seen + reports_seen:                      # data or report whose pair's meta never was written
            if p not in kept:
                os.remove(p)
                self.c["orphan_data_removed"] += 1
        self._retention()
        log("store %s: %d snapshots, %d pairs, %.1f MB on disk, %d instances"
            % (self.dir, len(self.snaps), self.total_pairs, self.total_bytes / 1e6, len(self.max_seen)))

    def _add(self, s):
        self.seen.add((s.instance_id, s.pub_index))
        self.by_key[(s.instance_id, s.pub_index)] = s
        if s.pub_index > self.max_seen.get(s.instance_id, -1):
            self.max_seen[s.instance_id] = s.pub_index
        self.snaps.append(s)
        self.total_pairs += s.npairs
        self.total_bytes += s.nbytes

    def _retention(self):
        while self.snaps and (self.total_pairs > self.max_pairs or self.total_bytes > self.max_bytes):
            s = self.snaps.popleft()
            self.by_key.pop((s.instance_id, s.pub_index), None)
            for p in s.metas + s.datas + s.reports:              # meta first: a pair without meta is incomplete
                try:
                    os.remove(p)
                except OSError:
                    pass
            self.total_pairs -= s.npairs
            self.total_bytes -= s.nbytes
            self.c["retention_deleted"] += s.npairs

    def save_report(self, rep):
        """Write a signal report beside its pair (if the pair is still kept). Returns the path, or None."""
        key = (int(rep["instance_id"], 16), int(rep["pub_index"]))
        body = SM.encode_report(rep)
        with self.lock:
            s = self.by_key.get(key)
            if s is None:
                return None
            ant = int(rep.get("antenna") or 0)
            path = s.metas[min(ant, len(s.metas) - 1)][: -len(".sigmf-meta")] + SM.REPORT_EXT
            _write_atomic(path, body)
            if path not in s.reports:
                s.reports.append(path)
                s.nbytes += len(body)
                self.total_bytes += len(body)
            self.c["reports_saved"] += 1
            return path

    def max_pub_index_seen(self, instance_id):
        with self.lock:
            return self.max_seen.get(instance_id, -1)

    def free_bytes(self):
        st = os.statvfs(self.root)
        return st.f_bavail * st.f_frsize

    def write(self, m, payload):
        inst, idx = int(m["instance_id"], 16), int(m["pub_index"])
        with self.lock:
            if (inst, idx) in self.seen:
                self.c["dup"] += 1
                return ACK_DUP
            if self.free_bytes() < self.min_free:
                self.c["disk_drop"] += 1
                return ACK_DISK
            ddir = os.path.join(self.dir, time.strftime("%Y%m%d", time.gmtime()))
            os.makedirs(ddir, exist_ok=True)
            n_ant, nb = int(m["n_ant"]), int(m["nsamps"]) * 4
            bases = [os.path.join(ddir, SM.base_name(inst, idx, a, n_ant)) for a in range(n_ant)]
            datas = [b + ".sigmf-data" for b in bases]
            metas = [b + ".sigmf-meta" for b in bases]
            for a in range(n_ant):
                _write_atomic(datas[a], payload[a * nb:(a + 1) * nb])
            nbytes = len(payload)
            for a in range(n_ant):
                if "sigmf_meta" in m:                              # built and saved on the UE: store as received
                    body = m["sigmf_meta"][a].encode()
                    self.c["sigmf_from_ue"] += 1
                else:
                    body = SM.encode(build_sigmf(m, a))
                    self.c["sigmf_built_here"] += 1
                _write_atomic(metas[a], body)
                nbytes += len(body)
            self._add(Snap(inst, idx, metas, datas, nbytes))
            self.c["written"] += 1
            self.c["bytes_written"] += len(payload)
            self._retention()
            return ACK_WRITTEN


# ===================================================================================== the server
class Server(object):
    def __init__(self, bind, port, store, idle_timeout=600.0, report_site=C.REPORT_SITE, nersc_url=C.NERSC_BACKEND):
        self.bind, self.port, self.store = bind, port, store
        self.idle_timeout = idle_timeout
        self.c = collections.Counter()
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.t0 = time.time()
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((bind, port))
        self.sock.listen(8)
        self.sock.settimeout(0.5)
        self.port = self.sock.getsockname()[1]
        self.report_site = report_site
        self.forwarder = None
        if report_site == "nersc":
            self.forwarder = NL.Forwarder(nersc_url, fallback=self._edge_fallback, log=log)

    def count(self, key, n=1):
        with self.lock:
            self.c[key] += n

    def serve_forever(self):
        log("IQ listening on %s:%d (runtime %s, retention %d pairs / %.1f GiB, min free %.1f GiB)"
            % (self.bind, self.port, self.store.root, self.store.max_pairs, self.store.max_bytes / 2 ** 30,
               self.store.min_free / 2 ** 30))
        while not self.stop.is_set():
            try:
                conn, addr = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self.count("connections")
            threading.Thread(target=self.handle, args=(conn, addr), daemon=True).start()
        try:
            self.sock.close()
        except OSError:
            pass

    @staticmethod
    def _recv_exact(conn, n):
        chunks = []
        while n:
            b = conn.recv(min(n, 1 << 20))
            if not b:
                return None
            chunks.append(b)
            n -= len(b)
        return b"".join(chunks)

    def handle(self, conn, addr):
        peer = "%s:%d" % addr
        log("connection from %s" % peer)
        conn.settimeout(self.idle_timeout)
        want_reports = False
        send_lock = threading.Lock()                # acks (this thread) and reports (forwarder threads) share conn

        def send(b):
            with send_lock:
                conn.sendall(b)

        try:
            while not self.stop.is_set():
                magic = self._recv_exact(conn, 4)
                if magic is None:
                    break
                if magic == b"IQH1":
                    hd = self._recv_exact(conn, 4)
                    if hd is None:
                        break
                    (n,) = struct.unpack("<I", hd)
                    if n > MAX_HELLO:
                        log("%s: hello too long (%d), closing" % (peer, n))
                        break
                    body = self._recv_exact(conn, n)
                    if body is None:
                        break
                    self.count("hellos")
                    try:
                        hello = json.loads(body.decode())
                        inst_hex = str(hello.get("instance_id", ""))
                        if not HEX16_RE.match(inst_hex):
                            raise ValueError("instance_id")
                        seen = self.store.max_pub_index_seen(int(inst_hex, 16))
                        want_reports = bool(hello.get("want_reports")) and (SR is not None or self.forwarder is not None)
                        reply = {"ok": True, "err": "", "max_pub_index_seen": seen, "instance_id": inst_hex,
                                 "reports": want_reports}
                        if hello.get("want_reports") and not want_reports:
                            reply["reports_unavailable"] = "no numpy in the server image: %s" % SR_MISSING
                        log("hello from %s instance=%s image=%s host=%s provenance=%s -> max_pub_index_seen=%d"
                            % (peer, inst_hex, hello.get("image"), hello.get("host"), hello.get("provenance"), seen))
                    except (ValueError, AttributeError) as e:
                        reply = {"ok": False, "err": "bad hello: %s" % e, "max_pub_index_seen": -1}
                    j = json.dumps(reply, separators=(",", ":")).encode()
                    send(b"IQA1" + struct.pack("<I", len(j)) + j)
                elif magic == b"IQS1":
                    hd = self._recv_exact(conn, 16)
                    if hd is None:
                        break
                    meta_len, payload_len, crc = struct.unpack("<IQI", hd)
                    if meta_len > MAX_META or payload_len > MAX_PAYLOAD:
                        log("%s: frame too large (meta %d, payload %d), closing" % (peer, meta_len, payload_len))
                        self.count("framing_errors")
                        break
                    mbytes = self._recv_exact(conn, meta_len)
                    payload = self._recv_exact(conn, payload_len) if mbytes is not None else None
                    if payload is None:
                        break
                    self.count("frames")
                    code, idx = self.on_snapshot(mbytes, payload, crc, peer)
                    send(b"IQK1" + struct.pack("<QI", idx, code))
                    if want_reports and code == ACK_WRITTEN:            # the IQ slice's downlink: the signal report
                        self.request_report(mbytes, payload, peer, send)
                else:
                    log("%s: protocol error (magic %r), closing" % (peer, magic))
                    self.count("framing_errors")
                    break
        except (OSError, socket.timeout) as e:
            log("%s: connection error: %s" % (peer, e))
        finally:
            try:
                conn.close()
            except OSError:
                pass
            log("connection from %s closed" % peer)

    def request_report(self, mbytes, payload, peer, send):
        """Get the signal report of antenna 0 of a recording that was just written, at NERSC or here, then save it
        beside the edge copy and send it down the slice. Never raises: a report must never break the IQ path."""
        try:
            m = json.loads(mbytes.decode())
            n_ant, nb = int(m["n_ant"]), int(m["nsamps"]) * 4
            text = m["sigmf_meta"][0] if "sigmf_meta" in m else SM.encode(build_sigmf(m, 0)).decode()
            inst, idx = int(m["instance_id"], 16), int(m["pub_index"])
            with self.store.lock:
                snap = self.store.by_key.get((inst, idx))
                meta_path = snap.metas[0] if snap else None
            if meta_path is None:
                return
            base = os.path.basename(meta_path)[: -len(".sigmf-meta")]
            day = os.path.basename(os.path.dirname(meta_path))

            def done(rep_):
                self._deliver_report(rep_, n_ant, send, peer)
            if self.forwarder is not None:
                self.forwarder.submit(base, day, text, payload[:nb], done)
            else:
                rep_ = self._edge_report(text, payload[:nb])
                if rep_ is not None:
                    done(rep_)
        except Exception as e:
            self.count("report_errors")
            if self.c["report_errors"] <= 3:
                log("%s: signal report failed: %r" % (peer, e))

    def _edge_report(self, text, data, reason=None):
        if SR is None:
            return None
        rep_ = SR.report(json.loads(text), data)
        rep_["computed_at"] = "edge"
        if reason:
            rep_["nersc_error"] = reason
        return rep_

    def _edge_fallback(self, item, reason):
        if not C.REPORT_FALLBACK_EDGE:
            return None
        try:
            return self._edge_report(item["sigmf_meta"], item["data"], reason)
        except Exception as e:
            self.count("report_errors")
            log("edge fallback report failed: %r" % (e,))
            return None

    def _deliver_report(self, rep_, n_ant, send, peer):
        try:
            rep_["n_ant"] = n_ant
            j = json.dumps(rep_, separators=(",", ":"), allow_nan=False).encode()
            self.store.save_report(rep_)
            self.count("reports_" + str(rep_.get("computed_at", "edge")))
            if rep_.get("clipping"):
                self.count("reports_clipping")
            send(b"IQR1" + struct.pack("<I", len(j)) + j)
            self.count("reports_sent")
            self.count("report_bytes", 8 + len(j))
        except (OSError, ValueError, TypeError) as e:        # the UE's connection may be gone by now
            self.count("report_send_errors")
            if self.c["report_send_errors"] <= 3:
                log("%s: report not delivered: %r" % (peer, e))

    def on_snapshot(self, mbytes, payload, crc, peer):
        try:
            m = json.loads(mbytes.decode())
        except (ValueError, UnicodeDecodeError):
            self.count("bad_meta")
            return ACK_BADMETA, 0
        try:
            idx = int(m.get("pub_index", 0)) & 0xFFFFFFFFFFFFFFFF
        except (TypeError, ValueError, AttributeError):
            idx = 0
        if zlib.crc32(payload) & 0xFFFFFFFF != crc:
            self.count("crc_err")
            log("%s: CRC error on pub_index %d" % (peer, idx))
            return ACK_CRC, idx
        why = validate_meta(m, len(payload))
        if why:
            self.count("bad_meta")
            log("%s: bad meta on pub_index %d: %s" % (peer, idx, why))
            return ACK_BADMETA, idx
        try:
            code = self.store.write(m, payload)
        except OSError as e:
            log("%s: write failed for pub_index %d: %s (acked as disk drop)" % (peer, idx, e))
            self.count("write_errors")
            return ACK_DISK, idx
        if code == ACK_WRITTEN:
            log("wrote iq_%s_%09d status=%s nsamps=%d bytes=%d flags=%s from %s"
                % (m["instance_id"], idx, L.STATUS_NAMES.get(m.get("status"), "?"), m["nsamps"], len(payload),
                   ",".join(L.entry_flag_names(int(m.get("flags", 0)))) or "-", peer))
        return code, idx

    def summary(self):
        s = self.store
        with self.lock:
            c = dict(self.c)
        with s.lock:
            sc = dict(s.c)
            pairs, nbytes, insts = s.total_pairs, s.total_bytes, len(s.max_seen)
        return ("SUMMARY iq_server up_s=%.0f connections=%d hellos=%d frames=%d written=%d dup=%d crc_err=%d "
                "bad_meta=%d disk_drop=%d write_errors=%d framing_errors=%d bytes_written=%d retention_deleted=%d "
                "pairs_on_disk=%d bytes_on_disk=%d instances=%d sigmf_from_ue=%d sigmf_built_here=%d "
                "reports_sent=%d report_bytes=%d reports_clipping=%d report_errors=%d reports=%s "
                "report_site=%s reports_nersc=%d reports_edge=%d nersc=%s"
                % (time.time() - self.t0, c.get("connections", 0), c.get("hellos", 0), c.get("frames", 0),
                   sc.get("written", 0), sc.get("dup", 0), c.get("crc_err", 0), c.get("bad_meta", 0),
                   sc.get("disk_drop", 0), c.get("write_errors", 0), c.get("framing_errors", 0),
                   sc.get("bytes_written", 0), sc.get("retention_deleted", 0), pairs, nbytes, insts,
                   sc.get("sigmf_from_ue", 0), sc.get("sigmf_built_here", 0),
                   c.get("reports_sent", 0), c.get("report_bytes", 0), c.get("reports_clipping", 0),
                   c.get("report_errors", 0), "on" if (SR is not None or self.forwarder) else "off",
                   self.report_site, c.get("reports_nersc", 0), c.get("reports_edge", 0),
                   ",".join("%s:%d" % kv for kv in sorted(self.forwarder.summary().items())) if self.forwarder else "-"))


def main(argv=None):
    ap = argparse.ArgumentParser(description="IQ slice server: IQS1 over TCP -> SigMF pairs")
    ap.add_argument("--bind", default=C.SERVER_BIND)
    ap.add_argument("--port", type=int, default=C.SERVER_PORT)
    ap.add_argument("--runtime-root", default=C.IQ_RUNTIME_ROOT)
    ap.add_argument("--max-pairs", type=int, default=C.RETENTION_MAX_PAIRS)
    ap.add_argument("--max-bytes", type=int, default=C.RETENTION_MAX_BYTES)
    ap.add_argument("--min-free-bytes", type=int, default=C.MIN_FREE_BYTES)
    ap.add_argument("--stats-every", type=float, default=60.0, help="print a SUMMARY line this often (0 = only at exit)")
    args = ap.parse_args(argv)
    store = Store(args.runtime_root, args.max_pairs, args.max_bytes, args.min_free_bytes)
    srv = Server(args.bind, args.port, store)

    def on_signal(_signum, _frame):
        srv.stop.set()
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    if args.stats_every > 0:
        def stats():
            last = None
            while not srv.stop.wait(args.stats_every):
                line = srv.summary()
                key = line.split(" ", 3)[3]
                if key != last:
                    print(line.replace("SUMMARY", "STATS", 1))
                    sys.stdout.flush()
                    last = key
        threading.Thread(target=stats, daemon=True).start()
    srv.serve_forever()
    print(srv.summary())
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
