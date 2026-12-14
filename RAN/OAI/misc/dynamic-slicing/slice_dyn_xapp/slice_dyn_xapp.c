/*
 * slice_dyn_xapp - FlexRIC xApp for runtime ("dynamic") slicing of the OAI gNB
 * through the SLICE service model (ran function 145) extended with the
 * SLICE_ALG_SM_V0_RATIO {min, dedicated, max} parameter type.
 *
 * Slice identity: E2 slice id = (sst << 24) | sd   (sd 0xffffff = no SD).
 * The gNB only accepts S-NSSAIs of its pre-provisioned pool (snssaiList);
 * max_ratio 0 = pooled (inactive).
 *
 * One-shot CLI (connects, does one thing, exits; exit code 0 = OK/ACK):
 *   slice_dyn_xapp [-c flexric.conf] show [--json]
 *   slice_dyn_xapp [-c flexric.conf] ratio <sst> <sd> <min> <ded> <max>
 *   slice_dyn_xapp [-c flexric.conf] policy sst:sd:min:ded:max [...]
 *   slice_dyn_xapp [-c flexric.conf] add-sensor <sst> <sd> <ratio> [<min> [<ded>]]
 *   slice_dyn_xapp [-c flexric.conf] remove-sensor <sst> <sd> [...]
 *   slice_dyn_xapp [-c flexric.conf] assoc <rnti> <sst> <sd>      (gNB rejects: test only)
 *   slice_dyn_xapp [-c flexric.conf] raw-static <sst> <sd>        (non-RATIO params: test only)
 * Long-running modes (one E2 connection + a 1 s SLICE subscription kept open):
 *   slice_dyn_xapp [-c flexric.conf] serve [--port 7000] [--bind 0.0.0.0]
 *       line-oriented TCP command server, same commands as the CLI (one per
 *       line); every reply ends with a line "OK ..." or "FAILURE ...".
 *   slice_dyn_xapp [-c flexric.conf] repl     same protocol on stdin/stdout
 * <sd>: decimal, 0x-hex or "none".
 */

#include "../../../../src/xApp/e42_xapp_api.h"
#include "../../../../src/sm/slice_sm/slice_sm_id.h"
#include "../../../../src/sm/slice_sm/ie/slice_data_ie.h"
#include "../../../../src/util/time_now_us.h"

#include <arpa/inet.h>
#include <assert.h>
#include <errno.h>
#include <inttypes.h>
#include <netinet/in.h>
#include <pthread.h>
#include <signal.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <unistd.h>

#define SD_NONE 0xffffffu
#define MAX_SL 16
#define MAX_UE 64
#define SLICE_ID(sst, sd) ((((uint32_t)(sst)) << 24) | ((uint32_t)(sd)&0xffffffu))

/* ------------------------------------------------------------------ output */

typedef struct {
  FILE *f;
} out_t;

static void outf(out_t *o, const char *fmt, ...) __attribute__((format(printf, 2, 3)));
static void outf(out_t *o, const char *fmt, ...)
{
  va_list ap;
  va_start(ap, fmt);
  vfprintf(o->f, fmt, ap);
  va_end(ap);
  fflush(o->f);
}

/* ----------------------------------------------------- indication cache */

typedef struct {
  uint32_t id;
  char label[32];
  char state[16];
  int type;
  uint8_t min, ded, max;
  uint64_t dl_bytes, dl_prbs, ul_bytes, ul_prbs;
} sl_t;

typedef struct {
  bool valid;
  uint64_t seq; /* number of indications received */
  int64_t tstamp; /* gNB timestamp (us) */
  int64_t rx_us; /* local rx time */
  char sched[32];
  int n;
  sl_t s[MAX_SL];
  int nue;
  struct {
    uint16_t rnti;
    uint32_t dl_id, ul_id;
  } ue[MAX_UE];
} cache_t;

static pthread_mutex_t cache_mtx = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t cache_cv = PTHREAD_COND_INITIALIZER;
static cache_t cache;

