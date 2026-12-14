// SPDX-FileCopyrightText: Copyright (C) 2021-2026 Software Radio Systems Limited
// SPDX-License-Identifier: BSD-3-Clause-Open-MPI
// Portions of this file may implement 3GPP specifications, which may be subject to additional licensing requirements.

#pragma once

#include "du_high_config.h"
#include "ocudu/adt/span.h"

namespace ocudu {

/// Validates the given DU high configuration. Returns true on success, false otherwise.
bool validate_du_high_config(const du_high_unit_config& config);

/// \brief Prints a warning, and changes nothing else, when the slicing section sets \c max_prb_policy_ratio limits and
/// the credit-TDM slicing mode is not enabled.
///
/// The credit-TDM mode (environment variable OCUDU_SLICE_TDM=1) takes the maximum PRB policy ratio of each slice as its
/// time-division weight. Without the mode the same value is a hard limit on the PRBs of the slice, so a configuration
/// written for the TDM mode that is started without the variable silently runs the standard PRB-ratio slicing.
/// A slice counts as limited when its \c max_prb_policy_ratio is below 100, which is the default.
/// \param[in] slices           Slicing section of a cell.
/// \param[in] tdm_mode_enabled Whether the credit-TDM mode is enabled (see \c slice_tdm_enabled_in_env()).
/// \return True if the warning was printed.
bool warn_if_slicing_ratios_are_used_without_tdm_mode(span<const du_high_unit_cell_slice_config> slices,
                                                      bool                                       tdm_mode_enabled);

} // namespace ocudu
