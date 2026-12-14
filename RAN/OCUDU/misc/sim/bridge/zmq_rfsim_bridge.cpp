// SPDX-License-Identifier: BSD-3-Clause
// zmq_rfsim_bridge: IQ-sample bridge between an OCUDU/srsRAN ZeroMQ radio (gNB side) and the OAI rfsimulator
// (UE side). The bridge is the rfsimulator SERVER towards the OAI UE and a ZMQ REQ/REP peer towards the gNB.
//
//   gNB tx_port (ZMQ REP, binds)   <-- REQ 1 byte / reply cf32 block --   bridge DL thread --> rfsim blocks --> UE
//   gNB rx_port (ZMQ REQ, connects) --> REQ 1 byte / reply cf32 block -->  bridge UL thread <-- rfsim blocks <-- UE
//
// Time base: DL sample number k received from the gNB is sent to the UE with rfsim timestamp k. UL samples the UE
// writes with timestamp t are summed into a ring indexed by t; the gNB's n-th requested UL chunk is ring[m, m+C), where
// m is the running UL index. Lock step: once the UE has written at least one block, a chunk is only released when the UE
// watermark (max timestamp+size written) has reached m+C, with a timeout after which zeros are served.
//
// rfsim wire format (OAI 2026.w39 radio/rfsimulator/simulator.cpp), one block =
//   samplesBlockHeader_t {u32 size, u32 nbAnt, u64 timestamp, u32 option_value, u32 option_flag}  (24 bytes)
//   float tx_gain_dB[nbAnt]
//   int16 I,Q [size] for antenna 0, then antenna 1, ...
// The server greets a new client with one block of size 1 whose timestamp is the server's current time (zero sample).
#include <zmq.h>

#include <arpa/inet.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <sys/socket.h>
#include <unistd.h>

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cmath>
#include <condition_variable>
#include <csignal>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <mutex>
#include <random>
#include <string>
#include <thread>
#include <vector>

#if defined(__ARM_NEON)
#include <arm_neon.h>
#endif