static void copy_str(char *dst, size_t cap, const char *src, uint32_t len)
{
  size_t n = len < cap - 1 ? len : cap - 1;
  if (src && n)
    memcpy(dst, src, n);
  dst[src ? n : 0] = '\0';
}

static void sm_cb_slice(sm_ag_if_rd_t const *rd)
{
  assert(rd != NULL);
  if (rd->type != INDICATION_MSG_AGENT_IF_ANS_V0 || rd->ind.type != SLICE_STATS_V0)
    return;
  slice_ind_msg_t const *m = &rd->ind.slice.msg;
  cache_t c = {0};
  c.valid = true;
  c.tstamp = m->tstamp;
  c.rx_us = time_now_us();
  copy_str(c.sched, sizeof(c.sched), m->slice_conf.dl.sched_name, m->slice_conf.dl.len_sched_name);
  for (uint32_t i = 0; i < m->slice_conf.dl.len_slices && c.n < MAX_SL; i++) {
    fr_slice_t const *s = &m->slice_conf.dl.slices[i];
    sl_t *d = &c.s[c.n++];
    d->id = s->id;
    copy_str(d->label, sizeof(d->label), s->label, s->len_label);
    copy_str(d->state, sizeof(d->state), s->sched, s->len_sched);
    d->type = s->params.type;
    if (s->params.type == SLICE_ALG_SM_V0_RATIO) {
      ratio_slice_t const *r = &s->params.u.ratio;
      d->min = r->min_ratio;
      d->ded = r->dedicated_ratio;
      d->max = r->max_ratio;
      d->dl_bytes = r->dl_bytes;
      d->dl_prbs = r->dl_prbs;
      d->ul_bytes = r->ul_bytes;
      d->ul_prbs = r->ul_prbs;
    }
  }
  for (uint32_t i = 0; i < m->ue_slice_conf.len_ue_slice && c.nue < MAX_UE; i++) {
    c.ue[c.nue].rnti = m->ue_slice_conf.ues[i].rnti;
    c.ue[c.nue].dl_id = m->ue_slice_conf.ues[i].dl_id;
    c.ue[c.nue].ul_id = m->ue_slice_conf.ues[i].ul_id;
    c.nue++;
  }
  pthread_mutex_lock(&cache_mtx);
  c.seq = cache.seq + 1;
  cache = c;
  pthread_cond_broadcast(&cache_cv);
  pthread_mutex_unlock(&cache_mtx);
}

/* wait for an indication newer than `after_seq`; false on timeout */
static bool wait_ind(uint64_t after_seq, int timeout_ms, cache_t *out)
{
  struct timespec ts;
  clock_gettime(CLOCK_REALTIME, &ts);
  ts.tv_sec += timeout_ms / 1000;
  ts.tv_nsec += (long)(timeout_ms % 1000) * 1000000L;
  if (ts.tv_nsec >= 1000000000L) {
    ts.tv_sec++;
    ts.tv_nsec -= 1000000000L;
  }
  pthread_mutex_lock(&cache_mtx);
  int rc = 0;
  while (cache.seq <= after_seq && rc == 0)
    rc = pthread_cond_timedwait(&cache_cv, &cache_mtx, &ts);
  bool ok = cache.seq > after_seq;
  if (ok)
    *out = cache;
  pthread_mutex_unlock(&cache_mtx);
  return ok;
}

static uint64_t cache_seq(void)
{
  pthread_mutex_lock(&cache_mtx);
  uint64_t s = cache.seq;
  pthread_mutex_unlock(&cache_mtx);
  return s;
}

/* ------------------------------------------------------------- E2 plumbing */

static e2_node_arr_xapp_t nodes;
static int node_idx = -1;
static int sub_handle = -1;

static bool node_has_slice_sm(e2_node_connected_xapp_t const *n)
{
  for (size_t j = 0; j < n->len_rf; j++)
    if (n->rf[j].id == SM_SLICE_ID)
      return true;
  return false;
}

