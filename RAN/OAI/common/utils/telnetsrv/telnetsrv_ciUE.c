/*
 * Licensed to the OpenAirInterface (OAI) Software Alliance under one or more
 * contributor license agreements. See the NOTICE file distributed with
 * this work for additional information regarding copyright ownership.
 * The OpenAirInterface Software Alliance licenses this file to You under
 * the OAI Public License, Version 1.1 (the "License"); you may not use this file
 * except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *      http://www.openairinterface.org/?page_id=698
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 *-------------------------------------------------------------------------------
 * For more information about the OpenAirInterface (OAI) Software Alliance:
 * contact@openairinterface.org
 */

/*! \file telnetsrv_ciUE.c
 * \brief Implementation of telnet CI functions for nrUE
 * \author Guido Casati
 * \date 2024
 * \version 0.1
 * \note This file contains telnet-related functions specific to 5G NR UE (nrUE).
 */

#include <sys/types.h>
#include <stdio.h>
#include <unistd.h>
#include <errno.h>
#include <stdlib.h>
#include <string.h>
#include <stdarg.h>
#include "openair2/LAYER2/NR_MAC_UE/mac_defs.h"
#include "openair2/LAYER2/NR_MAC_UE/mac_proto.h"
#include "openair2/RRC/NR_UE/rrc_proto.h"
#include "openair1/PHY/defs_nr_common.h"
#include "openair1/PHY/defs_nr_UE.h"
#include "openair3/NAS/NR_UE/nr_nas_msg.h"
#include "common/utils/tuntap_if.h"
#include <net/if.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <netinet/in.h>
#include <arpa/inet.h>

#define TELNETSERVERCODE
#include "telnetsrv.h"

#define ERROR_MSG_RET(mSG, aRGS...) do { prnt(mSG, ##aRGS); return 1; } while (0)

extern PHY_VARS_NR_UE ***PHY_vars_UE_g;

/* UE L2 state string */
const char* NR_UE_L2_STATE_STR[] = {
#define UE_STATE(state) #state,
  NR_UE_L2_STATES
#undef UE_STATE
};

static int get_default_ue_id(void)
{
  NR_UE_RRC_INST_t *rrc = get_NR_UE_rrc_inst(0);
  if (!rrc)
    return -1;
  return rrc->ue_id;
}

/**
 * Get the synchronization state of a UE.
 *
 * @param buf    User input buffer containing UE ID
 * @param debug  Debug flag (not used)
 * @param prnt   Function to print output
 * @return       0 on success, error code otherwise
 */
int get_sync_state(char *buf, int debug, telnet_printfunc_t prnt)
{
  int ue_id = -1;
  if (!buf) {
    ERROR_MSG_RET("no UE ID provided to telnet command\n");
  } else {
    ue_id = strtol(buf, NULL, 10);
    if (ue_id < 0)
      ERROR_MSG_RET("UE ID needs to be positive\n");
  }
  /* get sync state */
  int sync_state = nr_ue_get_sync_state(ue_id);
  prnt("UE sync state = %s\n", NR_UE_L2_STATE_STR[sync_state]);
  return 0;
}

/**
 * Force RLF on UE
 */
int force_rlf(char *buf, int debug, telnet_printfunc_t prnt)
{
  NR_UE_RRC_INST_t *rrc = get_NR_UE_rrc_inst(0);
  handle_rlf_detection(rrc);
  return 0;
}

/**
 * Send UE to RRC_IDLE
 */
int force_RRC_IDLE(char *buf, int debug, telnet_printfunc_t prnt)
{
  NR_UE_RRC_INST_t *rrc = get_NR_UE_rrc_inst(0);
  nr_rrc_going_to_IDLE(rrc, OTHER, NULL);
  return 0;
}

/** @brief Trigger RA with Msg3 C-RNTI */
int force_crnti_ra(char *buf, int debug, telnet_printfunc_t prnt)
{
  NR_UE_MAC_INST_t *mac = get_mac_inst(0);
  trigger_MAC_UE_RA(mac, NULL);
  return 0;
}

static int force_deregistration(char *buf, int debug, telnet_printfunc_t prnt)
{
  MessageDef *msg = itti_alloc_new_message(TASK_NAS_NRUE, 0, NAS_DEREGISTRATION_REQ);
  NAS_DEREGISTRATION_REQ(msg).cause = AS_DETACH;
  itti_send_msg_to_task(TASK_NAS_NRUE, 0, msg);
  return 0;
}

