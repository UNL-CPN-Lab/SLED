// SPDX-FileCopyrightText: Copyright (C) 2021-2026 Software Radio Systems Limited
// SPDX-License-Identifier: BSD-3-Clause-Open-MPI
// Portions of this file may implement 3GPP specifications, which may be subject to additional licensing requirements.

#include "slice_tdm_scheduler.h"
#include "ocudu/ocudulog/ocudulog.h"
#include <algorithm>
#include <limits>

using namespace ocudu;

/// LCID value of the slice hint CE that tells the UE that the slice has no data bearer.
static constexpr uint8_t NO_TARGET_LCID = 0xFF;

slice_tdm_scheduler::slice_tdm_scheduler(const cell_configuration& cell_cfg_,
                                         ue_repository&            ues_,
                                         std::vector<slice_context> slices_) :
  cell_cfg(cell_cfg_),
  ues(ues_),
  logger(ocudulog::fetch_basic_logger("SCHED")),
  slices(std::move(slices_)),
  dl_capable_slots(slice_tdm::make_frame_slot_table(cell_cfg_.params.tdd_cfg, cell_cfg_.scs_common(), false)),
  ul_capable_slots(slice_tdm::make_frame_slot_table(cell_cfg_.params.tdd_cfg, cell_cfg_.scs_common(), true)),
  ul_work_conserving(cell_cfg_.expert_cfg.ue.slice_tdm.ul_work_conserving),
  dl_fixed_credit_debit(cell_cfg_.expert_cfg.ue.slice_tdm.dl_fixed_credit_debit),
  hint_period_slots(std::max<unsigned>(
      1U,
      static_cast<unsigned>(cell_cfg_.expert_cfg.ue.slice_tdm.hint_period.count()) *
          get_nof_slots_per_subframe(cell_cfg_.scs_common()))),
  ue_states(MAX_NOF_DU_UES)
{
  ocudu_assert(std::is_sorted(slices.begin(),
                              slices.end(),
                              [](const slice_context& a, const slice_context& b) { return a.id < b.id; }),
               "The slices of the credit-TDM mode must be ordered by identifier");
  logger.info("Credit-TDM slicing enabled: {} slices, hint period {} slots, UL {}, DL credit debit {}",
              slices.size(),
              hint_period_slots,
              ul_work_conserving ? "work-conserving" : "owner-or-nothing",
              dl_fixed_credit_debit ? "fixed 100" : "sum of the earned weights");
}

void slice_tdm_scheduler::rebuild_membership()
{
  membership_dirty = false;

  // Collect the slices of each UE. The slices are visited in increasing identifier order, so the list of each UE is
  // ordered by identifier, as the UE orders them too.
  std::vector<std::pair<du_ue_index_t, slice_entry>> memberships;
  for (const slice_context& sl : slices) {
    for (const slice_ue& su : *sl.ues) {
      memberships.emplace_back(su.ue_index(), slice_entry{sl.id, sl.weight});
    }
  }

  // Forget the UEs that are not tracked anymore, keep the state of the ones that remain.
  std::vector<du_ue_index_t> new_tracked;
  for (const auto& m : memberships) {
    if (new_tracked.empty() or new_tracked.back() != m.first) {
      if (std::find(new_tracked.begin(), new_tracked.end(), m.first) == new_tracked.end()) {
        new_tracked.push_back(m.first);
      }
    }
  }
  for (du_ue_index_t idx : tracked_ues) {
    if (std::find(new_tracked.begin(), new_tracked.end(), idx) == new_tracked.end()) {
      ue_states[static_cast<unsigned>(idx)] = ue_state{};
    }
  }
  tracked_ues = std::move(new_tracked);

  for (du_ue_index_t idx : tracked_ues) {
    ue_state& st = ue_states[static_cast<unsigned>(idx)];

    static_vector<slice_entry, slice_tdm::max_nof_slices> new_slices;
    for (const auto& m : memberships) {
      if (m.first == idx and not new_slices.full()) {
        new_slices.push_back(m.second);
      }
    }

    bool same = new_slices.size() == st.slices.size();
    for (unsigned i = 0; same and i != new_slices.size(); ++i) {
      same = new_slices[i].id == st.slices[i].id and new_slices[i].weight == st.slices[i].weight;
    }
    if (same) {
      continue;
    }

    // The set of slices of the UE changed: restart its credits and send its hints right away.
    st.slices = new_slices;
    st.weights.fill(0);
    st.dl_credits.fill(0);
    for (unsigned i = 0; i != st.slices.size(); ++i) {
      st.weights[i] = st.slices[i].weight;
    }
    st.dl_owner_slot.clear();
    st.dl_owner_idx = -1;
    st.next_hint_slot.clear();
  }

  // Cell-wide map of the distinct slices held by single-slice UEs.
  ns_slices.clear();
  ns_weights.fill(0);
  for (du_ue_index_t idx : tracked_ues) {
    const ue_state& st = ue_states[static_cast<unsigned>(idx)];
    if (st.slices.size() != 1) {
      continue;
    }
    const slice_entry& entry = st.slices.front();
    auto               it    = std::find_if(
        ns_slices.begin(), ns_slices.end(), [&entry](const slice_entry& e) { return e.id == entry.id; });
    if (it == ns_slices.end() and not ns_slices.full()) {
      ns_slices.push_back(entry);
    }
  }
  std::sort(ns_slices.begin(), ns_slices.end(), [](const slice_entry& a, const slice_entry& b) { return a.id < b.id; });
  for (unsigned i = 0; i != ns_slices.size(); ++i) {
    ns_weights[i] = ns_slices[i].weight;
  }
}

