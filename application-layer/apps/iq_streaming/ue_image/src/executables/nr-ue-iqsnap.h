#ifndef NR_UE_IQSNAP_H
#define NR_UE_IQSNAP_H
#include <stdbool.h>
#include <stdint.h>
#include <time.h>
struct PHY_VARS_NR_UE_s; /* defs_nr_UE.h:363 */
typedef struct {
  int64_t abs_slot;               /* absolute_slot (nr-ue.c:759/:913), re-based on resync */
  int64_t rx_timestamp;           /* nr-ue.c:966-967, ticks since firstTS */
  const struct timespec *now;     /* nr-ue.c:971, CLOCK_REALTIME after the read */
  void *const *rxp;               /* nr-ue.c:724/:946 */
  int32_t hfn, frame, slot;       /* curMsg.proc.hfn_rx / frame_rx / nr_slot_rx (RX slot, NOT :1055) */
  int32_t rx_slot_type;           /* curMsg.proc.rx_slot_type; DL placeholder until config (:939-941) */
  int32_t first_sym_samp;         /* :944 */
  int32_t read_block_size;        /* :965 */
  int32_t iq_shift;               /* :948-956, nonzero only on the last slot */
  int32_t first_after_sync;       /* !wait_for_prev_slot (:1058) */
} iqsnap_slot_in_t;
extern bool iqsnap_enabled;       /* set on main before :457; cleared only by the guard, the identity check or iqsnap_close */
void iqsnap_init(struct PHY_VARS_NR_UE_s *ue);
void iqsnap_on_slot(struct PHY_VARS_NR_UE_s *ue, const iqsnap_slot_in_t *in);
void iqsnap_mark_exit(int assert_exit);
void iqsnap_close(void);
#endif