extern float get_prs_max_dl_toa(prs_meas_t *prs_meas);
static int get_dl_toa(char *buf, int debug, telnet_printfunc_t prnt)
{
  // TODO multiple antennas, resources, gNBs?
  int gNB_id = 0;
  int rsc_id = 0;
  int ant = 0;

  PHY_VARS_NR_UE *UE = PHY_vars_UE_g[0][0];
  if (!UE || !UE->prs_vars[gNB_id])
    ERROR_MSG_RET("no UE/prs_vars found!\n");
  NR_PRS_RESOURCE_t *prs_res = &UE->prs_vars[gNB_id]->prs_resource[rsc_id];
  if (!prs_res->prs_meas || !prs_res->prs_meas[ant])
    ERROR_MSG_RET("prs_meas not initialized!\n");

  float max = get_prs_max_dl_toa(prs_res->prs_meas[ant]);
  prnt("UE max PRS DL ToA %.3f\n", max);
  return 0;
}

static int add_pdu_session(char *buf, int debug, telnet_printfunc_t prnt)
{
  int ue_id = -1;
  int pdusession_id = -1;

  if (!buf) {
    ERROR_MSG_RET("Missing argument: expected PDUSessionID[,UE_ID]\n");
  }

  // Try parsing values in the form: "PDUSessionID[,UE_ID]"
  int n = sscanf(buf, "%d,%d", &pdusession_id, &ue_id);
  if (n == 1) {
    // Only PDUSessionID provided: use default UE ID
    ue_id = get_default_ue_id();
    if (ue_id < 0)
      ERROR_MSG_RET("No default UE context found\n");
  } else if (n != 2) {
    ERROR_MSG_RET("Invalid format: expected PDUSessionID[,UE_ID]\n");
  }

  if (pdusession_id < 0 || pdusession_id > 255)
    ERROR_MSG_RET("PDUSessionID must be in range [0,255]\n");
  if (ue_id < 0)
    ERROR_MSG_RET("UE_ID must be >= 0\n");

  nr_ue_nas_t *nas = get_ue_nas_info(ue_id);
  if (!nas)
    ERROR_MSG_RET("No NAS context found for UE_ID %d\n", ue_id);

  DevAssert(nas->uicc);
  nssai_t nssai = {nas->uicc->nssai_sst, nas->uicc->nssai_sd};
  pdu_session_config_t c = {pdusession_id, 1 /* = PDU_SESSION_TYPE_IPV4 */, nssai, nas->uicc->dnnStr};
  nas->uicc->pdu_sessions[nas->uicc->n_pdu_sessions++] = c;
  request_pdusession(nas, &c);
  prnt("Triggered PDU session request for UE %d with ID %d\n", ue_id, pdusession_id);
  return 0;
}

/* ---------------------------------------------------------------------------
 * Runtime PDU sessions on an arbitrary S-NSSAI/DNN (oai-slicing dyn extension)
 *
 *   ciUE pdu_open <id> <sst> [<sd>] [<dnn>] [<ue_id>]   (space or comma separated)
 *   ciUE pdu_list [<ue_id>]
 *
 * pdu_open appends a pdu_session_config_t to the UICC session list (so the NAS
 * accept handler, which only accepts IDs it knows, recognises the answer) and
 * sends the 5GSM PDU Session Establishment Request via request_pdusession(),
 * exactly like the sessions from the config file at registration. On accept the
 * NAS creates oaitun_ue<ue+1>p<id> with its own policy-routing table
 * (20000 + 256*ue_id + id). The S-NSSAI must be in the UE's Allowed NSSAI (the
 * UE sends no Requested NSSAI, so with Open5GS that is every subscribed slice with
 * default_indicator); otherwise the AMF rejects / drops the UL NAS transport.
 * ------------------------------------------------------------------------- */
#define PDU_RT_MAX_ARGS 6

static int split_args(char *buf, char *argv[], int max)
{
  int n = 0;
  if (!buf)
    return 0;
  for (char *save = NULL, *tok = strtok_r(buf, " ,\t\r\n", &save); tok && n < max; tok = strtok_r(NULL, " ,\t\r\n", &save))
    argv[n++] = tok;
  return n;
}

