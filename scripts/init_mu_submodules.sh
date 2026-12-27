#!/usr/bin/env bash
set -euo pipefail

# Provision pinned Project-Aloha/mu_aloha_platforms and shallow-clone only the
# required build submodules (9 top-level + 6 direct MU_BASECORE submodules),
# avoiding ~2.8 GB of unused nested git history (libspdm/openssl/mbedtls/etc.).

WORK="${WORK_DIR:-$HOME/edkii_tb522_work}"
MU_DIR="${WORK}/mu_aloha_platforms"
MU_ALOHA_REPO="${MU_ALOHA_REPO:-https://github.com/Project-Aloha/mu_aloha_platforms.git}"
MU_ALOHA_COMMIT="${MU_ALOHA_COMMIT:-14ef986c8dd29dd82ef3067a1ebaa9cdd02450c1}"
SUBMOD_JOBS="${SUBMOD_JOBS:-4}"
EXTRA_SUBMODULES=""

while [ "$#" -gt 0 ]; do
    case "$1" in
        --extra)
            if [ "$#" -lt 2 ]; then
                echo "ERROR: --extra requires an argument" >&2
                exit 2
            fi
            EXTRA_SUBMODULES="$2"
            shift 2
            ;;
        -h|--help)
            echo "Usage: $(basename "$0") [--extra '<submod1> <submod2>']"
            exit 0
            ;;
        *)
            echo "ERROR: Unknown argument: $1" >&2
            exit 2
            ;;
    esac
done

TOP_SUBMODS=(
    "Binaries"
    "Common/MU_OEM_SAMPLE"
    "Common/MU"
    "Features/CONFIG"
    "Features/DFCI"
    "MU_BASECORE"
    "Platforms/OpensslPkg/Library/OpensslLib/openssl"
    "Platforms/MbedTlsPkg/Library/MbedTlsLib/mbedtls"
    "Platforms/CranePkg"
)

# Direct MU_BASECORE submodules required either for compilation/BaseTools or by
# EDK2 build.py [Includes] path validation in MdePkg/MdeModulePkg/SecurityPkg .dec.
# Intentionally non-recursive to skip unused 2nd/3rd-level repos (e.g. libspdm's
# nested openssl/mbedtls/cmocka and mipisyst's googletest/pugixml).
MU_BASECORE_SUBMODS=(
    "BaseTools/Source/C/BrotliCompress/brotli"
    "MdeModulePkg/Library/BrotliCustomDecompressLib/brotli"
    "MdeModulePkg/Universal/RegularExpressionDxe/oniguruma"
    "MdePkg/Library/BaseFdtLib/libfdt"
    "MdePkg/Library/MipiSysTLib/mipisyst"
    "SecurityPkg/DeviceSecurity/SpdmLib/libspdm"
)

retry_cmd() {
    local attempt=1
    local max_attempts=3
    while true; do
        if "$@"; then
            return 0
        fi
        if [ "${attempt}" -ge "${max_attempts}" ]; then
            echo "ERROR: command failed after ${max_attempts} attempts: $*" >&2
            return 1
        fi
        echo "WARN: attempt ${attempt}/${max_attempts} failed; retrying in 10s..." >&2
        attempt=$((attempt + 1))
        sleep 10
    done
}

ensure_safe_directory() {
    if ! git config --global --get-all safe.directory 2>/dev/null | grep -Fxq '*'; then
        git config --global --add safe.directory '*'
    fi
}

update_submods_shallow() {
    local repo_dir="$1"
    shift
    local targets=("$@")
    if [ "${#targets[@]}" -eq 0 ]; then
        return 0
    fi
    git -C "${repo_dir}" submodule sync -- "${targets[@]}"
    if retry_cmd env GIT_TERMINAL_PROMPT=0 \
        git -C "${repo_dir}" submodule update --init --depth 1 --jobs "${SUBMOD_JOBS}" -- "${targets[@]}"; then
        return 0
    fi
    echo "WARN: Batch shallow submodule update failed in ${repo_dir}; falling back per submodule..." >&2
    local sm
    for sm in "${targets[@]}"; do
        retry_cmd env GIT_TERMINAL_PROMPT=0 git -C "${repo_dir}" submodule update --init --depth 1 -- "${sm}" || \
            retry_cmd env GIT_TERMINAL_PROMPT=0 git -C "${repo_dir}" submodule update --init -- "${sm}"
    done
}