/* (re)select the first E2 node exposing the SLICE SM */
static bool select_node(int wait_s)
{
  for (int t = 0; t <= wait_s * 10; t++) {
    free_e2_node_arr_xapp(&nodes);
    nodes = e2_nodes_xapp_api();
    for (int i = 0; i < nodes.len; i++) {
      if (node_has_slice_sm(&nodes.n[i])) {
        node_idx = i;
        return true;
      }
    }
    usleep(100000);
  }
  node_idx = -1;
  return false;
}

static bool subscribe(const char *period)
{
  if (node_idx < 0)
    return false;
  sm_ans_xapp_t a = report_sm_xapp_api(&nodes.n[node_idx].id, SM_SLICE_ID, (void *)period, sm_cb_slice);
  if (!a.success)
    return false;
  sub_handle = a.u.handle;
  return true;
}

static void unsubscribe(void)
{
  if (sub_handle >= 0)
    rm_report_sm_xapp_api(sub_handle);
  sub_handle = -1;
}

/* send one SLICE control message; prints the outcome; returns 0 = ACK */
static int send_ctrl(out_t *o, slice_ctrl_req_data_t *req, const char *what)
{
  if (node_idx < 0 && !select_node(2)) {
    outf(o, "FAILURE no E2 node with the SLICE SM (id %d) connected\n", SM_SLICE_ID);
    return 1;
  }
  int64_t t0 = time_now_us();
  sm_ans_xapp_t a = control_sm_xapp_api(&nodes.n[node_idx].id, SM_SLICE_ID, req);
  int64_t dt = time_now_us() - t0;

  uint8_t buf[1024];
  bool failed = false;
  int cp = 0, cv = 0;
  size_t len = last_ctrl_outcome_xapp_api(buf, sizeof(buf), &failed, &cp, &cv);
  /* SLICE SM plain control outcome: ans (enum, 4 B) | len_diag (4 B) | diag */
  char diag[600] = "";
  int ans = -1;
  if (len >= 8 && len <= sizeof(buf)) {
    uint32_t ld;
    memcpy(&ans, buf, 4);
    memcpy(&ld, buf + 4, 4);
    if (ld > len - 8)
      ld = len - 8;
    copy_str(diag, sizeof(diag), (const char *)buf + 8, ld);
  }
  if (a.success && !failed) {
    outf(o, "OK %s: RIC CONTROL ACK in %.1f ms: %s\n", what, dt / 1000.0, diag);
    return 0;
  }
  outf(o, "FAILURE %s: RIC CONTROL FAILURE in %.1f ms (cause %d/%d): %s\n", what, dt / 1000.0, cp, cv, diag);
  return 2;
}

/* ------------------------------------------------------------ messages */

static char *dupn(const char *s, uint32_t *len)
{
  *len = strlen(s);
  char *p = malloc(*len + 1);
  memcpy(p, s, *len + 1);
  return p;
}

typedef struct {
  uint8_t sst;
  uint32_t sd;
  int min, ded, max;
} pol_t;

static void fill_add_mod(slice_ctrl_req_data_t *req, const pol_t *p, int n)
{
  memset(req, 0, sizeof(*req));
  req->msg.type = SLICE_CTRL_SM_V0_ADD;
  ul_dl_slice_conf_t *dl = &req->msg.u.add_mod_slice.dl;
  ul_dl_slice_conf_t *ul = &req->msg.u.add_mod_slice.ul;
  dl->sched_name = dupn("tdm-ratio", &dl->len_sched_name);
  ul->sched_name = dupn("ul-hard-iso-ratio", &ul->len_sched_name); /* UL list left empty: DL is authoritative */
  dl->len_slices = n;
  dl->slices = calloc(n, sizeof(fr_slice_t));
  for (int i = 0; i < n; i++) {
    fr_slice_t *s = &dl->slices[i];
    char label[32];
    s->id = SLICE_ID(p[i].sst, p[i].sd);
    if (p[i].sd == SD_NONE)
      snprintf(label, sizeof(label), "sst%d-sdnone", p[i].sst);
    else
      snprintf(label, sizeof(label), "sst%d-sd%u", p[i].sst, p[i].sd);
    s->label = dupn(label, &s->len_label);
    s->sched = dupn("ratio", &s->len_sched);
    s->params.type = SLICE_ALG_SM_V0_RATIO;
    s->params.u.ratio.min_ratio = (uint8_t)p[i].min;
    s->params.u.ratio.dedicated_ratio = (uint8_t)p[i].ded;
    s->params.u.ratio.max_ratio = (uint8_t)p[i].max;
  }
}

