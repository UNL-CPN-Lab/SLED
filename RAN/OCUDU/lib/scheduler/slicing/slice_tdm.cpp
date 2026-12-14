// SPDX-FileCopyrightText: Copyright (C) 2021-2026 Software Radio Systems Limited
// SPDX-License-Identifier: BSD-3-Clause-Open-MPI
// Portions of this file may implement 3GPP specifications, which may be subject to additional licensing requirements.

#include "slice_tdm.h"
#include <algorithm>

using namespace ocudu;

unsigned slice_tdm::gcd(unsigned a, unsigned b)
{
  while (b != 0) {
    const unsigned t = a % b;
    a                = b;
    b                = t;
  }
  return a > 0 ? a : 1;
}

uint8_t slice_tdm::to_weight(unsigned ratio)
{
  return static_cast<uint8_t>(ratio < 1 ? 1 : (ratio > 255 ? 255 : ratio));
}

int slice_tdm::slot_owner_index(unsigned           sfn,
                                unsigned           slot_index,
                                span<const uint8_t> capable_slots,
                                span<const uint8_t> weights)
{
  const unsigned num = weights.size();
  if (num < 1 or capable_slots.empty()) {
    return -1;
  }

  // Rank of the slot among the capable slots of the frame.
  int      rank = -1;
  unsigned k    = 0;
  for (unsigned s = 0, e = capable_slots.size(); s != e; ++s) {
    if (capable_slots[s] == 0) {
      continue;
    }
    if (s == slot_index) {
      rank = static_cast<int>(k);
    }
    ++k;
  }
  if (rank < 0 or k == 0) {
    return -1;
  }

  // Weights reduced by their greatest common divisor.
  const unsigned used = std::min(num, max_nof_slices);
  unsigned       w[max_nof_slices];
  unsigned       g = 0;
  for (unsigned i = 0; i != used; ++i) {
    w[i] = weights[i] > 0 ? weights[i] : 1U;
    g    = gcd(g > 0 ? g : w[i], w[i]);
  }
  unsigned sumw = 0;
  for (unsigned i = 0; i != used; ++i) {
    w[i] /= g;
    sumw += w[i];
  }
  if (sumw == 0) {
    return -1;
  }

  // Position inside the cycle of reduced weights. The arithmetic is done on 32-bit unsigned integers, as in the
  // reference implementation, so that the wrap of the SFN is reproduced as well.
  const uint32_t pos = (static_cast<uint32_t>(sfn) * static_cast<uint32_t>(k) + static_cast<uint32_t>(rank)) %
                       static_cast<uint32_t>(sumw);
  int cum = 0;
  for (unsigned i = 0; i != used; ++i) {
    cum += static_cast<int>(w[i]);
    if (static_cast<int>(pos) < cum) {
      return static_cast<int>(i);
    }
  }
  return static_cast<int>(num) - 1;
}

std::vector<uint8_t> slice_tdm::make_frame_slot_table(const std::optional<tdd_ul_dl_config_common>& tdd_cfg,
                                                      subcarrier_spacing                           cell_scs,
                                                      bool                                         uplink)
{
  const unsigned       cell_mu  = to_numerology_value(cell_scs);
  const unsigned       nof_slots = 10U << cell_mu;
  std::vector<uint8_t> table(nof_slots, 1);
  if (not tdd_cfg.has_value()) {
    // FDD: every slot carries both directions.
    return table;
  }

  const unsigned ref_mu = to_numerology_value(tdd_cfg->ref_scs);
  for (unsigned s = 0; s != nof_slots; ++s) {
    // Slot index in the numerology of the TDD pattern.
    const unsigned ref_idx = cell_mu >= ref_mu ? (s >> (cell_mu - ref_mu)) : (s << (ref_mu - cell_mu));
    table[s] = uplink ? has_active_tdd_ul_symbols(*tdd_cfg, ref_idx) : has_active_tdd_dl_symbols(*tdd_cfg, ref_idx);
  }
  return table;
}