namespace {

using clk = std::chrono::steady_clock;

struct Cfg {
  std::string gnb_tx = "tcp://127.0.0.1:2000"; // gNB tx_port (gNB binds, we connect with REQ)
  std::string gnb_rx = "tcp://*:2001";         // gNB rx_port (we bind with REP, gNB connects with REQ)
  std::string bind_addr = "0.0.0.0";
  int port = 4043;                // rfsim server port
  double srate = 46.08e6;         // samples per second, only used for pacing and for printing times
  double dl_scale = 4096.0;       // int16 = float * dl_scale
  double ul_scale = 4096.0;       // float = int16 / ul_scale
  unsigned chunk = 11520;         // UL samples per ZMQ reply
  int wait_ms = 3000;             // max wait for the UE per UL chunk before serving zeros
  bool pace_idle = true;          // pace UL service to real time while the UE is absent or has not written yet
  long ul_shift = 0;              // add to UE UL timestamps (samples), experiment lever
  double ul_noise = 0.0;          // AWGN rms per I/Q component added to the served UL, in float units (gNB full scale 1.0)
  int stats_s = 1;
  int max_ue_hold_ms = 0;         // unused
};
Cfg cfg;

constexpr size_t RING = size_t(1) << 22; // samples, 91 ms at 46.08 Msps
constexpr size_t RING_MASK = RING - 1;
constexpr size_t MAX_ZMQ_BYTES = size_t(32) << 20;

struct RfsimHdr {
  uint32_t size;
  uint32_t nbAnt;
  uint64_t timestamp;
  uint32_t option_value;
  uint32_t option_flag;
};
static_assert(sizeof(RfsimHdr) == 24, "rfsim header must be 24 bytes");

std::atomic<bool> g_stop{false};
void* g_zctx = nullptr;

// DL side + connection state
std::mutex g_conn_mx;
int g_ue_fd = -1;       // guarded by g_conn_mx
uint64_t g_dl_next = 0; // guarded by g_conn_mx (next DL sample number)

// UL side
std::mutex g_mx;
std::condition_variable g_cv;
std::vector<float> g_ring(2 * RING, 0.0f); // interleaved I,Q floats (already scaled to gNB units)
uint64_t g_ul_served = 0;                  // first UL sample number not yet served to the gNB
uint64_t g_ue_w = 0;                       // UE watermark: max(timestamp+size) written by the UE
bool g_ue_conn = false;
bool g_ue_wrote = false;

// statistics
struct Rms {
  double sumsq = 0;
  double peak = 0;
  uint64_t n = 0;
};
std::mutex g_st_mx;
Rms st_dl_f, st_dl_i, st_ul_i, st_ul_f; // dl float in, dl int16 out, ul int16 in, ul float out
std::atomic<uint64_t> st_dl_blocks{0}, st_dl_dropped{0}, st_ul_chunks{0}, st_ul_timeouts{0}, st_late{0}, st_early{0},
    st_ue_blocks{0}, st_ue_conns{0}, st_dl_sat{0};

void accum(Rms& r, const float* x, size_t n_floats, double mul, size_t stride = 5)
{
  double s = 0, pk = 0;
  uint64_t c = 0;
  for (size_t i = 0; i + 1 < n_floats; i += 2 * stride) {
    double a = x[i] * mul, b = x[i + 1] * mul;
    s += a * a + b * b;
    pk = std::max(pk, std::max(std::fabs(a), std::fabs(b)));
    ++c;
  }
  std::lock_guard<std::mutex> lk(g_st_mx);
  r.sumsq += s;
  r.n += c;
  r.peak = std::max(r.peak, pk);
}
void accum_i16(Rms& r, const int16_t* x, size_t n_vals, size_t stride = 5)
{
  double s = 0, pk = 0;
  uint64_t c = 0;
  for (size_t i = 0; i + 1 < n_vals; i += 2 * stride) {
    double a = x[i], b = x[i + 1];
    s += a * a + b * b;
    pk = std::max(pk, std::max(std::fabs(a), std::fabs(b)));
    ++c;
  }
  std::lock_guard<std::mutex> lk(g_st_mx);
  r.sumsq += s;
  r.n += c;
  r.peak = std::max(r.peak, pk);
}

// ---------------------------------------------------------------------------------------------- conversions
// float (I,Q interleaved, n_vals floats) -> int16 with scale, rounding, saturation. Returns number of saturated values.
uint64_t f32_to_i16(const float* in, int16_t* out, size_t n_vals, float scale)
{
  uint64_t sat = 0;
  size_t i = 0;
#if defined(__ARM_NEON)
  const float32x4_t sc = vdupq_n_f32(scale);
  const float32x4_t hi = vdupq_n_f32(32767.0f), lo = vdupq_n_f32(-32768.0f);
  for (; i + 8 <= n_vals; i += 8) {
    float32x4_t a = vmulq_f32(vld1q_f32(in + i), sc);
    float32x4_t b = vmulq_f32(vld1q_f32(in + i + 4), sc);
    uint32x4_t sa = vorrq_u32(vcgtq_f32(a, hi), vcltq_f32(a, lo));
    uint32x4_t sb = vorrq_u32(vcgtq_f32(b, hi), vcltq_f32(b, lo));
    sat += vaddvq_u32(vshrq_n_u32(vorrq_u32(sa, sb), 31)) ? 1 : 0;
    int32x4_t ia = vcvtnq_s32_f32(a);
    int32x4_t ib = vcvtnq_s32_f32(b);
    vst1q_s16(out + i, vcombine_s16(vqmovn_s32(ia), vqmovn_s32(ib)));
  }
#endif
  for (; i < n_vals; ++i) {
    float v = in[i] * scale;
    if (v > 32767.0f) {
      v = 32767.0f;
      ++sat;
    } else if (v < -32768.0f) {
      v = -32768.0f;
      ++sat;
    }
    out[i] = (int16_t)lrintf(v);
  }
  return sat;
}

// ---------------------------------------------------------------------------------------------- socket helpers
bool send_all(int fd, const void* buf, size_t len)
{
  const char* p = static_cast<const char*>(buf);
  while (len) {
    ssize_t n = ::send(fd, p, len, MSG_NOSIGNAL);
    if (n < 0) {
      if (errno == EINTR) continue;
      if (errno == EAGAIN || errno == EWOULDBLOCK) {
        if (g_stop) return false;
        continue;
      }
      return false;
    }
    if (n == 0) return false;
    p += n;
    len -= size_t(n);
  }
  return true;
}

bool recv_all(int fd, void* buf, size_t len)
{
  char* p = static_cast<char*>(buf);
  while (len) {
    ssize_t n = ::recv(fd, p, len, 0);
    if (n < 0) {
      if (errno == EINTR) continue;
      if (errno == EAGAIN || errno == EWOULDBLOCK) {
        if (g_stop) return false;
        continue; // receive timeout, check stop and retry
      }
      return false;
    }
    if (n == 0) return false; // peer closed
    p += n;
    len -= size_t(n);
  }
  return true;
}

// ---------------------------------------------------------------------------------------------- DL thread
void dl_thread()
{
  void* s = zmq_socket(g_zctx, ZMQ_REQ);
  int linger = 0;
  zmq_setsockopt(s, ZMQ_LINGER, &linger, sizeof(linger));
  if (zmq_connect(s, cfg.gnb_tx.c_str()) != 0) {
    fprintf(stderr, "[bridge] DL: zmq_connect(%s) failed: %s\n", cfg.gnb_tx.c_str(), zmq_strerror(zmq_errno()));
    g_stop = true;
    return;
  }
  fprintf(stderr, "[bridge] DL: REQ connected to %s\n", cfg.gnb_tx.c_str());
  std::vector<float> in(MAX_ZMQ_BYTES / sizeof(float));
  std::vector<char> out; // 24-byte header + 4-byte gain + int16 samples
  while (!g_stop) {
    uint8_t req = 0;
    if (zmq_send(s, &req, 1, 0) < 0) {
      if (zmq_errno() == ETERM) break;
      continue;
    }
    int n = -1;
    while (!g_stop) {
      zmq_pollitem_t pi{s, 0, ZMQ_POLLIN, 0};
      int r = zmq_poll(&pi, 1, 200);
      if (r > 0) {
        n = zmq_recv(s, in.data(), MAX_ZMQ_BYTES, 0);
        break;
      }
    }
    if (n < 0) break;
    if (size_t(n) > MAX_ZMQ_BYTES || (n % 8) != 0) {
      fprintf(stderr, "[bridge] DL: bad ZMQ message of %d bytes\n", n);
      continue;
    }
    size_t ns = size_t(n) / 8;
    out.resize(sizeof(RfsimHdr) + sizeof(float) + ns * 4);
    int16_t* o = reinterpret_cast<int16_t*>(out.data() + sizeof(RfsimHdr) + sizeof(float));
    uint64_t sat = f32_to_i16(in.data(), o, ns * 2, (float)cfg.dl_scale);
    if (sat) st_dl_sat += sat;
    accum(st_dl_f, in.data(), ns * 2, 1.0);
    accum_i16(st_dl_i, o, ns * 2);
    {
      std::lock_guard<std::mutex> lk(g_conn_mx);
      uint64_t ts = g_dl_next;
      g_dl_next += ns;
      if (g_ue_fd >= 0) {
        RfsimHdr h{uint32_t(ns), 1u, ts, 0u, 0u};
        std::memcpy(out.data(), &h, sizeof(h));
        float gain = 0.0f;
        std::memcpy(out.data() + sizeof(h), &gain, sizeof(gain));
        if (!send_all(g_ue_fd, out.data(), out.size())) {
          ::shutdown(g_ue_fd, SHUT_RDWR); // the UE thread notices and cleans up
          ++st_dl_dropped;
        } else {
          ++st_dl_blocks;
        }
      } else {
        ++st_dl_dropped;
      }
    }
  }
  zmq_close(s);
}

// ---------------------------------------------------------------------------------------------- UE (rfsim server) thread
void process_ue_block(const RfsimHdr& h, const float* gains_db, const int16_t* s0)
{
  const float g = std::pow(10.0f, gains_db[0] / 20.0f) / (float)cfg.ul_scale;
  const uint64_t ts = uint64_t(int64_t(h.timestamp) + cfg.ul_shift);
  const uint64_t end = ts + h.size;
  std::unique_lock<std::mutex> lk(g_mx);
  g_ue_wrote = true;
  if (end > g_ue_w) g_ue_w = end;
  const uint64_t lo = std::max(ts, g_ul_served);
  const uint64_t hi = std::min(end, g_ul_served + RING);
  if (lo > ts) st_late += std::min<uint64_t>(lo - ts, h.size);
  if (end > hi) st_early += end - std::max(hi, ts);
  for (uint64_t t = lo; t < hi; ++t) {
    const size_t k = size_t(t - ts);
    float* r = &g_ring[2 * (t & RING_MASK)];
    r[0] += s0[2 * k] * g;
    r[1] += s0[2 * k + 1] * g;
  }
  lk.unlock();
  g_cv.notify_all();
  ++st_ue_blocks;
}

void ue_thread()
{
  int ls = ::socket(AF_INET, SOCK_STREAM, 0);
  int one = 1;
  ::setsockopt(ls, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
  sockaddr_in a{};
  a.sin_family = AF_INET;
  a.sin_port = htons(uint16_t(cfg.port));
  inet_pton(AF_INET, cfg.bind_addr.c_str(), &a.sin_addr);
  if (::bind(ls, reinterpret_cast<sockaddr*>(&a), sizeof(a)) != 0 || ::listen(ls, 4) != 0) {
    fprintf(stderr, "[bridge] UE: bind/listen on %s:%d failed: %s\n", cfg.bind_addr.c_str(), cfg.port, strerror(errno));
    g_stop = true;
    return;
  }
  fprintf(stderr, "[bridge] UE: rfsim server listening on %s:%d\n", cfg.bind_addr.c_str(), cfg.port);
  std::vector<char> buf;
  while (!g_stop) {
    pollfd pf{ls, POLLIN, 0};
    if (::poll(&pf, 1, 200) <= 0) continue;
    int fd = ::accept(ls, nullptr, nullptr);
    if (fd < 0) continue;
    ::setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
    timeval tv{1, 0};
    ::setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    ++st_ue_conns;
    {
      std::lock_guard<std::mutex> lk(g_mx);
      std::fill(g_ring.begin(), g_ring.end(), 0.0f);
      g_ue_w = g_ul_served;
      g_ue_wrote = false;
      g_ue_conn = true;
    }
    {
      std::lock_guard<std::mutex> lk(g_conn_mx);
      RfsimHdr h{1u, 1u, g_dl_next, 0u, 0u};
      float gain = 0.0f;
      int16_t z[2] = {0, 0};
      char hello[sizeof(h) + sizeof(gain) + sizeof(z)];
      std::memcpy(hello, &h, sizeof(h));
      std::memcpy(hello + sizeof(h), &gain, sizeof(gain));
      std::memcpy(hello + sizeof(h) + sizeof(gain), z, sizeof(z));
      if (!send_all(fd, hello, sizeof(hello))) {
        ::close(fd);
        std::lock_guard<std::mutex> lk2(g_mx);
        g_ue_conn = false;
        continue;
      }
      g_ue_fd = fd;
      fprintf(stderr, "[bridge] UE connected, greeting timestamp %lu (DL sample number)\n", (unsigned long)g_dl_next);
    }
    for (;;) {
      RfsimHdr h;
      if (!recv_all(fd, &h, sizeof(h))) break;
      if (h.nbAnt == 0 || h.nbAnt > 8 || h.size > (1u << 24)) {
        fprintf(stderr, "[bridge] UE: bad block header size=%u nbAnt=%u, dropping connection\n", h.size, h.nbAnt);
        break;
      }
      const size_t gains_bytes = sizeof(float) * h.nbAnt;
      const size_t payload = size_t(4) * h.size * h.nbAnt;
      buf.resize(gains_bytes + payload);
      if (!recv_all(fd, buf.data(), buf.size())) break;
      const float* gains = reinterpret_cast<const float*>(buf.data());
      const int16_t* s0 = reinterpret_cast<const int16_t*>(buf.data() + gains_bytes);
      accum_i16(st_ul_i, s0, size_t(h.size) * 2);
      process_ue_block(h, gains, s0);
    }
    fprintf(stderr, "[bridge] UE disconnected\n");
    {
      std::lock_guard<std::mutex> lk(g_conn_mx);
      ::close(fd);
      g_ue_fd = -1;
    }
    {
      std::lock_guard<std::mutex> lk(g_mx);
      g_ue_conn = false;
      g_ue_wrote = false;
    }
    g_cv.notify_all();
  }
  ::close(ls);
}

// ---------------------------------------------------------------------------------------------- UL thread
void ul_thread()
{
  void* s = zmq_socket(g_zctx, ZMQ_REP);
  int linger = 0;
  zmq_setsockopt(s, ZMQ_LINGER, &linger, sizeof(linger));
  if (zmq_bind(s, cfg.gnb_rx.c_str()) != 0) {
    fprintf(stderr, "[bridge] UL: zmq_bind(%s) failed: %s\n", cfg.gnb_rx.c_str(), zmq_strerror(zmq_errno()));
    g_stop = true;
    return;
  }
  fprintf(stderr, "[bridge] UL: REP bound to %s\n", cfg.gnb_rx.c_str());
  const size_t C = cfg.chunk;
  std::vector<float> out(2 * C);
  std::mt19937 rng(12345);
  std::normal_distribution<float> nd(0.0f, 1.0f);
  bool paced_started = false;
  clk::time_point t0;
  while (!g_stop) {
    uint8_t req;
    zmq_pollitem_t pi{s, 0, ZMQ_POLLIN, 0};
    if (zmq_poll(&pi, 1, 200) <= 0) continue;
    if (zmq_recv(s, &req, 1, 0) < 0) continue;

    uint64_t m;
    bool gated = false;
    bool timed_out = false;
    {
      std::unique_lock<std::mutex> lk(g_mx);
      m = g_ul_served;
      gated = g_ue_conn && g_ue_wrote;
      if (gated) {
        const bool ok = g_cv.wait_for(lk, std::chrono::milliseconds(cfg.wait_ms), [&] {
          return g_stop.load() || !(g_ue_conn && g_ue_wrote) || g_ue_w >= m + C;
        });
        if (!ok) {
          timed_out = true;
          ++st_ul_timeouts;
        }
        gated = g_ue_conn && g_ue_wrote;
      }
    }
    if (!gated && cfg.pace_idle) {
      if (!paced_started) {
        t0 = clk::now() - std::chrono::nanoseconds(int64_t(1e9 * double(m) / cfg.srate));
        paced_started = true;
      }
      std::this_thread::sleep_until(t0 + std::chrono::nanoseconds(int64_t(1e9 * double(m + C) / cfg.srate)));
    }
    {
      std::lock_guard<std::mutex> lk(g_mx);
      // The UE may have connected meanwhile; whatever is in the ring is served, zeros elsewhere.
      for (size_t i = 0; i < C; ++i) {
        float* r = &g_ring[2 * ((m + i) & RING_MASK)];
        out[2 * i] = r[0];
        out[2 * i + 1] = r[1];
        r[0] = 0.0f;
        r[1] = 0.0f;
      }
      g_ul_served = m + C;
    }
    if (cfg.ul_noise > 0.0) {
      for (size_t i = 0; i < 2 * C; ++i) out[i] += cfg.ul_noise * nd(rng);
    }
    accum(st_ul_f, out.data(), 2 * C, 1.0);
    if (zmq_send(s, out.data(), 2 * C * sizeof(float), 0) < 0) {
      fprintf(stderr, "[bridge] UL: zmq_send failed: %s\n", zmq_strerror(zmq_errno()));
      continue;
    }
    ++st_ul_chunks;
    (void)timed_out;
  }
  zmq_close(s);
}

// ---------------------------------------------------------------------------------------------- stats thread
void stats_thread()
{
  const auto start = clk::now();
  uint64_t last_dl = 0, last_ul = 0;
  auto last = start;
  while (!g_stop) {
    for (int i = 0; i < cfg.stats_s * 10 && !g_stop; ++i) std::this_thread::sleep_for(std::chrono::milliseconds(100));
    if (g_stop) break;
    const auto now = clk::now();
    const double wall = std::chrono::duration<double>(now - start).count();
    const double dt = std::chrono::duration<double>(now - last).count();
    last = now;
    uint64_t dl, ul, w;
    int ue;
    bool wrote;
    {
      std::lock_guard<std::mutex> lk(g_conn_mx);
      dl = g_dl_next;
    }
    {
      std::lock_guard<std::mutex> lk(g_mx);
      ul = g_ul_served;
      w = g_ue_w;
      ue = g_ue_conn;
      wrote = g_ue_wrote;
    }
    Rms a, b, c, d;
    {
      std::lock_guard<std::mutex> lk(g_st_mx);
      a = st_dl_f; b = st_dl_i; c = st_ul_i; d = st_ul_f;
      st_dl_f = st_dl_i = st_ul_i = st_ul_f = Rms{};
    }
    auto rms = [](const Rms& r) { return r.n ? std::sqrt(r.sumsq / (2.0 * r.n)) : 0.0; };
    const double sps = cfg.srate;
    fprintf(stderr,
            "[bridge] wall %.0fs  sim: dl %.3fs ul %.3fs  speed dl %.2fx ul %.2fx | dl-ul %+.2f slots, ue_w-ul %+.2f slots | "
            "rms dl_f %.4f (pk %.3f) dl_i16 %.0f (pk %.0f)  ue_i16 %.0f (pk %.0f)  ul_f %.4f | "
            "dlblk %lu ulchunk %lu to %lu late %lu early %lu sat %lu drop %lu | ue %s%s conns %lu\n",
            wall, dl / sps, ul / sps, (dl - last_dl) / sps / dt, (ul - last_ul) / sps / dt,
            (double(dl) - double(ul)) / 23040.0 * (sps / 46.08e6), (double(w) - double(ul)) / 23040.0 * (sps / 46.08e6),
            rms(a), a.peak, rms(b), b.peak, rms(c), c.peak, rms(d), (unsigned long)st_dl_blocks.load(),
            (unsigned long)st_ul_chunks.load(), (unsigned long)st_ul_timeouts.load(), (unsigned long)st_late.load(),
            (unsigned long)st_early.load(), (unsigned long)st_dl_sat.load(), (unsigned long)st_dl_dropped.load(),
            ue ? "connected" : "absent", ue && !wrote ? "(no write yet)" : "", (unsigned long)st_ue_conns.load());
    last_dl = dl;
    last_ul = ul;
  }
}

void on_sig(int) { g_stop = true; }

void usage()
{
  fprintf(stderr,
          "usage: zmq_rfsim_bridge [options]\n"
          "  --gnb-tx EP       gNB tx_port, bridge connects with REQ (default %s)\n"
          "  --gnb-rx EP       gNB rx_port, bridge binds with REP (default %s)\n"
          "  --port N          rfsim TCP server port (default %d)\n"
          "  --bind ADDR       rfsim server bind address (default %s)\n"
          "  --srate HZ        sample rate, for pacing and printing (default %.0f)\n"
          "  --dl-scale S      int16 = float * S towards the UE (default %.0f)\n"
          "  --ul-scale S      float = int16 / S towards the gNB (default %.0f)\n"
          "  --chunk N         UL samples per ZMQ reply (default %u)\n"
          "  --wait-ms N       max wait for the UE per UL chunk before zero fill (default %d)\n"
          "  --no-pace         do not pace UL service to real time while the UE is absent\n"
          "  --ul-shift N      add N samples to UE UL timestamps (default %ld)\n"
          "  --ul-noise X      AWGN rms per I/Q on the served UL, gNB float units (default %.3g)\n"
          "  --stats S         statistics interval in seconds (default %d)\n",
          cfg.gnb_tx.c_str(), cfg.gnb_rx.c_str(), cfg.port, cfg.bind_addr.c_str(), cfg.srate, cfg.dl_scale, cfg.ul_scale,
          cfg.chunk, cfg.wait_ms, cfg.ul_shift, cfg.ul_noise, cfg.stats_s);
}

} // namespace

int main(int argc, char** argv)
{
  for (int i = 1; i < argc; ++i) {
    std::string a = argv[i];
    auto next = [&]() -> const char* {
      if (i + 1 >= argc) {
        usage();
        exit(2);
      }
      return argv[++i];
    };
    if (a == "--gnb-tx") cfg.gnb_tx = next();
    else if (a == "--gnb-rx") cfg.gnb_rx = next();
    else if (a == "--port") cfg.port = atoi(next());
    else if (a == "--bind") cfg.bind_addr = next();
    else if (a == "--srate") cfg.srate = atof(next());
    else if (a == "--dl-scale") cfg.dl_scale = atof(next());
    else if (a == "--ul-scale") cfg.ul_scale = atof(next());
    else if (a == "--chunk") cfg.chunk = unsigned(atoi(next()));
    else if (a == "--wait-ms") cfg.wait_ms = atoi(next());
    else if (a == "--no-pace") cfg.pace_idle = false;
    else if (a == "--ul-shift") cfg.ul_shift = atol(next());
    else if (a == "--ul-noise") cfg.ul_noise = atof(next());
    else if (a == "--stats") cfg.stats_s = atoi(next());
    else {
      usage();
      return 2;
    }
  }
  signal(SIGINT, on_sig);
  signal(SIGTERM, on_sig);
  signal(SIGPIPE, SIG_IGN);

  fprintf(stderr,
          "[bridge] start: gnb_tx=%s gnb_rx=%s rfsim=%s:%d srate=%.0f dl_scale=%.0f ul_scale=%.0f chunk=%u wait_ms=%d "
          "pace_idle=%d ul_shift=%ld ul_noise=%g\n",
          cfg.gnb_tx.c_str(), cfg.gnb_rx.c_str(), cfg.bind_addr.c_str(), cfg.port, cfg.srate, cfg.dl_scale, cfg.ul_scale,
          cfg.chunk, cfg.wait_ms, cfg.pace_idle, cfg.ul_shift, cfg.ul_noise);
  g_zctx = zmq_ctx_new();
  zmq_ctx_set(g_zctx, ZMQ_IO_THREADS, 2);
  std::thread tu(ul_thread), tue(ue_thread), td(dl_thread), ts(stats_thread);
  td.join();
  g_stop = true;
  g_cv.notify_all();
  tu.join();
  tue.join();
  ts.join();
  zmq_ctx_term(g_zctx);
  return 0;
}