/* ------------------------------------------------------------ parsing */

static bool parse_int(const char *s, long lo, long hi, long *v)
{
  if (!s || !*s)
    return false;
  char *e;
  errno = 0;
  long x = strtol(s, &e, 0);
  if (errno || *e || x < lo || x > hi)
    return false;
  *v = x;
  return true;
}

static bool parse_sd(const char *s, uint32_t *sd)
{
  if (s && strcmp(s, "none") == 0) {
    *sd = SD_NONE;
    return true;
  }
  long v;
  if (!parse_int(s, 0, 0xffffff, &v))
    return false;
  *sd = (uint32_t)v;
  return true;
}

static bool parse_sst(const char *s, uint8_t *sst)
{
  long v;
  if (!parse_int(s, 1, 255, &v))
    return false;
  *sst = (uint8_t)v;
  return true;
}

/* ratios are passed through unvalidated (0..255) so the gNB's validation is exercised */
static bool parse_ratio(const char *s, int *r)
{
  long v;
  if (!parse_int(s, 0, 255, &v))
    return false;
  *r = (int)v;
  return true;
}

/* ------------------------------------------------------------ commands */

static const char *slice_name(const cache_t *c, uint32_t id)
{
  for (int i = 0; i < c->n; i++)
    if (c->s[i].id == id)
      return c->s[i].label;
  return "?";
}

static int cmd_show(out_t *o, bool json, bool fresh)
{
  cache_t c;
  /* fresh: wait for the next indication (state after the last control) */
  uint64_t after = fresh ? cache_seq() : 0;
  if (!wait_ind(after, 3000, &c)) {
    outf(o, "FAILURE no SLICE indication received within 3 s\n");
    return 3;
  }
  if (json) {
    outf(o, "{\"tstamp_us\":%" PRId64 ",\"seq\":%" PRIu64 ",\"sched\":\"%s\",\"slices\":[", c.tstamp, c.seq, c.sched);
    for (int i = 0; i < c.n; i++) {
      sl_t *s = &c.s[i];
      outf(o,
           "%s{\"id\":%u,\"sst\":%u,\"sd\":%u,\"label\":\"%s\",\"state\":\"%s\",\"min\":%u,\"ded\":%u,\"max\":%u,"
           "\"dl_bytes\":%" PRIu64 ",\"dl_prbs\":%" PRIu64 ",\"ul_bytes\":%" PRIu64 ",\"ul_prbs\":%" PRIu64 "}",
           i ? "," : "", s->id, s->id >> 24, s->id & 0xffffff, s->label, s->state, s->min, s->ded, s->max, s->dl_bytes,
           s->dl_prbs, s->ul_bytes, s->ul_prbs);
    }
    outf(o, "],\"ues\":[");
    for (int i = 0; i < c.nue; i++)
      outf(o, "%s{\"rnti\":%u,\"dl_id\":%u,\"ul_id\":%u}", i ? "," : "", c.ue[i].rnti, c.ue[i].dl_id, c.ue[i].ul_id);
    outf(o, "]}\n");
    outf(o, "OK\n");
    return 0;
  }
  outf(o, "E2 SLICE indication #%" PRIu64 " (gNB tstamp %" PRId64 " us, age %.0f ms) sched %s\n", c.seq, c.tstamp,
       (time_now_us() - c.rx_us) / 1000.0, c.sched);
  outf(o, "        id label         sst       sd min ded max state        dl_bytes      dl_prbs     ul_bytes      ul_prbs\n");
  for (int i = 0; i < c.n; i++) {
    sl_t *s = &c.s[i];
    char sd[16];
    if (s->id == 0)
      snprintf(sd, sizeof(sd), "default");
    else if ((s->id & 0xffffff) == SD_NONE)
      snprintf(sd, sizeof(sd), "none");
    else
      snprintf(sd, sizeof(sd), "0x%06x", s->id & 0xffffff);
    outf(o, "0x%08x %-12s %4u %8s %3u %3u %3u %-8s %12" PRIu64 " %12" PRIu64 " %12" PRIu64 " %12" PRIu64 "\n", s->id, s->label,
         s->id >> 24, sd, s->min, s->ded, s->max, s->state, s->dl_bytes, s->dl_prbs, s->ul_bytes, s->ul_prbs);
  }
  for (int i = 0; i < c.nue; i++)
    outf(o, "UE rnti 0x%04x -> slice 0x%08x (%s)\n", c.ue[i].rnti, c.ue[i].dl_id, slice_name(&c, c.ue[i].dl_id));
  outf(o, "OK\n");
  return 0;
}

