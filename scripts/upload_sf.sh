#!/usr/bin/env bash
# Upload build artifacts to SourceForge FRS via rsync over SSH.
# Usage: upload_sf.sh {check|upload <release_dir>}

set -euo pipefail

CMD="${1:-}"
[[ "${CMD}" == "check" || "${CMD}" == "upload" ]] || { echo "Usage: $0 {check|upload <release_dir>}" >&2; exit 2; }

: "${SF_USER:?SF_USER is required}"
: "${SF_PROJECT:?SF_PROJECT is required}"
SF_SSH_KEY_FILE="${SF_SSH_KEY_FILE:-${HOME}/.sf_ssh_key}"
[[ -f "${SF_SSH_KEY_FILE}" ]] || { echo "Error: SSH key not found: ${SF_SSH_KEY_FILE}" >&2; exit 1; }

SF_SSH="ssh -o BatchMode=yes -o StrictHostKeyChecking=no -o IdentitiesOnly=yes -o ConnectTimeout=15 -i ${SF_SSH_KEY_FILE}"
SF_BASE="${SF_USER}@frs.sourceforge.net:/home/frs/project/${SF_PROJECT}/"

if [[ "${CMD}" == "check" ]]; then
    rsync --list-only -e "${SF_SSH}" "${SF_BASE}" >/dev/null
    echo "SourceForge preflight check passed (project: ${SF_PROJECT})"
    exit 0
fi

RELEASE_DIR="${2:?release_dir is required}"
REMOTE_DIR="${UPLOAD_SUBDIR:-${DEVICE:-rom}/$(basename "${RELEASE_DIR}")}"
REMOTE_DIR="${REMOTE_DIR#/}"

STAGE_DIR="$(mktemp -d)"
trap 'rm -rf "${STAGE_DIR}"' EXIT
mkdir -p "${STAGE_DIR}/${REMOTE_DIR}"
ln -s "${RELEASE_DIR}"/* "${STAGE_DIR}/${REMOTE_DIR}/"

echo "Uploading ${RELEASE_DIR} -> ${SF_BASE}${REMOTE_DIR}/"
rsync -avLR -e "${SF_SSH}" "${STAGE_DIR}/./${REMOTE_DIR}/" "${SF_BASE}"
