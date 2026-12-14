/* UL TDM slicing (v8.8.0-dyn): per-grant "UL grant slice tag" MAC CE.
 *
 * The gNB UL slice selector (credit-based weighted TDM, same algorithm as the
 * DL TDM selector) decides per new-tx PUSCH which slice owns it. The UE cannot
 * derive that decision, so the gNB tags every new-tx UL grant with a DL-SCH
 * MAC CE sent in the PDSCH of the DCI's slot (and resent in the next PDSCHs
 * while the PUSCH is still >= NR_UL_TAG_MIN_LEAD slots ahead).
 *
 * CE (fixed size, LCID 0x2D, several per MAC PDU allowed):
 *   SID      slice id (MAC sid, 1..8)
 *   LCID     owner data LCID (4..32)
 *   KEY_HI   \ PUSCH absolute slot (frame * slots_per_frame + slot),
 *   KEY_LO   /  big endian, < 1024 * slots_per_frame
 *   EPOCH    applied slice policy sequence & 0xff
 *
 * Header-only on purpose (only the files that use it include it). */
#ifndef NR_UL_SLICE_TAG_H
#define NR_UL_SLICE_TAG_H

#include <stdint.h>

#define DL_SCH_LCID_UL_GRANT_SLICE_TAG 0x2D // Custom: reserved DL-SCH LCID 45

typedef struct {
  uint8_t SID;
  uint8_t LCID;
  uint8_t KEY_HI;
  uint8_t KEY_LO;
  uint8_t EPOCH;
} __attribute__((__packed__)) NR_MAC_CE_UL_GRANT_SLICE_TAG;

/* a tag is (re)sent only while its PUSCH is at least this many slots after
 * the PDSCH carrying it: the UE builds the PUSCH TB at RX slot m-3
 * (NR_UE_CAPABILITY_SLOT_RX_TO_TX), plus one slot for PDSCH decoding */
#define NR_UL_TAG_MIN_LEAD 4
/* a tag further ahead than this is rejected by the UE (sanity check) */
#define NR_UL_TAG_MAX_LEAD 63

static inline int nr_ul_tag_key(int frame, int slot, int slots_per_frame)
{
  return (frame % 1024) * slots_per_frame + slot;
}

/* slots from `now` to `key` modulo the 1024-frame wrap, in [0, period) */
static inline int nr_ul_tag_lead(int key, int now, int slots_per_frame)
{
  const int period = 1024 * slots_per_frame;
  int d = (key - now) % period;
  return d < 0 ? d + period : d;
}

#endif
