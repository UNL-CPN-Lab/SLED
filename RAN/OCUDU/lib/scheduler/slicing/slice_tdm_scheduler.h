// SPDX-FileCopyrightText: Copyright (C) 2021-2026 Software Radio Systems Limited
// SPDX-License-Identifier: BSD-3-Clause-Open-MPI
// Portions of this file may implement 3GPP specifications, which may be subject to additional licensing requirements.

#pragma once

#include "../config/cell_configuration.h"
#include "../ue_context/ue_repository.h"
#include "ran_slice_id.h"
#include "slice_tdm.h"
#include "slice_ue_repository.h"
#include "ocudu/adt/static_vector.h"
#include "ocudu/ocudulog/ocudulog.h"
#include "ocudu/ran/slot_point.h"
#include <array>
#include <vector>

namespace ocudu {

/// \brief Credit-TDM network slicing of a cell.
///
/// In this mode the RAN slices share time instead of bandwidth: in each slot one slice owns the whole carrier, in
/// proportion to the slice weights. The class decides whether a UE may start a new transmission for a given RAN slice
/// in a given slot, and sends the slice hint MAC CEs that let a UE derive the owner of every UL slot by itself.
///
/// Only the configured RAN slices take part (the SRB slice and the default DRB slice are never gated). A UE belongs to
/// the slices that hold at least one of its logical channels.
/// - A UE with two or more slices (one UE, several slices): in each DL slot one slice owns the slot, chosen by a credit
///   round robin among the slices of the UE that have pending DL data; each UL slot is owned by the slice returned by
///   \c slice_tdm::slot_owner_index over the slices of the UE, ordered by slice identifier.
/// - A UE with one slice (several UEs, one slice each): a new transmission is allowed only in the slots that its slice
///   owns in a cell-wide map over the distinct slices held by single-slice UEs (it has no effect while there are fewer
///   than two such slices). The UL map ranks UL-capable slots, the DL map ranks DL-capable slots.
/// HARQ retransmissions are never gated.
class slice_tdm_scheduler
{
public:
  /// A configured RAN slice that takes part in the credit-TDM mode.
  struct slice_context {
    ran_slice_id_t             id;
    uint8_t                    weight;
    const slice_ue_repository* ues;
  };

  slice_tdm_scheduler(const cell_configuration& cell_cfg_, ue_repository& ues_, std::vector<slice_context> slices_);

  /// Called at the start of each slot, before the slice candidates are generated.
  void slot_indication(slot_point slot_tx);

  /// Signals that the UE-to-slice membership changed (UE added, reconfigured, removed or configuration applied).
  void handle_ue_slices_changed() { membership_dirty = true; }

  /// \brief Whether the UE of a slice may start a new PDSCH in the given slot.
  /// \remark The slice owner of a UE with several slices is decided once per UE and slot.
  bool dl_newtx_allowed(const slice_ue& u, slot_point pdsch_slot);

  /// Whether the UE of a slice may start a new PUSCH in the given slot.
  bool ul_newtx_allowed(const slice_ue& u, slot_point pusch_slot) const;

  /// \brief Slice identifier carried by the slice hint CE: 1 for the first configured slice, 2 for the next one, and
  /// so on. The slices of a UE are ordered by this value.
  static uint8_t to_hint_slice_id(ran_slice_id_t id) { return static_cast<uint8_t>(id.value() - DEFAULT_DRB_RAN_SLICE_ID.value()); }

  /// Whether a RAN slice takes part in the credit-TDM mode.
  static bool is_tdm_slice(ran_slice_id_t id) { return id > DEFAULT_DRB_RAN_SLICE_ID; }

  /// Number of configured slices held by the UE. Used for logging and testing.
  unsigned nof_ue_slices(du_ue_index_t ue_index) const { return ue_states[static_cast<unsigned>(ue_index)].slices.size(); }

  /// Number of distinct slices that are held by single-slice UEs. Used for logging and testing.
  unsigned nof_single_slice_map_entries() const { return ns_slices.size(); }

private:
  struct slice_entry {
    ran_slice_id_t id;
    uint8_t        weight;
  };

  /// Credit-TDM context of a UE.
  struct ue_state {
    /// Slices of the UE, ordered by slice identifier.
    static_vector<slice_entry, slice_tdm::max_nof_slices> slices;
    /// Weights of the slices of the UE, in the same order.
    std::array<uint8_t, slice_tdm::max_nof_slices> weights{};
    /// DL credits of the slices of the UE, in the same order.
    std::array<int64_t, slice_tdm::max_nof_slices> dl_credits{};
    /// Slot for which \c dl_owner was decided.
    slot_point dl_owner_slot;
    /// Slice that owns the DL slot \c dl_owner_slot, or -1 if no slice of the UE has DL data.
    int dl_owner_idx = -1;
    /// Slot at which the slice hints are due. Invalid means due now.
    slot_point next_hint_slot;
  };

  void rebuild_membership();
  void send_hints(du_ue_index_t ue_index, const ue_state& st);
  int  ss_dl_owner(du_ue_index_t ue_index, ue_state& st, slot_point pdsch_slot);

  const cell_configuration& cell_cfg;
  ue_repository&            ues;
  ocudulog::basic_logger&   logger;

  const std::vector<slice_context>        slices;
  const std::vector<uint8_t>              dl_capable_slots;
  const std::vector<uint8_t>              ul_capable_slots;
  const bool                              ul_work_conserving;
  const bool                              dl_fixed_credit_debit;
  const unsigned                          hint_period_slots;

  bool membership_dirty = true;

  /// State of the UEs that hold at least one configured slice, indexed by DU UE index.
  std::vector<ue_state>         ue_states;
  std::vector<du_ue_index_t>    tracked_ues;

  /// Cell-wide map of the distinct slices held by single-slice UEs, ordered by slice identifier.
  static_vector<slice_entry, slice_tdm::max_nof_slices>      ns_slices;
  std::array<uint8_t, slice_tdm::max_nof_slices>             ns_weights{};
};

} // namespace ocudu
