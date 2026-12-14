// SPDX-FileCopyrightText: Copyright (C) 2021-2026 Software Radio Systems Limited
// SPDX-License-Identifier: BSD-3-Clause-Open-MPI
// Portions of this file may implement 3GPP specifications, which may be subject to additional licensing requirements.

#pragma once

#include "ocudu/scheduler/config/scheduler_expert_config.h"
#include <cstdlib>

namespace ocudu {

/// \brief Reads the parameters of the credit-TDM network slicing mode from the environment.
///
/// - OCUDU_SLICE_TDM=1: enables the mode. Unset or 0 keeps the standard slicing behaviour.
/// - OCUDU_SLICE_TDM_UL_FALLBACK=1: a UL slot owned by a slice with no pending UL data may be granted to another slice
///   of the same UE (work-conserving). Unset keeps the hard-isolation (owner-or-nothing) behaviour.
/// - OCUDU_SLICE_TDM_DL_FIXED_DEBIT=1: the winner of the DL credit round robin pays a fixed 100 credits, like the
///   reference gNB, instead of the sum of the weights earned in the slot. Unset: proportional among active slices.
/// - OCUDU_SLICE_HINT_PERIOD_MS=N: period of the slice hint MAC CEs, {1,...,1000}. Default 10.
inline scheduler_slice_tdm_expert_config make_slice_tdm_expert_config_from_env()
{
  auto is_set = [](const char* name) {
    const char* value = std::getenv(name);
    return value != nullptr and std::atoi(value) > 0;
  };

  scheduler_slice_tdm_expert_config cfg;
  cfg.enabled            = is_set("OCUDU_SLICE_TDM");
  cfg.ul_work_conserving = is_set("OCUDU_SLICE_TDM_UL_FALLBACK");
  cfg.dl_fixed_credit_debit = is_set("OCUDU_SLICE_TDM_DL_FIXED_DEBIT");
  if (const char* period = std::getenv("OCUDU_SLICE_HINT_PERIOD_MS")) {
    const int period_ms = std::atoi(period);
    if (period_ms >= 1 and period_ms <= 1000) {
      cfg.hint_period = std::chrono::milliseconds{period_ms};
    }
  }
  return cfg;
}

/// Whether the credit-TDM network slicing mode is enabled in the environment.
inline bool slice_tdm_enabled_in_env()
{
  const char* value = std::getenv("OCUDU_SLICE_TDM");
  return value != nullptr and std::atoi(value) > 0;
}

} // namespace ocudu