static bool parse_long(const char *s, long *v)
{
  char *end = NULL;
  errno = 0;
  *v = strtol(s, &end, 0); /* accepts 0x.. hex */
  return errno == 0 && end != s && *end == '\0';
}

static const char *pdu_type_str(int t)
{
  switch (t) {
    case 1: return "IPv4";
    case 2: return "IPv6";
    case 3: return "IPv4v6";
    case 5: return "Ethernet";
    default: return "?";
  }
}

static void pdu_if_state(int ue_id, const pdu_session_config_t *p, bool is_default, char *ifname, char *ip, size_t iplen)
{
  tuntap_generate_ue_ifname(ifname, p->type == 5 ? IFF_TAP : IFF_TUN, ue_id, is_default ? -1 : p->id);
  snprintf(ip, iplen, "-");
  if (if_nametoindex(ifname) == 0) {
    snprintf(ip, iplen, "(no iface)");
    return;
  }
  int fd = socket(AF_INET, SOCK_DGRAM, 0);
  if (fd < 0)
    return;
  struct ifreq ifr = {0};
  snprintf(ifr.ifr_name, IFNAMSIZ, "%s", ifname);
  if (ioctl(fd, SIOCGIFADDR, &ifr) == 0)
    inet_ntop(AF_INET, &((struct sockaddr_in *)&ifr.ifr_addr)->sin_addr, ip, iplen);
  close(fd);
}

static int pdu_open(char *buf, int debug, telnet_printfunc_t prnt)
{
  char *argv[PDU_RT_MAX_ARGS];
  int argc = split_args(buf, argv, PDU_RT_MAX_ARGS);
  if (argc < 2)
    ERROR_MSG_RET("usage: pdu_open <id 1..15> <sst> [<sd|0xffffff>] [<dnn>] [<ue_id>]\n");
  long id, sst, sd = 0xffffff, ue = -1;
  if (!parse_long(argv[0], &id) || id < 1 || id > 15)
    ERROR_MSG_RET("PDU session id must be 1..15 (TS 24.007 11.2.3.1b)\n");
  if (!parse_long(argv[1], &sst) || sst < 0 || sst > 255)
    ERROR_MSG_RET("SST must be 0..255\n");
  if (argc > 2 && (!parse_long(argv[2], &sd) || sd < 0 || sd > 0xffffff))
    ERROR_MSG_RET("SD must be 0..0xffffff (0xffffff = no SD)\n");
  const char *dnn = argc > 3 ? argv[3] : NULL;
  if (argc > 4 && (!parse_long(argv[4], &ue) || ue < 0))
    ERROR_MSG_RET("bad UE id\n");
  if (ue < 0)
    ue = get_default_ue_id();
  if (ue < 0)
    ERROR_MSG_RET("No default UE context found\n");

  nr_ue_nas_t *nas = get_ue_nas_info(ue);
  if (!nas || !nas->uicc)
    ERROR_MSG_RET("No NAS context for UE %ld\n", ue);
  if (nas->fiveGMM_state != FGS_REGISTERED || !nas->security_container)
    ERROR_MSG_RET("UE %ld not 5GMM-REGISTERED (state %d): register first\n", ue, nas->fiveGMM_state);
  if (nas->fiveGMM_mode != FGS_CONNECTED)
    prnt("warning: UE %ld 5GMM mode is not CONNECTED (%d); the request may be lost\n", ue, nas->fiveGMM_mode);

  uicc_t *u = nas->uicc;
  for (int i = 0; i < u->n_pdu_sessions; i++) {
    const pdu_session_config_t *p = &u->pdu_sessions[i];
    if (p->id != id)
      continue;
    char ifn[IFNAMSIZ], ip[INET_ADDRSTRLEN + 16];
    pdu_if_state(ue, p, i == 0, ifn, ip, sizeof(ip));
    if (if_nametoindex(ifn) != 0)
      ERROR_MSG_RET("PDU session %ld already up on %s (%s)\n", id, ifn, ip);
    if (p->nssai.sst != sst || p->nssai.sd != sd)
      ERROR_MSG_RET("PDU session id %ld already configured with NSSAI %d.%06x; pick another id\n", id, p->nssai.sst, p->nssai.sd);
    /* same id + NSSAI but no interface: previous attempt failed/rejected -> retry */
    prnt("retrying PDU session %ld (configured, no interface yet)\n", id);
    request_pdusession(nas, p);
    return 0;
  }
  if (u->n_pdu_sessions >= (int)sizeofArray(u->pdu_sessions))
    ERROR_MSG_RET("PDU session table full\n");
  if (!dnn) {
    /* default: DNN of a configured session on the same NSSAI, else uicc.dnn */
    for (int i = 0; i < u->n_pdu_sessions && !dnn; i++)
      if (u->pdu_sessions[i].nssai.sst == sst && u->pdu_sessions[i].nssai.sd == sd)
        dnn = u->pdu_sessions[i].dnn;
    if (!dnn)
      dnn = u->dnnStr;
  }
  if (!dnn || !*dnn || strlen(dnn) > 99)
    ERROR_MSG_RET("no/invalid DNN; pass one explicitly\n");

  pdu_session_config_t c = {.id = id, .type = 1 /* PDU_SESSION_TYPE_IPV4 */, .nssai = {.sst = sst, .sd = sd}, .dnn = strdup(dnn)};
  /* publish the entry before the counter: the NAS thread scans [0, n) in
   * handle_pdu_session_accept() */
  u->pdu_sessions[u->n_pdu_sessions] = c;
  __atomic_add_fetch(&u->n_pdu_sessions, 1, __ATOMIC_RELEASE);
  request_pdusession(nas, &c);
  char ifn[IFNAMSIZ];
  tuntap_generate_ue_ifname(ifn, IFF_TUN, ue, u->n_pdu_sessions == 1 ? -1 : id);
  prnt("PDU session establishment requested: UE %ld id %ld NSSAI sst=%ld sd=0x%06lx DNN %s -> expect %s\n", ue, id, sst, sd, dnn, ifn);
  return 0;
}