static int cmd_policy_n(out_t *o, pol_t *p, int n, const char *what)
{
  slice_ctrl_req_data_t req;
  fill_add_mod(&req, p, n);
  int rc = send_ctrl(o, &req, what);
  free_slice_ctrl_msg(&req.msg);
  return rc;
}

static int usage(out_t *o)
{
  outf(o,
       "FAILURE usage: show [--json] | ratio <sst> <sd> <min> <ded> <max> | policy sst:sd:min:ded:max ... |\n"
       "  add-sensor <sst> <sd> <ratio> [<min> [<ded>]] | remove-sensor <sst> <sd> [<sst> <sd> ...] |\n"
       "  assoc <rnti> <sst> <sd> | raw-static <sst> <sd>   (<sd>: decimal, 0x-hex or none)\n");
  return 64;
}

static int run_cmd(out_t *o, int argc, char **argv)
{
  if (argc < 1)
    return usage(o);
  const char *c = argv[0];
  char what[160];
  if (!strcmp(c, "show")) {
    bool json = argc > 1 && !strcmp(argv[1], "--json");
    return cmd_show(o, json, true);
  }
  if (!strcmp(c, "ratio") && argc == 6) {
    pol_t p;
    if (!parse_sst(argv[1], &p.sst) || !parse_sd(argv[2], &p.sd) || !parse_ratio(argv[3], &p.min) || !parse_ratio(argv[4], &p.ded)
        || !parse_ratio(argv[5], &p.max))
      return usage(o);
    snprintf(what, sizeof(what), "ratio sst %u sd 0x%06x %d/%d/%d", p.sst, p.sd, p.min, p.ded, p.max);
    return cmd_policy_n(o, &p, 1, what);
  }
  if (!strcmp(c, "policy") && argc >= 2) {
    pol_t p[MAX_SL];
    int n = 0;
    for (int i = 1; i < argc; i++) {
      if (n >= MAX_SL)
        return usage(o);
      char tmp[96];
      snprintf(tmp, sizeof(tmp), "%s", argv[i]);
      char *f[5];
      int k = 0;
      for (char *t = strtok(tmp, ":"); t && k < 5; t = strtok(NULL, ":"))
        f[k++] = t;
      if (k != 5 || !parse_sst(f[0], &p[n].sst) || !parse_sd(f[1], &p[n].sd) || !parse_ratio(f[2], &p[n].min)
          || !parse_ratio(f[3], &p[n].ded) || !parse_ratio(f[4], &p[n].max))
        return usage(o);
      n++;
    }
    snprintf(what, sizeof(what), "policy (%d slice(s))", n);
    return cmd_policy_n(o, p, n, what);
  }
  if (!strcmp(c, "add-sensor") && argc >= 4 && argc <= 6) {
    pol_t p = {0};
    if (!parse_sst(argv[1], &p.sst) || !parse_sd(argv[2], &p.sd) || !parse_ratio(argv[3], &p.max))
      return usage(o);
    if (argc >= 5 && !parse_ratio(argv[4], &p.min))
      return usage(o);
    if (argc >= 6 && !parse_ratio(argv[5], &p.ded))
      return usage(o);
    if (p.max == 0) {
      outf(o, "FAILURE add-sensor needs a ratio > 0 (use remove-sensor to pool a slice)\n");
      return 64;
    }
    snprintf(what, sizeof(what), "add-sensor sst %u sd 0x%06x ratio %d (min %d ded %d)", p.sst, p.sd, p.max, p.min, p.ded);
    return cmd_policy_n(o, &p, 1, what);
  }
  if (!strcmp(c, "remove-sensor") && argc >= 3 && (argc - 1) % 2 == 0) {
    slice_ctrl_req_data_t req = {0};
    req.msg.type = SLICE_CTRL_SM_V0_DEL;
    del_slice_conf_t *d = &req.msg.u.del_slice;
    d->len_dl = (argc - 1) / 2;
    d->dl = calloc(d->len_dl, sizeof(uint32_t));
    int off = snprintf(what, sizeof(what), "remove-sensor");
    for (uint32_t i = 0; i < d->len_dl; i++) {
      uint8_t sst;
      uint32_t sd;
      if (!parse_sst(argv[1 + 2 * i], &sst) || !parse_sd(argv[2 + 2 * i], &sd)) {
        free_slice_ctrl_msg(&req.msg);
        return usage(o);
      }
      d->dl[i] = SLICE_ID(sst, sd);
      if (off < (int)sizeof(what))
        off += snprintf(what + off, sizeof(what) - off, " %u/0x%06x", sst, sd);
    }
    int rc = send_ctrl(o, &req, what);
    free_slice_ctrl_msg(&req.msg);
    return rc;
  }
  if (!strcmp(c, "assoc") && argc == 4) {
    long rnti;
    uint8_t sst;
    uint32_t sd;
    if (!parse_int(argv[1], 0, 0xffff, &rnti) || !parse_sst(argv[2], &sst) || !parse_sd(argv[3], &sd))
      return usage(o);
    slice_ctrl_req_data_t req = {0};
    req.msg.type = SLICE_CTRL_SM_V0_UE_SLICE_ASSOC;
    ue_slice_conf_t *u = &req.msg.u.ue_slice;
    u->len_ue_slice = 1;
    u->ues = calloc(1, sizeof(ue_slice_assoc_t));
    u->ues[0].rnti = (uint16_t)rnti;
    u->ues[0].dl_id = u->ues[0].ul_id = SLICE_ID(sst, sd);
    snprintf(what, sizeof(what), "assoc rnti 0x%04lx -> 0x%08x", rnti, SLICE_ID(sst, sd));
    int rc = send_ctrl(o, &req, what);
    free_slice_ctrl_msg(&req.msg);
    return rc;
  }
  if (!strcmp(c, "raw-static") && argc == 3) {
    pol_t p = {0};
    if (!parse_sst(argv[1], &p.sst) || !parse_sd(argv[2], &p.sd))
      return usage(o);
    slice_ctrl_req_data_t req;
    fill_add_mod(&req, &p, 1);
    req.msg.u.add_mod_slice.dl.slices[0].params.type = SLICE_ALG_SM_V0_STATIC;
    req.msg.u.add_mod_slice.dl.slices[0].params.u.sta.pos_low = 0;
    req.msg.u.add_mod_slice.dl.slices[0].params.u.sta.pos_high = 10;
    snprintf(what, sizeof(what), "raw-static 0x%08x", SLICE_ID(p.sst, p.sd));
    int rc = send_ctrl(o, &req, what);
    free_slice_ctrl_msg(&req.msg);
    return rc;
  }
  return usage(o);
}

