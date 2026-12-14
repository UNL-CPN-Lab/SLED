// SPDX-FileCopyrightText: Copyright (C) 2021-2026 Software Radio Systems Limited
// SPDX-License-Identifier: BSD-3-Clause-Open-MPI
// Portions of this file may implement 3GPP specifications, which may be subject to additional licensing requirements.

#pragma once

#include "ocudu/adt/span.h"
#include "ocudu/ran/subcarrier_spacing.h"
#include "ocudu/ran/tdd/tdd_ul_dl_config.h"
#include <cstdint>
#include <optional>
#include <vector>

namespace ocudu {
namespace slice_tdm {

/// \file
/// Helpers of the credit-TDM network slicing mode.
///
/// In this mode time is shared between RAN slices: in every slot exactly one slice owns the carrier, in proportion to
/// per-slice weights. The slot-to-slice mapping is a pure function of the system frame number, the slot index, the
/// TDD pattern and the weights, so a UE that runs the same function over the weights announced by the network (see the
/// slice hint MAC CE) agrees with the scheduler on the owner of every uplink slot without any per-slot signalling.

/// Maximum number of slices that take part in one slot ownership map.
constexpr unsigned max_nof_slices = 8;

/// Greatest common divisor. Returns 1 when the result would be 0, as in the reference implementation.
unsigned gcd(unsigned a, unsigned b);

/// Clamps a policy ratio to the range of a slice weight, {1,...,255}.
uint8_t to_weight(unsigned ratio);

/// \brief Index of the slice that owns a slot.
///
/// The slots of one radio frame for which \c capable_slots is set (the slots with at least one UL symbol for the
/// uplink, or at least one DL symbol for the downlink) are ranked inside the frame, which keeps the shares fair for any
/// TDD pattern (a plain slot%N skews when the capable slots sit at fixed indices). The weights are divided by their
/// greatest common divisor, so that bursts stay short (60/30/10 becomes 6/3/1), and each slice owns that many
/// consecutive turns of the capable slots, in the order of \c weights, in a cycle that advances by the number of
/// capable slots per frame at every frame: position = (sfn * nof_capable_slots + rank) % sum(reduced weights).
///
/// \param[in] sfn System frame number of the slot.
/// \param[in] slot_index Index of the slot in the radio frame.
/// \param[in] capable_slots One entry per slot of a radio frame, non-zero if the slot can carry the direction.
/// \param[in] weights Weights of the slices, ordered by slice identifier. Zero is read as 1.
/// \return Index into \c weights, or -1 if the slot is not capable, \c weights is empty or the table is empty.
/// \remark This is a bit-exact port of the reference implementation that the UE also runs. Only the first
/// \c max_nof_slices weights are considered.
int slot_owner_index(unsigned sfn, unsigned slot_index, span<const uint8_t> capable_slots, span<const uint8_t> weights);

/// \brief Builds the table of slots of a radio frame that have at least one DL or UL symbol.
/// \param[in] tdd_cfg TDD pattern of the cell. Empty for an FDD cell, where every slot is capable.
/// \param[in] cell_scs Subcarrier spacing of the cell, which defines the number of slots per frame.
/// \param[in] uplink Whether the table is for the uplink (UL symbols) or for the downlink (DL symbols).
std::vector<uint8_t>
make_frame_slot_table(const std::optional<tdd_ul_dl_config_common>& tdd_cfg, subcarrier_spacing cell_scs, bool uplink);

} // namespace slice_tdm
} // namespace ocudu