mkdir -p "${WORK}"
ensure_safe_directory

MU_UPDATED=0
if [ ! -d "${MU_DIR}/.git" ]; then
    rm -rf "${MU_DIR}"
    mkdir -p "${MU_DIR}"
    git -C "${MU_DIR}" init -q
    git -C "${MU_DIR}" remote add origin "${MU_ALOHA_REPO}"
    retry_cmd env GIT_TERMINAL_PROMPT=0 git -C "${MU_DIR}" fetch --depth 1 origin "${MU_ALOHA_COMMIT}"
    git -C "${MU_DIR}" checkout -q --detach FETCH_HEAD
    MU_UPDATED=1
elif [ "$(git -C "${MU_DIR}" rev-parse HEAD)" != "${MU_ALOHA_COMMIT}" ]; then
    retry_cmd env GIT_TERMINAL_PROMPT=0 git -C "${MU_DIR}" fetch --depth 1 origin "${MU_ALOHA_COMMIT}"
    git -C "${MU_DIR}" checkout -q --detach FETCH_HEAD
    MU_UPDATED=1
fi

ACTUAL_MU_COMMIT="$(git -C "${MU_DIR}" rev-parse HEAD)"
if [ "${ACTUAL_MU_COMMIT}" != "${MU_ALOHA_COMMIT}" ]; then
    echo "ERROR: mu_aloha_platforms HEAD (${ACTUAL_MU_COMMIT}) != pinned (${MU_ALOHA_COMMIT})" >&2
    exit 1
fi
echo "Pinned mu_aloha_platforms at ${ACTUAL_MU_COMMIT}"

MISSING_TOP=()
for sm in "${TOP_SUBMODS[@]}"; do
    if [ "${MU_UPDATED}" -eq 1 ] || [ ! -e "${MU_DIR}/${sm}/.git" ]; then
        MISSING_TOP+=("${sm}")
    fi
done

if [ "${#MISSING_TOP[@]}" -gt 0 ]; then
    echo "Initializing ${#MISSING_TOP[@]} top-level key submodule(s) (--depth 1, non-recursive)..."
    update_submods_shallow "${MU_DIR}" "${MISSING_TOP[@]}"
fi

MISSING_MU_NESTED=()
for nsm in "${MU_BASECORE_SUBMODS[@]}"; do
    if [ "${MU_UPDATED}" -eq 1 ] || [ ! -e "${MU_DIR}/MU_BASECORE/${nsm}/.git" ]; then
        MISSING_MU_NESTED+=("${nsm}")
    fi
done

if [ "${#MISSING_MU_NESTED[@]}" -gt 0 ]; then
    echo "Initializing ${#MISSING_MU_NESTED[@]} MU_BASECORE key submodule(s) (--depth 1, non-recursive)..."
    update_submods_shallow "${MU_DIR}/MU_BASECORE" "${MISSING_MU_NESTED[@]}"
fi

if [ -n "${EXTRA_SUBMODULES}" ]; then
    MISSING_EXTRA=()
    for extra_sm in ${EXTRA_SUBMODULES}; do
        if [ "${MU_UPDATED}" -eq 1 ] || [ ! -e "${MU_DIR}/${extra_sm}/.git" ]; then
            MISSING_EXTRA+=("${extra_sm}")
        fi
    done
    if [ "${#MISSING_EXTRA[@]}" -gt 0 ]; then
        echo "Initializing ${#MISSING_EXTRA[@]} device extra submodule(s) (--depth 1, recursive)..."
        git -C "${MU_DIR}" submodule sync --recursive -- "${MISSING_EXTRA[@]}"
        for extra_sm in "${MISSING_EXTRA[@]}"; do
            retry_cmd env GIT_TERMINAL_PROMPT=0 \
                git -C "${MU_DIR}" submodule update --init --recursive --depth 1 -- "${extra_sm}" || \
                retry_cmd env GIT_TERMINAL_PROMPT=0 \
                git -C "${MU_DIR}" submodule update --init --recursive -- "${extra_sm}"
        done
    fi
fi

if [ "${#MISSING_TOP[@]}" -eq 0 ] && [ "${#MISSING_MU_NESTED[@]}" -eq 0 ] && [ -z "${EXTRA_SUBMODULES}" ]; then
    echo "All 15 pinned key submodules already initialized."
fi