static int pdu_list(char *buf, int debug, telnet_printfunc_t prnt)
{
  long ue = -1;
  char *argv[PDU_RT_MAX_ARGS];
  int argc = split_args(buf, argv, PDU_RT_MAX_ARGS);
  if (argc > 0 && (!parse_long(argv[0], &ue) || ue < 0))
    ERROR_MSG_RET("usage: pdu_list [ue_id]\n");
  if (ue < 0)
    ue = get_default_ue_id();
  nr_ue_nas_t *nas = ue >= 0 ? get_ue_nas_info(ue) : NULL;
  if (!nas || !nas->uicc)
    ERROR_MSG_RET("No NAS context for UE %ld\n", ue);
  prnt("UE %ld 5GMM state %d mode %d, %d PDU session(s) configured\n", ue, nas->fiveGMM_state, nas->fiveGMM_mode, nas->uicc->n_pdu_sessions);
  prnt("%-4s %-7s %-4s %-8s %-10s %-16s %s\n", "id", "type", "sst", "sd", "dnn", "iface", "ipv4");
  for (int i = 0; i < nas->uicc->n_pdu_sessions; i++) {
    const pdu_session_config_t *p = &nas->uicc->pdu_sessions[i];
    char ifn[IFNAMSIZ], ip[INET_ADDRSTRLEN + 16];
    pdu_if_state(ue, p, i == 0, ifn, ip, sizeof(ip));
    prnt("%-4d %-7s %-4d %06x   %-10s %-16s %s\n", p->id, pdu_type_str(p->type), p->nssai.sst, p->nssai.sd, p->dnn ? p->dnn : "-", ifn, ip);
  }
  return 0;
}

/* Telnet shell command definitions */
static telnetshell_cmddef_t cicmds[] = {
  {"sync_state", "[UE_ID(int,opt)]", get_sync_state},
  {"force_rlf", "", force_rlf},
  {"force_RRC_IDLE", "", force_RRC_IDLE},
  {"force_crnti_ra", "", force_crnti_ra},
  {"deregistration", "", force_deregistration},
  {"get_max_dl_toa", "[ant]", get_dl_toa},
  {"add_pdu_session", "[PDUSessionID(int)],[UE_ID(int,opt)]", add_pdu_session},
  {"pdu_open", "<id> <sst> [sd] [dnn] [ue_id]", pdu_open},
  {"pdu_list", "[ue_id]", pdu_list},
  {"", "", NULL},
};

/* Telnet shell variable definitions (if needed) */
static telnetshell_vardef_t civars[] = {
  {"", 0, 0, NULL}
};

/* Add CI UE commands */
void add_ciUE_cmds(void) {
  add_telnetcmd("ciUE", civars, cicmds);
}

