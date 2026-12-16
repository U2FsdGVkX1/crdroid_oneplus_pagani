# android-rom-ci

Build Android ROMs on ephemeral Azure Spot VMs via GitHub Actions and upload artifacts to Cloudflare R2 or SourceForge.

## Layout

```text
devices/<device>/
  device.env           # ROM, build, and Azure VM configuration
  local_manifest.xml   # Additional repo manifest (optional)
  patches/             # Patches mirrored by repo path (optional)
scripts/
  build.sh             # Sync, patch, build, archive
  azure_spot.py        # Provision Spot VM, run build, upload, cleanup
  upload_r2.py         # Cloudflare R2 preflight check and multipart upload
  upload_sf.sh         # SourceForge FRS preflight check and upload
  setup_keys.sh        # Generate Android 17 release signing keys
.github/workflows/
  build.yml            # GitHub Actions entrypoint
```

## Adding a Device

1. Copy `devices/paganic` to `devices/<device>`.
2. Edit `device.env`, `local_manifest.xml`, and `patches/`.
3. Run the workflow with `device=<device>` (or set `DEFAULT_DEVICE`).

## Signing Keys

Generate keys offline (do not commit them):

```bash
./scripts/setup_keys.sh ~/.rom-keys "/C=US/ST=State/L=City/O=Org/OU=Org/CN=Org/emailAddress=me@example.com"
```

GitHub Secrets are capped at 48 KB. Split the base64 tarball into two secrets:

```bash
tar -czf - -C ~/.rom-keys . | base64 -w0 | split -b 40000 - keys_b64_
# keys_b64_aa -> SIGNING_KEYS_TAR_B64
# keys_b64_ab -> SIGNING_KEYS_TAR_B64_2
rm -f keys_b64_*
```

## GitHub Actions Configuration

### Azure Service Principal

Create a Service Principal scoped to a dedicated resource group with the `Contributor` role:

```bash
az group create -n <rg> -l westus2
az ad sp create-for-rbac --name <sp-name> --role Contributor \
  --scopes /subscriptions/<subscription-id>/resourceGroups/<rg>
```

Ensure your subscription has enough Spot vCPU quota (`Low-priority Cores`) in the target region for `VM_SIZE`.

### Secrets

- `AZURE_SUBSCRIPTION_ID`, `AZURE_TENANT_ID`, `AZURE_CLIENT_ID`, `AZURE_CLIENT_SECRET` (required)
- `SIGNING_KEYS_TAR_B64`, `SIGNING_KEYS_TAR_B64_2` (optional; defaults to test-keys)
- `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY` (required when `upload_target=r2`)
- `SF_USER`, `SF_PROJECT`, `SF_SSH_KEY_B64` (required when `upload_target=sf`, key encoded via `base64 -w0 <key>`)

### Variables

- `AZURE_RESOURCE_GROUP` (required)
- `R2_BUCKET` (required when `upload_target=r2`), `R2_PUBLIC_URL` (optional)
- `AZURE_LOCATION`, `AZURE_VM_SIZE`, `AZURE_SPOT_PRICE_LIMIT`, `DEFAULT_DEVICE`, `UPLOAD_TARGET`, `UPLOAD_SUBDIR`, `SYNC_JOBS` (optional)

Uncomment `schedule` in `.github/workflows/build.yml` for weekly builds.

## CLI

```bash
python3 scripts/azure_spot.py price --device paganic
UPLOAD_TARGET=r2 python3 scripts/azure_spot.py run --device paganic
python3 scripts/azure_spot.py cleanup
```
