#!/usr/bin/env bash
# Ephemeral zero-fork ROM build script driven by devices/<DEVICE>/device.env.

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEVICE="${DEVICE:-paganic}"
DEVICE_DIR="${ROOT_DIR}/devices/${DEVICE}"

# shellcheck source=/dev/null
source "${DEVICE_DIR}/device.env"
for arg in "$@"; do
    export "${arg?}"
done

ROM_DIR="${ROM_DIR:-/home/builder/rom-src}"
ARTIFACT_DIR="${ARTIFACT_DIR:-/home/builder/artifacts}"
BUILD_JOBS="${BUILD_JOBS:-$(nproc)}"
export BUILD_USERNAME="${BUILD_USERNAME:-ci}" BUILD_HOSTNAME="${BUILD_HOSTNAME:-builder}" TZ="${TZ:-UTC}"

log() { printf '\n==> [%s] %s\n' "$(date '+%H:%M:%S')" "$*"; }

sync_sources() {
    repo sync -c --force-sync --no-tags --no-clone-bundle -j"${SYNC_JOBS}" && return 0
    for attempt in 1 2; do
        log "repo sync interrupted; retrying (${attempt}/2) with -j4"
        sleep 20
        repo sync -c --force-sync --no-tags --no-clone-bundle -j4 && return 0
    done
    return 1
}

ulimit -n 65536 2>/dev/null || true
mkdir -p "${ROM_DIR}" "${ARTIFACT_DIR}"
cd "${ROM_DIR}"

# 1. Init and sync source tree
log "Initializing ${ROM_BRANCH} (${DEVICE}, depth=${REPO_DEPTH})"
repo init -u "${ROM_MANIFEST_URL}" -b "${ROM_BRANCH}" --depth="${REPO_DEPTH}" --git-lfs --no-clone-bundle </dev/null

if [[ -f "${DEVICE_DIR}/local_manifest.xml" ]]; then
    mkdir -p .repo/local_manifests
    cp -f "${DEVICE_DIR}/local_manifest.xml" ".repo/local_manifests/${DEVICE}.xml"
fi

log "Syncing sources (j=${SYNC_JOBS})"
sync_sources
for rel in $(grep -oE 'path="vendor/[^"]+"' "${DEVICE_DIR}/local_manifest.xml" 2>/dev/null | cut -d'"' -f2 || true); do
    [[ -e "${rel}/.git" ]] && git -C "${rel}" lfs pull
done

# 2. Apply patches and link signing keys
if [[ -d "${DEVICE_DIR}/patches" ]]; then
    log "Applying patches (${DEVICE})"
    while IFS= read -r p; do
        rel="${p#"${DEVICE_DIR}/patches/"}"
        echo "[APPLY] ${rel%/*} <- $(basename "${p}")"
        git -C "${ROM_DIR}/${rel%/*}" apply --whitespace=nowarn "${p}"
    done < <(find "${DEVICE_DIR}/patches" -type f -name '*.patch' | sort)
fi

if [[ -n "${KEYS_DIR:-}" ]]; then
    mkdir -p vendor/lineage-priv
    ln -sfn "$(cd "${KEYS_DIR}" && pwd)" vendor/lineage-priv/keys
fi

# 3. Compile
log "Building ${DEVICE} (${BUILD_VARIANT}, ${BUILD_TARGET}, j=${BUILD_JOBS})"
set +u
# shellcheck source=/dev/null
source build/envsetup.sh
eval "${LUNCH_CMD:-breakfast ${DEVICE} ${BUILD_VARIANT}}"
mka "${BUILD_TARGET}" -j"${BUILD_JOBS}"
set -u

# 4. Move artifacts and generate checksums
OUT_DIR="${ROM_DIR}/out/target/product/${DEVICE}"
RELEASE_DIR="${ARTIFACT_DIR}/${DEVICE}-$(date '+%Y%m%d-%H%M%S')"
mkdir -p "${RELEASE_DIR}"

ROM_ZIP="$(find "${OUT_DIR}" -maxdepth 1 -type f -name "${ZIP_GLOB}" | sort | tail -n 1)"
[[ -n "${ROM_ZIP}" ]] || { echo "Error: zip matching '${ZIP_GLOB}' not found" >&2; exit 1; }
mv -v "${ROM_ZIP}" "${RELEASE_DIR}/"

for img in ${ARTIFACT_IMAGES:-}; do
    [[ -f "${OUT_DIR}/${img}" ]] && mv -v "${OUT_DIR}/${img}" "${RELEASE_DIR}/"
done
[[ -f "${OUT_DIR}/${DEVICE}.json" ]] && mv -v "${OUT_DIR}/${DEVICE}.json" "${RELEASE_DIR}/"

(cd "${RELEASE_DIR}" && sha256sum ./*.zip ./*.img > SHA256SUMS)
printf '%s\n' "${RELEASE_DIR}" > "${ARTIFACT_DIR}/latest_release_dir.txt"

log "Artifacts ready in ${RELEASE_DIR}"
ls -lh "${RELEASE_DIR}"
