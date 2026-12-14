/*
 * Telnet "slice" command module (libtelnetsrv_slice.so) for the gNB:
 * runtime slice policy control. Thin wrapper over the transport-agnostic API
 * in openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_slice_ctrl.h.
 *
 * Load with:  --telnetsrv --telnetsrv.shrmod slice   (port 9090 by default)
 *
 *   slice show
 *   slice ues                                           (UE -> slice per data DRB)
 *   slice ratio <sst> <sd|none> <min> <ded> <max>     (max 0 parks the slice)
 *   slice policy <sst>:<sd|none>:<min>:<ded>:<max> ... (several slices, atomic)
 *   slice activate <sst> <sd|none> <max> [<min> <ded>]
 *   slice deactivate <sst> <sd|none>
 *   slice nsratio <sst> <ratio|-1>                      (INTER_UE_SLICE_SCHED level 1)
 *
 * ("set"/"get" are reserved by the telnet server for variables, hence "ratio".)
 * Every command prints "OK" or "FAILURE: <reason>".
 */
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>

#define TELNETSERVERCODE
#include "telnetsrv.h"
#include "openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_slice_ctrl.h"

#define SLICE_MOD_ID 0
#define FAIL(fmt, args...)            \
  do {                                \
    prnt("FAILURE: " fmt "\n", ##args); \
    return 1;                         \
  } while (0)

static int parse_long(const char *tok, long lo, long hi, long *out)
{
  if (!tok)
    return -1;
  char *end = NULL;
  errno = 0;
  long v = strtol(tok, &end, 0);
  if (errno || end == tok || *end != '\0' || v < lo || v > hi)
    return -1;
  *out = v;
  return 0;
}

static int parse_sd(const char *tok, uint32_t *sd)
{
  if (!tok)
    return -1;
  if (!strcasecmp(tok, "none") || !strcmp(tok, "-")) {
    *sd = NR_SLICE_CTRL_SD_NONE;
    return 0;
  }
  long v;
  if (parse_long(tok, 0, 0xffffff, &v))
    return -1;
  *sd = (uint32_t)v;
  return 0;
}

/* split buf into at most n whitespace-separated tokens; returns count, -1 if too many */
static int tokenize(char *buf, char **tok, int n)
{
  int c = 0;
  char *save = NULL;
  for (char *t = buf ? strtok_r(buf, " \t", &save) : NULL; t; t = strtok_r(NULL, " \t", &save)) {
    if (c == n)
      return -1;
    tok[c++] = t;
  }
  return c;
}

static int report(int rc, telnet_printfunc_t prnt)
{
  if (rc != NR_SLICE_CTRL_OK)
    FAIL("%s (%d)", nr_slice_ctrl_strerror(rc), rc);
  prnt("OK (applied at the next slot)\n");
  return 0;
}

static int slice_show(char *buf, int debug, telnet_printfunc_t prnt)
{
  nr_slice_ctrl_table_t t;
  const int rc = nr_slice_ctrl_get(SLICE_MOD_ID, &t);
  if (rc != NR_SLICE_CTRL_OK)
    FAIL("%s", nr_slice_ctrl_strerror(rc));
  prnt("applied_seq %u pending_seq %u%s ns_policy %d\n",
       t.applied_seq,
       t.pending_seq,
       t.applied_seq != t.pending_seq ? " (PENDING)" : "",
       t.ns_policy);
  prnt("sid sst       sd min ded max state    ns   dl_bytes      dl_prbs     ul_bytes      ul_prbs\n");
  for (int i = 0; i < t.num_slices; i++) {
    const nr_slice_ctrl_entry_t *e = &t.slice[i];
    char sd[16];
    if (i == 0)
      snprintf(sd, sizeof(sd), "default");
    else if (e->policy.sd == NR_SLICE_CTRL_SD_NONE)
      snprintf(sd, sizeof(sd), "none");
    else
      snprintf(sd, sizeof(sd), "0x%06x", e->policy.sd);
    prnt("%3d %3d %8s %3d %3d %3d %-8s %3d %12llu %12llu %12llu %12llu\n",
         e->sid,
         e->policy.sst,
         sd,
         e->policy.min_ratio,
         e->policy.dedicated_ratio,
         e->policy.max_ratio,
         e->active ? "active" : "pooled",
         e->ns_ratio,
         (unsigned long long)e->dl_bytes,
         (unsigned long long)e->dl_prbs,
         (unsigned long long)e->ul_bytes,
         (unsigned long long)e->ul_prbs);
  }
  prnt("OK\n");
  return 0;
}

static int slice_ues(char *buf, int debug, telnet_printfunc_t prnt)
{
  nr_slice_ctrl_ue_t ues[16];
  const int n = nr_slice_ctrl_get_ues(SLICE_MOD_ID, ues, 16);
  if (n < 0)
    FAIL("%s", nr_slice_ctrl_strerror(n));
  for (int i = 0; i < n; i++) {
    prnt("rnti 0x%04x:", ues[i].rnti);
    for (int d = 0; d < ues[i].num_drb; d++)
      prnt(" lcid %d->sid %d (sst %d sd 0x%06x)", ues[i].drb[d].lcid, ues[i].drb[d].sid, ues[i].drb[d].sst, ues[i].drb[d].sd);
    prnt("\n");
  }
  prnt("OK\n");
  return 0;
}

static int slice_ratio(char *buf, int debug, telnet_printfunc_t prnt)
{
  char *tok[5];
  long sst, mn, ded, mx;
  uint32_t sd;
  if (tokenize(buf, tok, 5) != 5)
    FAIL("usage: slice ratio <sst> <sd|none> <min> <ded> <max>");
  if (parse_long(tok[0], 0, 255, &sst) || parse_sd(tok[1], &sd) || parse_long(tok[2], -1000, 1000, &mn)
      || parse_long(tok[3], -1000, 1000, &ded) || parse_long(tok[4], -1000, 1000, &mx))
    FAIL("bad number; usage: slice ratio <sst> <sd|none> <min> <ded> <max>");
  return report(nr_slice_ctrl_set_ratio(SLICE_MOD_ID, sst, sd, mn, ded, mx), prnt);
}

static int slice_policy(char *buf, int debug, telnet_printfunc_t prnt)
{
  char *tok[NR_SLICE_CTRL_MAX_SLICES];
  nr_slice_ctrl_policy_t p[NR_SLICE_CTRL_MAX_SLICES];
  const int n = tokenize(buf, tok, NR_SLICE_CTRL_MAX_SLICES - 1);
  if (n <= 0)
    FAIL("usage: slice policy <sst>:<sd|none>:<min>:<ded>:<max> ... (max %d entries)", NR_SLICE_CTRL_MAX_SLICES - 1);
  for (int i = 0; i < n; i++) {
    char *f[5], *save = NULL;
    int k = 0;
    for (char *t = strtok_r(tok[i], ":", &save); t && k < 5; t = strtok_r(NULL, ":", &save))
      f[k++] = t;
    long sst, mn, ded, mx;
    uint32_t sd;
    if (k != 5 || strtok_r(NULL, ":", &save) || parse_long(f[0], 0, 255, &sst) || parse_sd(f[1], &sd)
        || parse_long(f[2], -1000, 1000, &mn) || parse_long(f[3], -1000, 1000, &ded) || parse_long(f[4], -1000, 1000, &mx))
      FAIL("bad entry %d; usage: slice policy <sst>:<sd|none>:<min>:<ded>:<max> ...", i + 1);
    if (mn < 0 || mn > 100 || ded < 0 || ded > 100 || mx < 0 || mx > 100)
      return report(NR_SLICE_CTRL_ERANGE, prnt);
    p[i] = (nr_slice_ctrl_policy_t){.sst = sst, .sd = sd, .min_ratio = mn, .dedicated_ratio = ded, .max_ratio = mx};
  }
  return report(nr_slice_ctrl_set_policy(SLICE_MOD_ID, p, n), prnt);
}

static int slice_activate(char *buf, int debug, telnet_printfunc_t prnt)
{
  char *tok[5];
  long sst, mn = 0, ded = 0, mx;
  uint32_t sd;
  const int n = tokenize(buf, tok, 5);
  if (n != 3 && n != 5)
    FAIL("usage: slice activate <sst> <sd|none> <max> [<min> <ded>]");
  if (parse_long(tok[0], 0, 255, &sst) || parse_sd(tok[1], &sd) || parse_long(tok[2], -1000, 1000, &mx)
      || (n == 5 && (parse_long(tok[3], -1000, 1000, &mn) || parse_long(tok[4], -1000, 1000, &ded))))
    FAIL("bad number; usage: slice activate <sst> <sd|none> <max> [<min> <ded>]");
  return report(nr_slice_ctrl_activate(SLICE_MOD_ID, sst, sd, mn, ded, mx), prnt);
}

static int slice_deactivate(char *buf, int debug, telnet_printfunc_t prnt)
{
  char *tok[2];
  long sst;
  uint32_t sd;
  if (tokenize(buf, tok, 2) != 2 || parse_long(tok[0], 0, 255, &sst) || parse_sd(tok[1], &sd))
    FAIL("usage: slice deactivate <sst> <sd|none>");
  return report(nr_slice_ctrl_deactivate(SLICE_MOD_ID, sst, sd), prnt);
}

static int slice_nsratio(char *buf, int debug, telnet_printfunc_t prnt)
{
  char *tok[2];
  long sst, r;
  if (tokenize(buf, tok, 2) != 2 || parse_long(tok[0], 0, 255, &sst) || parse_long(tok[1], -1000, 1000, &r))
    FAIL("usage: slice nsratio <sst> <ratio 0..100 | -1>");
  return report(nr_slice_ctrl_set_ns_ratio(SLICE_MOD_ID, sst, r), prnt);
}

static telnetshell_cmddef_t slice_cmds[] = {
    {"show", "", slice_show},
    {"ues", "", slice_ues},
    {"ratio", "<sst> <sd|none> <min> <ded> <max>", slice_ratio},
    {"policy", "<sst>:<sd|none>:<min>:<ded>:<max> ...", slice_policy},
    {"activate", "<sst> <sd|none> <max> [<min> <ded>]", slice_activate},
    {"deactivate", "<sst> <sd|none>", slice_deactivate},
    {"nsratio", "<sst> <ratio|-1>", slice_nsratio},
    {"", "", NULL},
};

static telnetshell_vardef_t slice_vars[] = {{"", 0, 0, NULL}};

void add_slice_cmds(void)
{
  add_telnetcmd("slice", slice_vars, slice_cmds);
}
