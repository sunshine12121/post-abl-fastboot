#!/usr/bin/env bash
set -euo pipefail

# Backward-compatible wrapper around scripts/build.sh.
# Preserves legacy env vars: CLEAN_BUILD, BUILD_SOC, TARGET_DEVICE, BUILD_TARGET,
# BUILD_FLAVOR, BUILD_VARIANT, BUILD_MODULE, GENERATE_UPDATE_JSON.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PRIMARY_SPEC="${BUILD_SOC:-sm8750}/${TARGET_DEVICE:-lenovo-tb522}"

bash "${SCRIPT_DIR}/build.sh" --device "${PRIMARY_SPEC}" "$@"