/* split a command line into argv (whitespace separated) */
static int split(char *line, char **argv, int max)
{
  int n = 0;
  for (char *t = strtok(line, " \t\r\n"); t && n < max; t = strtok(NULL, " \t\r\n"))
    argv[n++] = t;
  return n;
}

static pthread_mutex_t ctrl_mtx = PTHREAD_MUTEX_INITIALIZER; /* one control/command at a time */

static void serve_stream(FILE *in, out_t *o)
{
  char line[1024];
  while (fgets(line, sizeof(line), in)) {
    char *argv[40];
    int argc = split(line, argv, 40);
    if (argc == 0)
      continue;
    if (!strcmp(argv[0], "quit") || !strcmp(argv[0], "exit")) {
      outf(o, "OK bye\n");
      break;
    }
    if (!strcmp(argv[0], "help")) {
      usage(o);
      continue;
    }
    pthread_mutex_lock(&ctrl_mtx);
    run_cmd(o, argc, argv);
    pthread_mutex_unlock(&ctrl_mtx);
  }
}

typedef struct {
  int fd;
} conn_t;

static void *conn_thread(void *arg)
{
  conn_t *c = arg;
  FILE *in = fdopen(c->fd, "r");
  FILE *outfp = fdopen(dup(c->fd), "w");
  out_t o = {.f = outfp};
  if (in && outfp)
    serve_stream(in, &o);
  if (in)
    fclose(in);
  if (outfp)
    fclose(outfp);
  free(c);
  return NULL;
}

