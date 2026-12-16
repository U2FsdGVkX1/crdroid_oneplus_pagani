#!/usr/bin/env bash
# Generate Android 17 private release signing keys and keys.mk.
# Usage: scripts/setup_keys.sh <KEYS_DIR> [CERT_SUBJECT]

set -euo pipefail

KEYS_DIR="${1:?Usage: $0 <KEYS_DIR> [CERT_SUBJECT]}"
SUBJECT="${2:-/C=CN/ST=Local/L=Local/O=AndroidPrivate/OU=AndroidPrivate/CN=AndroidPrivate/emailAddress=private@localhost}"

mkdir -p "${KEYS_DIR}"
chmod 700 "${KEYS_DIR}"

KEYS=(
    releasekey platform shared media networkstack nfc
    bluetooth sdk_sandbox cts_uicc_2021 cyngn-priv-app verifiedboot
)

for name in "${KEYS[@]}"; do
    [[ -f "${KEYS_DIR}/${name}.pk8" && -f "${KEYS_DIR}/${name}.x509.pem" ]] && { echo "[SKIP] ${name}"; continue; }
    echo "[GEN]  ${name}"
    tmp_pem="$(mktemp)"
    openssl genrsa -out "${tmp_pem}" 4096 2>/dev/null
    openssl req -new -x509 -sha256 -key "${tmp_pem}" -out "${KEYS_DIR}/${name}.x509.pem" -days 10000 -subj "${SUBJECT}"
    openssl pkcs8 -in "${tmp_pem}" -topk8 -outform DER -out "${KEYS_DIR}/${name}.pk8" -nocrypt
    rm -f "${tmp_pem}"
    chmod 600 "${KEYS_DIR}/${name}.pk8"
done

# Match system/sepolicy/private/keys.conf [@RELEASE] -> testkey.x509.pem
ln -sf releasekey.pk8 "${KEYS_DIR}/testkey.pk8"
ln -sf releasekey.x509.pem "${KEYS_DIR}/testkey.x509.pem"

cat > "${KEYS_DIR}/keys.mk" <<'EOF'
PRODUCT_DEFAULT_DEV_CERTIFICATE := vendor/lineage-priv/keys/releasekey
PRODUCT_EXTRA_RECOVERY_KEYS += vendor/lineage-priv/keys/releasekey
PRODUCT_MAINLINE_SEPOLICY_DEV_CERTIFICATES := vendor/lineage-priv/keys
PRODUCT_MAINLINE_BLUETOOTH_SEPOLICY_DEV_CERTIFICATES := vendor/lineage-priv/keys
PRODUCT_MAINLINE_NFC_SEPOLICY_DEV_CERTIFICATES := vendor/lineage-priv/keys
EOF

cat > "${KEYS_DIR}/BUILD.bazel" <<'EOF'
filegroup(
    name = "android_certificate_directory",
    srcs = glob(["*.pk8", "*.pem"]),
    visibility = ["//visibility:public"],
)
EOF

openssl x509 -in "${KEYS_DIR}/releasekey.x509.pem" -noout -subject -fingerprint -sha256