void slice_tdm_scheduler::slot_indication(slot_point slot_tx)
{
  if (membership_dirty) {
    rebuild_membership();
  }

  // Send the slice hints of the UEs with two or more slices when they are due.
  for (du_ue_index_t idx : tracked_ues) {
    ue_state& st = ue_states[static_cast<unsigned>(idx)];
    if (st.slices.size() < 2) {
      continue;
    }
    if (st.next_hint_slot.valid() and slot_tx < st.next_hint_slot) {
      continue;
    }
    send_hints(idx, st);
    st.next_hint_slot = slot_tx + hint_period_slots;
  }
}

void slice_tdm_scheduler::send_hints(du_ue_index_t ue_index, const ue_state& st)
{
  if (not ues.contains(ue_index)) {
    return;
  }
  ue_logical_channel_repository& lch = ues[ue_index].logical_channels();

  for (const slice_entry& sl : st.slices) {
    // The slice data bearer announced to the UE is the lowest data LCID of the slice.
    uint8_t target_lcid = NO_TARGET_LCID;
    for (logical_channel_config_ptr lc_cfg : lch.cfg()) {
      if (lc_cfg->lcid < LCID_MIN_DRB or not(lch.get_slice_id(lc_cfg->lcid) == sl.id)) {
        continue;
      }
      target_lcid = std::min(target_lcid, static_cast<uint8_t>(lc_cfg->lcid));
    }
    lch.handle_mac_ce_indication({.ce_lcid    = lcid_dl_sch_t::SLICE_HINT,
                                  .ce_payload = slice_hint_ce_payload{to_hint_slice_id(sl.id), target_lcid, sl.weight}});
  }
}