static int serve_tcp(const char *bind_ip, int port)
{
  int s = socket(AF_INET, SOCK_STREAM, 0);
  int one = 1;
  setsockopt(s, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
  struct sockaddr_in a = {.sin_family = AF_INET, .sin_port = htons(port)};
  inet_pton(AF_INET, bind_ip, &a.sin_addr);
  if (bind(s, (struct sockaddr *)&a, sizeof(a)) < 0 || listen(s, 8) < 0) {
    perror("bind/listen");
    return 1;
  }
  printf("[slice_dyn_xapp] serving on %s:%d\n", bind_ip, port);
  fflush(stdout);
  for (;;) {
    int fd = accept(s, NULL, NULL);
    if (fd < 0) {
      if (errno == EINTR)
        continue;
      perror("accept");
      return 1;
    }
    conn_t *c = malloc(sizeof(*c));
    c->fd = fd;
    pthread_t th;
    pthread_create(&th, NULL, conn_thread, c);
    pthread_detach(th);
  }
}

int main(int argc, char **argv)
{
  signal(SIGPIPE, SIG_IGN);
  const char *conf = "/usr/local/etc/flexric/flexric.conf";
  int ai = 1;
  if (argc > 2 && !strcmp(argv[1], "-c")) {
    conf = argv[2];
    ai = 3;
  }
  out_t o = {.f = stdout};
  if (ai >= argc)
    return usage(&o);

  /* FlexRIC's getopt parser only sees -c <conf> */
  char *fr_argv[] = {argv[0], "-c", (char *)conf, NULL};
  fr_args_t args = init_fr_args(3, fr_argv);
  init_xapp_api(&args);

  if (!select_node(5)) {
    outf(&o, "FAILURE no E2 node with the SLICE SM (id %d) connected to the RIC\n", SM_SLICE_ID);
    _exit(4);
  }
  bool server = !strcmp(argv[ai], "serve") || !strcmp(argv[ai], "repl");
  bool need_ind = server || !strcmp(argv[ai], "show");
  if (need_ind && !subscribe(server ? "1000_ms" : "100_ms")) {
    outf(&o, "FAILURE SLICE subscription failed\n");
    _exit(5);
  }

  int rc = 0;
  if (!strcmp(argv[ai], "serve")) {
    int port = 7000;
    const char *bind_ip = "0.0.0.0";
    for (int i = ai + 1; i + 1 < argc; i += 2) {
      if (!strcmp(argv[i], "--port"))
        port = atoi(argv[i + 1]);
      else if (!strcmp(argv[i], "--bind"))
        bind_ip = argv[i + 1];
    }
    rc = serve_tcp(bind_ip, port);
  } else if (!strcmp(argv[ai], "repl")) {
    serve_stream(stdin, &o);
  } else {
    rc = run_cmd(&o, argc - ai, argv + ai);
  }

  unsubscribe();
  /* stop the xApp; bounded so a dead RIC cannot hang the CLI */
  for (int i = 0; i < 3000 && !try_stop_xapp_api(); i++)
    usleep(1000);
  fflush(stdout);
  _exit(rc);
}
