#!/bin/bash
# Code written by Anthropic Claude, direction by Avhi Biswas (2026).
# bulk_hpc_up.sh <hcc|nersc> [--submit | --status | --down]: the HPC end of this app (see README.md here).
# The steps are shared with the other app that can end at a datacenter: ../../../compute/hpc/sink_up.sh.
exec "$(cd "$(dirname "$0")" && pwd)/../../../compute/hpc/sink_up.sh" bulk_transfer "$@"