int slice_tdm_scheduler::ss_dl_owner(du_ue_index_t ue_index, ue_state& st, slot_point pdsch_slot)
{
  if (st.dl_owner_slot == pdsch_slot) {
    return st.dl_owner_idx;
  }
  st.dl_owner_slot = pdsch_slot;

  // Credit round robin among the slices of the UE that have pending DL data: each of them earns its weight, the one
  // with most credit (the first one in case of a tie) owns the slot and pays. The debit is the sum of the weights that
  // were earned (a proportional split among the active slices that keeps the credits bounded), or a fixed 100 as in the
  // reference gNB, which gives the same result while all slices are active and the weights add up to 100.
  const ue_logical_channel_repository& lch = ues[ue_index].logical_channels();
  std::array<bool, slice_tdm::max_nof_slices> active{};
  unsigned                                    nof_active  = 0;
  int                                         lone_active = -1;
  for (unsigned i = 0, e = st.slices.size(); i != e; ++i) {
    active[i] = lch.dl_pending_bytes(st.slices[i].id) > 0;
    if (active[i]) {
      ++nof_active;
      lone_active = static_cast<int>(i);
    }
  }
  if (nof_active == 1) {
    // A lone active slice owns the slot without earning or paying any credit, as in the reference gNB (the credit loop
    // there runs only when two or more slices have data). With the fixed debit this matters: earning its weight and
    // paying 100 would make the credit of a slice that is alone for a while fall steadily, and it would then lose every
    // slot for a long time when the other slices return.
    st.dl_owner_idx = lone_active;
    return lone_active;
  }
  unsigned sum_weights = 0;
  for (unsigned i = 0, e = st.slices.size(); i != e; ++i) {
    if (active[i]) {
      st.dl_credits[i] += st.weights[i];
      sum_weights += st.weights[i];
    }
  }
  int     best        = -1;
  int64_t best_credit = std::numeric_limits<int64_t>::min();
  for (unsigned i = 0, e = st.slices.size(); i != e; ++i) {
    if (active[i] and st.dl_credits[i] > best_credit) {
      best_credit = st.dl_credits[i];
      best        = static_cast<int>(i);
    }
  }
  if (best >= 0) {
    st.dl_credits[best] -= dl_fixed_credit_debit ? 100 : static_cast<int64_t>(sum_weights);
  }
  st.dl_owner_idx = best;
  return best;
}

bool slice_tdm_scheduler::dl_newtx_allowed(const slice_ue& u, slot_point pdsch_slot)
{
  const ran_slice_id_t sid = u.ran_slice_id();
  if (not is_tdm_slice(sid)) {
    return true;
  }
  ue_state& st = ue_states[static_cast<unsigned>(u.ue_index())];

  if (st.slices.size() >= 2) {
    // One UE with several slices: the slice that owns this DL slot for the UE.
    const int owner = ss_dl_owner(u.ue_index(), st, pdsch_slot);
    return owner < 0 or st.slices[owner].id == sid;
  }
  if (st.slices.size() == 1 and ns_slices.size() >= 2) {
    // Several UEs with one slice each: the owner of the slot in the cell-wide map.
    const int owner = slice_tdm::slot_owner_index(
        pdsch_slot.sfn(), pdsch_slot.slot_index(), dl_capable_slots, span<const uint8_t>(ns_weights).first(ns_slices.size()));
    return owner < 0 or ns_slices[owner].id == sid;
  }
  return true;
}

bool slice_tdm_scheduler::ul_newtx_allowed(const slice_ue& u, slot_point pusch_slot) const
{
  const ran_slice_id_t sid = u.ran_slice_id();
  if (not is_tdm_slice(sid)) {
    return true;
  }
  const ue_state& st = ue_states[static_cast<unsigned>(u.ue_index())];

  if (st.slices.size() >= 2) {
    // One UE with several slices: the slice that owns this UL slot, as computed by the UE as well.
    const int owner = slice_tdm::slot_owner_index(
        pusch_slot.sfn(), pusch_slot.slot_index(), ul_capable_slots, span<const uint8_t>(st.weights).first(st.slices.size()));
    if (owner < 0 or st.slices[owner].id == sid) {
      return true;
    }
    if (not ul_work_conserving) {
      return false;
    }
    // Work-conserving mode: if the owner has no pending UL data, the first other slice that has some may use the slot.
    const ue_logical_channel_repository& lch = ues[u.ue_index()].logical_channels();
    if (lch.ul_pending_bytes(st.slices[owner].id) > 0) {
      return false;
    }
    for (const slice_entry& sl : st.slices) {
      if (sl.id != st.slices[owner].id and lch.ul_pending_bytes(sl.id) > 0) {
        return sl.id == sid;
      }
    }
    return false;
  }
  if (st.slices.size() == 1 and ns_slices.size() >= 2) {
    // Several UEs with one slice each: the owner of the slot in the cell-wide map.
    const int owner = slice_tdm::slot_owner_index(
        pusch_slot.sfn(), pusch_slot.slot_index(), ul_capable_slots, span<const uint8_t>(ns_weights).first(ns_slices.size()));
    return owner < 0 or ns_slices[owner].id == sid;
  }
  return true;
}
