#!/usr/bin/env python3
"""Azure Spot VM orchestrator for zero-fork ROM builds."""
import argparse
import base64
import datetime as dt
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
ARM_BASE = "https://management.azure.com"
API_COMPUTE = "2024-07-01"
API_NETWORK = "2024-03-01"

BUILD_FORWARD_KEYS = (
    "ROM_MANIFEST_URL", "ROM_BRANCH", "LUNCH_CMD", "BUILD_TARGET", "BUILD_VARIANT",
    "ZIP_GLOB", "REPO_DEPTH", "SYNC_JOBS", "BUILD_JOBS", "BUILD_USERNAME", "BUILD_HOSTNAME",
)
UPLOAD_SCRIPTS = {"r2": "upload_r2.py", "sf": "upload_sf.sh"}
UPLOAD_ENV_KEYS = {
    "sf": ("SF_USER", "SF_PROJECT", "UPLOAD_SUBDIR"),
    "r2": ("R2_ACCOUNT_ID", "R2_BUCKET", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_PUBLIC_URL", "UPLOAD_SUBDIR"),
}
UPLOAD_REQUIRED = {
    "sf": ("SF_USER", "SF_PROJECT", "SF_SSH_KEY_B64"),
    "r2": ("R2_ACCOUNT_ID", "R2_BUCKET", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY"),
}
APT_PACKAGES = (
    "bc bison build-essential ccache curl flex g++-multilib gcc-multilib git git-lfs gnupg gperf "
    "imagemagick lib32ncurses-dev lib32readline-dev lib32z1-dev libelf-dev liblz4-tool libncurses6 "
    "libncurses-dev libssl-dev libxml2 libxml2-utils lzop openssl pngcrush python-is-python3 "
    "rsync schedtool squashfs-tools unzip xsltproc zip zlib1g-dev zstd"
)

_TOKEN_CACHE: tuple[str, float] = ("", 0.0)


def log(msg: str) -> None:
    print(f"\n==> [{dt.datetime.now(dt.timezone.utc):%H:%M:%S} UTC] {msg}", flush=True)


def wait_until(fn, timeout_s: int = 180, interval_s: int = 3):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if val := fn():
            return val
        time.sleep(interval_s)
    return None


def load_device_env(device: str) -> dict[str, str]:
    path = ROOT_DIR / "devices" / device / "device.env"
    if not path.is_file():
        raise FileNotFoundError(f"missing device config: {path}")
    cfg: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        cfg[k.strip()] = v.strip().strip("\"'")
    return cfg


def cloud_opts(device: str) -> dict:
    cfg = load_device_env(device)
    get = lambda env_k, cfg_k: os.environ.get(env_k) or cfg[cfg_k]
    return {
        "location": get("AZURE_LOCATION", "LOCATION"),
        "vm_size": get("AZURE_VM_SIZE", "VM_SIZE"),
        "spot_price_limit": float(get("AZURE_SPOT_PRICE_LIMIT", "SPOT_PRICE_LIMIT")),
    }


def azure_scope() -> tuple[str, str]:
    sub = os.environ.get("AZURE_SUBSCRIPTION_ID", "").strip()
    rg = os.environ.get("AZURE_RESOURCE_GROUP", "").strip()
    if not sub or not rg:
        raise RuntimeError("AZURE_SUBSCRIPTION_ID and AZURE_RESOURCE_GROUP are required")
    return sub, rg


def arm_token() -> str:
    global _TOKEN_CACHE
    tok, exp = _TOKEN_CACHE
    if tok and time.monotonic() < exp - 300:
        return tok
    tenant = os.environ.get("AZURE_TENANT_ID", "").strip()
    cid = os.environ.get("AZURE_CLIENT_ID", "").strip()
    secret = os.environ.get("AZURE_CLIENT_SECRET", "").strip()
    if not (tenant and cid and secret):
        raise RuntimeError("AZURE_TENANT_ID, AZURE_CLIENT_ID, and AZURE_CLIENT_SECRET are required")
    body = urllib.parse.urlencode({
        "grant_type": "client_credentials",
        "client_id": cid,
        "client_secret": secret,
        "resource": f"{ARM_BASE}/",
    }).encode()
    req = urllib.request.Request(f"https://login.microsoftonline.com/{tenant}/oauth2/token", data=body, method="POST")
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode())
    tok = data["access_token"]
    _TOKEN_CACHE = (tok, time.monotonic() + int(data.get("expires_in", 3600)))
    return tok


def arm(method: str, url_or_path: str, body: dict | None = None) -> tuple[int, dict, dict]:
    url = url_or_path if url_or_path.startswith("https://") else f"{ARM_BASE}{url_or_path}"
    hdrs = {"Authorization": f"Bearer {arm_token()}", "Content-Type": "application/json"}
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode(errors="replace")
            return resp.status, (json.loads(raw) if raw.strip() else {}), dict(resp.headers.items())
    except urllib.error.HTTPError as e:
        raw = e.read().decode(errors="replace")
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = {"raw": raw}
        return e.code, parsed, dict(e.headers.items())


def arm_ok(method: str, path: str, body: dict | None = None, label: str = "", timeout_s: int = 300) -> dict:
    status, data, hdrs = arm(method, path, body)
    if status >= 400:
        raise RuntimeError(f"{label or method} failed (HTTP {status}): {json.dumps(data)[:600]}")

    async_url = next((v for k, v in hdrs.items() if k.lower() == "azure-asyncoperation"), "")
    loc_url = next((v for k, v in hdrs.items() if k.lower() == "location"), "")
    if not async_url and (status != 202 or not loc_url):
        return data

    poll_url = async_url or loc_url
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        time.sleep(3)
        ps, pdata, _ = arm("GET", poll_url)
        if async_url:
            st = str(pdata.get("status", "")).lower()
            if st == "succeeded":
                return pdata
            if st in ("failed", "canceled"):
                raise RuntimeError(f"{label or method} {st}: {json.dumps(pdata)[:600]}")
        elif ps in (200, 204):
            return pdata
        elif ps >= 400:
            raise RuntimeError(f"{label or method} poll failed (HTTP {ps}): {json.dumps(pdata)[:600]}")
    raise RuntimeError(f"{label or method} timed out after {timeout_s}s")


def ensure_network(sub: str, rg: str, location: str) -> str:
    base = f"/subscriptions/{sub}/resourceGroups/{rg}/providers/Microsoft.Network"
    nsg_path = f"{base}/networkSecurityGroups/rom-ci-nsg?api-version={API_NETWORK}"
    st, nsg, _ = arm("GET", nsg_path)
    if st == 404:
        arm_ok("PUT", nsg_path, {
            "location": location,
            "properties": {"securityRules": [{
                "name": "AllowSSH",
                "properties": {
                    "priority": 1000, "protocol": "Tcp", "access": "Allow", "direction": "Inbound",
                    "sourceAddressPrefix": "*", "sourcePortRange": "*",
                    "destinationAddressPrefix": "*", "destinationPortRange": "22",
                },
            }]},
        }, label="CreateNSG")
        _, nsg, _ = arm("GET", nsg_path)
    elif st >= 400:
        raise RuntimeError(f"GetNSG failed (HTTP {st}): {nsg}")

    vnet_path = f"{base}/virtualNetworks/rom-ci-vnet?api-version={API_NETWORK}"
    st, vnet, _ = arm("GET", vnet_path)
    if st == 404:
        arm_ok("PUT", vnet_path, {
            "location": location,
            "properties": {
                "addressSpace": {"addressPrefixes": ["10.88.0.0/16"]},
                "subnets": [{
                    "name": "default",
                    "properties": {
                        "addressPrefix": "10.88.1.0/24",
                        "networkSecurityGroup": {"id": nsg["id"]},
                    },
                }],
            },
        }, label="CreateVNet")
        _, vnet, _ = arm("GET", vnet_path)
    elif st >= 400:
        raise RuntimeError(f"GetVNet failed (HTTP {st}): {vnet}")

    return vnet["properties"]["subnets"][0]["id"]


def delete_if_exists(path: str, label: str, timeout_s: int = 180) -> None:
    st, data, hdrs = arm("DELETE", path)
    if st == 404:
        return
    if st >= 400:
        print(f"{label} warning (HTTP {st}): {json.dumps(data)[:300]}", file=sys.stderr, flush=True)
        return
    poll_url = next((v for k, v in hdrs.items() if k.lower() in ("azure-asyncoperation", "location")), "")
    if not poll_url:
        return
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        time.sleep(3)
        ps, pdata, _ = arm("GET", poll_url)
        if ps == 404 or (ps in (200, 204) and str(pdata.get("status", "succeeded")).lower() == "succeeded"):
            return
        if str(pdata.get("status", "")).lower() in ("failed", "canceled"):
            print(f"{label} poll warning: {json.dumps(pdata)[:300]}", file=sys.stderr, flush=True)
            return


def release_resources(sub: str, rg: str, vm_name: str = "", nic_name: str = "", pip_name: str = "") -> None:
    if not (sub and rg):
        return
    comp = f"/subscriptions/{sub}/resourceGroups/{rg}/providers/Microsoft.Compute"
    net = f"/subscriptions/{sub}/resourceGroups/{rg}/providers/Microsoft.Network"
    if vm_name:
        log(f"Releasing VM {vm_name} ({rg})")
        delete_if_exists(f"{comp}/virtualMachines/{vm_name}?forceDeletion=true&api-version={API_COMPUTE}", f"DeleteVM({vm_name})")
    if nic_name:
        delete_if_exists(f"{net}/networkInterfaces/{nic_name}?api-version={API_NETWORK}", f"DeleteNIC({nic_name})")
    if pip_name:
        log(f"Releasing Public IP {pip_name} ({rg})")
        delete_if_exists(f"{net}/publicIPAddresses/{pip_name}?api-version={API_NETWORK}", f"DeletePIP({pip_name})")
    log("Cleanup complete.")


def ssh_cmd(key: Path) -> list[str]:
    return [
        "ssh", "-i", str(key), "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
        "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=6",
    ]


def ssh_exec(key: Path, host: str, cmd: str, data: bytes | None = None) -> None:
    subprocess.run([*ssh_cmd(key), host, cmd], input=data, check=True)


def stream_job(key: Path, host: str, sub: str, rg: str, vm_name: str) -> int:
    seen = 0
    iv_path = f"/subscriptions/{sub}/resourceGroups/{rg}/providers/Microsoft.Compute/virtualMachines/{vm_name}/instanceView?api-version={API_COMPUTE}"
    while True:
        tail_cmd = (
            f"tail -n +{seen + 1} -f ~/ci_job.log & TPID=$!; "
            "while [ ! -f ~/ci_job.exit ]; do sleep 5; done; "
            "sleep 1; kill $TPID 2>/dev/null || true; wait $TPID 2>/dev/null || true"
        )
        proc = subprocess.Popen(
            [*ssh_cmd(key), host, tail_cmd],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        assert proc.stdout is not None
        for raw in proc.stdout:
            sys.stdout.write(raw.decode("utf-8", errors="replace"))
            sys.stdout.flush()
            seen += 1
        proc.wait()

        chk = subprocess.run([*ssh_cmd(key), host, "cat ~/ci_job.exit 2>/dev/null"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        if chk.returncode == 0 and chk.stdout.strip().lstrip("-").isdigit():
            return int(chk.stdout.strip())

        st, iv, _ = arm("GET", iv_path)
        codes = [s.get("code", "") for s in iv.get("statuses", [])] if st == 200 else []
        if st == 404 or not any(c in ("PowerState/running", "PowerState/starting") for c in codes):
            raise RuntimeError(f"VM {vm_name} terminated or evicted (HTTP {st}, statuses={codes})")
        log("SSH disconnected while VM is running; reconnecting in 10s")
        time.sleep(10)


def stage_remote_secrets(key: Path, host: str, upload_target: str) -> str:
    remote_keys = ""
    if b64 := "".join((os.environ.get("SIGNING_KEYS_TAR_B64", "") + os.environ.get("SIGNING_KEYS_TAR_B64_2", "")).split()):
        ssh_exec(key, host, "mkdir -p ~/.signing-keys && chmod 700 ~/.signing-keys && tar -xzf - -C ~/.signing-keys && chmod 600 ~/.signing-keys/*.pk8 2>/dev/null || true", base64.b64decode(b64))
        remote_keys = "/home/builder/.signing-keys"

    log(f"Artifact upload target: {upload_target}")
    if upload_target == "none":
        return remote_keys
    if upload_target == "sf":
        sf_key = os.environ["SF_SSH_KEY_B64"].strip()
        ssh_exec(key, host, "umask 077 && cat > ~/.sf_ssh_key", base64.b64decode("".join(sf_key.split())))
    lines = [f"export {k}={shlex.quote(os.environ[k])}" for k in UPLOAD_ENV_KEYS[upload_target] if os.environ.get(k)]
    ssh_exec(key, host, "umask 077 && cat > ~/.upload.env", ("\n".join(lines) + "\n").encode())
    return remote_keys


def cmd_price(device: str) -> None:
    c = cloud_opts(device)
    flt = f"serviceName eq 'Virtual Machines' and armRegionName eq '{c['location']}' and armSkuName eq '{c['vm_size']}' and priceType eq 'Consumption'"
    url = "https://prices.azure.com/api/retail/prices?$filter=" + urllib.parse.quote(flt)
    with urllib.request.urlopen(url, timeout=20) as resp:
        items = json.loads(resp.read().decode()).get("Items", [])
    spot = next((i["retailPrice"] for i in items if "Windows" not in i.get("productName", "") and "Spot" in i.get("meterName", "")), None)
    od = next((i["retailPrice"] for i in items if "Windows" not in i.get("productName", "") and "Spot" not in i.get("meterName", "") and "Low Priority" not in i.get("meterName", "")), None)
    if spot is None:
        raise RuntimeError(f"no Spot price found for {c['location']} {c['vm_size']}")
    disc = f" (-{(1 - spot / od) * 100:.0f}% vs ${od:.3f})" if od else ""
    print(f"{device}: {c['location']} {c['vm_size']} (limit ${c['spot_price_limit']:.2f}/h) | Spot=${spot:.4f}/h{disc}")


def cmd_cleanup(state_file: Path, vm_name: str | None, nic_name: str | None, pip_name: str | None) -> None:
    sub, rg = "", ""
    if state_file.is_file():
        st = json.loads(state_file.read_text(encoding="utf-8"))
        sub, rg = st.get("subscription", ""), st.get("resource_group", "")
        vm_name = vm_name or st.get("vm_name")
        nic_name = nic_name or st.get("nic_name")
        pip_name = pip_name or st.get("pip_name")
    if not (vm_name or nic_name or pip_name):
        return
    if not (sub and rg):
        sub, rg = azure_scope()
    release_resources(sub, rg, vm_name or "", nic_name or "", pip_name or "")
    state_file.unlink(missing_ok=True)


def cmd_run(device: str, state_file: Path) -> int:
    upload_target = os.environ.get("UPLOAD_TARGET", "none").strip().lower() or "none"
    if upload_target not in ("none", *UPLOAD_REQUIRED):
        raise RuntimeError(f"unsupported UPLOAD_TARGET: {upload_target} (expected none, r2, or sf)")
    if missing := [k for k in UPLOAD_REQUIRED.get(upload_target, ()) if not os.environ.get(k, "").strip()]:
        raise RuntimeError(f"missing config for UPLOAD_TARGET={upload_target}: {', '.join(missing)}")

    sub, rg = azure_scope()
    c = cloud_opts(device)
    location, vm_size, limit = c["location"], c["vm_size"], c["spot_price_limit"]
    tmp_dir = Path(tempfile.mkdtemp(prefix="rom_ci_"))
    key_path = tmp_dir / "key"
    tag = f"rom-ci-{device}-{uuid.uuid4().hex[:6]}"
    vm_name, nic_name, pip_name = tag, f"{tag}-nic", f"{tag}-ip"
    created = False

    def _on_signal(signum, _frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    try:
        subprocess.run(["ssh-keygen", "-t", "ed25519", "-N", "", "-f", str(key_path)], check=True, stdout=subprocess.DEVNULL)
        key_path.chmod(0o600)
        pubkey = (tmp_dir / "key.pub").read_text(encoding="utf-8").strip()

        subnet_id = ensure_network(sub, rg, location)
        net = f"/subscriptions/{sub}/resourceGroups/{rg}/providers/Microsoft.Network"
        comp = f"/subscriptions/{sub}/resourceGroups/{rg}/providers/Microsoft.Compute"

        state_file.write_text(json.dumps({
            "subscription": sub, "resource_group": rg,
            "vm_name": vm_name, "nic_name": nic_name, "pip_name": pip_name,
        }), encoding="utf-8")
        created = True

        log(f"Launching {vm_size} in {location} (Spot limit ${limit:.2f}/h, ephemeral OS + local NVMe)")
        pip_path = f"{net}/publicIPAddresses/{pip_name}?api-version={API_NETWORK}"
        arm_ok("PUT", pip_path, {
            "location": location,
            "sku": {"name": "Standard"},
            "properties": {"publicIPAllocationMethod": "Static"},
        }, label="CreatePublicIP")
        _, pip_obj, _ = arm("GET", pip_path)
        pub_ip = pip_obj["properties"]["ipAddress"]

        nic_path = f"{net}/networkInterfaces/{nic_name}?api-version={API_NETWORK}"
        arm_ok("PUT", nic_path, {
            "location": location,
            "properties": {
                "enableAcceleratedNetworking": True,
                "ipConfigurations": [{
                    "name": "ipconfig1",
                    "properties": {
                        "subnet": {"id": subnet_id},
                        "publicIPAddress": {"id": pip_obj["id"]},
                    },
                }],
            },
        }, label="CreateNIC")
        _, nic_obj, _ = arm("GET", nic_path)

        is_nvme = vm_size.endswith(("_v6", "_v7"))
        storage_profile: dict = {
            "imageReference": {
                "publisher": "Canonical", "offer": "ubuntu-24_04-lts", "sku": "server", "version": "latest",
            },
            "osDisk": {
                "createOption": "FromImage",
                "caching": "ReadOnly",
                "diskSizeGB": 64,
                "diffDiskSettings": {"option": "Local", "placement": "NvmeDisk" if is_nvme else "ResourceDisk"},
                "deleteOption": "Delete",
            },
        }
        if is_nvme:
            storage_profile["diskControllerType"] = "NVMe"

        arm_ok("PUT", f"{comp}/virtualMachines/{vm_name}?api-version={API_COMPUTE}", {
            "location": location,
            "properties": {
                "hardwareProfile": {"vmSize": vm_size},
                "priority": "Spot",
                "evictionPolicy": "Delete",
                "billingProfile": {"maxPrice": limit},
                "storageProfile": storage_profile,
                "osProfile": {
                    "computerName": vm_name,
                    "adminUsername": "builder",
                    "linuxConfiguration": {
                        "disablePasswordAuthentication": True,
                        "ssh": {"publicKeys": [{"path": "/home/builder/.ssh/authorized_keys", "keyData": pubkey}]},
                    },
                },
                "networkProfile": {
                    "networkInterfaces": [{"id": nic_obj["id"], "properties": {"primary": True, "deleteOption": "Delete"}}],
                },
            },
        }, label="CreateSpotVM", timeout_s=300)

        host = f"builder@{pub_ip}"
        log(f"VM {vm_name} ready ({pub_ip}); waiting for SSH")
        if not wait_until(lambda: subprocess.run([*ssh_cmd(key_path), host, "true"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0, timeout_s=180, interval_s=3):
            raise RuntimeError(f"SSH timeout on {host}")

        rsync_ssh = " ".join(ssh_cmd(key_path))
        ssh_exec(key_path, host, f"mkdir -p ~/rom-ci/devices/{shlex.quote(device)} ~/rom-ci/scripts")
        subprocess.run(["rsync", "-az", "-e", rsync_ssh, f"{ROOT_DIR / 'scripts'}/", f"{host}:~/rom-ci/scripts/"], check=True)
        subprocess.run(["rsync", "-az", "-e", rsync_ssh, f"{ROOT_DIR / 'devices' / device}/", f"{host}:~/rom-ci/devices/{device}/"], check=True)
        ssh_exec(key_path, host, "chmod +x ~/rom-ci/scripts/*.sh ~/rom-ci/scripts/*.py")
        remote_keys = stage_remote_secrets(key_path, host, upload_target)

        exports = [
            f"export DEVICE={shlex.quote(device)}",
            "export ROM_DIR=/mnt/build/rom-src ARTIFACT_DIR=/mnt/build/artifacts",
        ]
        if remote_keys:
            exports.append(f"export KEYS_DIR={shlex.quote(remote_keys)}")
        build_args = " ".join(
            shlex.quote(f"{k}={v}") for k in BUILD_FORWARD_KEYS if (v := os.environ.get(k))
        )

        upload_check = ""
        upload_run = ""
        if upload_target != "none":
            uploader = f"~/rom-ci/scripts/{UPLOAD_SCRIPTS[upload_target]}"
            upload_check = f"source ~/.upload.env\n{uploader} check\n"
            upload_run = f'{uploader} upload "$(cat "${{ARTIFACT_DIR}}/latest_release_dir.txt")"\nrm -f ~/.upload.env ~/.sf_ssh_key\n'

        remote_script = f"""#!/usr/bin/env bash
set -euo pipefail
cloud-init status --wait >/dev/null 2>&1 || true
{upload_check}
# Mount local NVMe / temp disk at /mnt/build
ROOT_DEV="$(lsblk -no PKNAME "$(findmnt -no SOURCE /)" | head -n1)"
RAW_DISKS=()
RAW_SIZES=()
while read -r dev size_b; do
  [[ "$dev" == "$ROOT_DEV" ]] && continue
  lsblk -no MOUNTPOINT "/dev/$dev" | grep -q '\\S' && continue
  (( size_b >= 200000000000 )) && {{ RAW_DISKS+=("/dev/$dev"); RAW_SIZES+=("$size_b"); }}
done < <(lsblk -bdno NAME,SIZE,TYPE | awk '$3=="disk"{{print $1, $2}}')

sudo mkdir -p /mnt/build
if (( ${{#RAW_DISKS[@]}} == 1 )) || {{ (( ${{#RAW_DISKS[@]}} > 1 )) && (( RAW_SIZES[0] >= 500000000000 )); }}; then
  sudo mkfs.ext4 -q -m 0 -F "${{RAW_DISKS[0]}}"
  sudo mount -o noatime "${{RAW_DISKS[0]}}" /mnt/build
elif (( ${{#RAW_DISKS[@]}} > 1 )); then
  sudo DEBIAN_FRONTEND=noninteractive apt-get update -qq
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends mdadm
  sudo mdadm --create /dev/md0 --level=0 --raid-devices="${{#RAW_DISKS[@]}}" --metadata=1.2 --run --force "${{RAW_DISKS[@]}}" </dev/null
  sudo mkfs.ext4 -q -m 0 -F /dev/md0
  sudo mount -o noatime /dev/md0 /mnt/build
fi
sudo chown builder:builder /mnt/build
AVAIL_GB="$(df -BG --output=avail /mnt/build | tail -n1 | tr -dc '0-9')"
echo "Build disk /mnt/build available: ${{AVAIL_GB}}G"
(( AVAIL_GB >= 350 )) || {{ echo "Error: /mnt/build has only ${{AVAIL_GB}}G free" >&2; exit 1; }}

sudo DEBIAN_FRONTEND=noninteractive apt-get update -qq
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq {APT_PACKAGES}
sudo curl -fsSL https://storage.googleapis.com/git-repo-downloads/repo -o /usr/local/bin/repo
sudo chmod a+rx /usr/local/bin/repo
git config --global user.name "rom-ci"
git config --global user.email "ci@localhost"
git config --global color.ui false
git lfs install
{chr(10).join(exports)}
~/rom-ci/scripts/build.sh {build_args}
{upload_run}"""
        ssh_exec(key_path, host, "cat > ~/run_ci_job.sh && chmod +x ~/run_ci_job.sh", remote_script.encode())
        ssh_exec(key_path, host, "rm -f ~/ci_job.exit; : > ~/ci_job.log; setsid bash -c '~/run_ci_job.sh > ~/ci_job.log 2>&1; printf \"%s\\n\" \"$?\" > ~/ci_job.exit' </dev/null >/dev/null 2>&1 &")
        time.sleep(2)
        return stream_job(key_path, host, sub, rg, vm_name)
    finally:
        if created:
            release_resources(sub, rg, vm_name, nic_name, pip_name)
            state_file.unlink(missing_ok=True)
        shutil.rmtree(tmp_dir, ignore_errors=True)


def main() -> None:
    ap = argparse.ArgumentParser(description="Azure Spot VM ROM CI")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run")
    p_run.add_argument("--device", default=os.environ.get("DEVICE", "paganic"))
    p_run.add_argument("--state-file", type=Path, default=Path(".azure_spot_state.json"))

    p_cln = sub.add_parser("cleanup")
    p_cln.add_argument("--state-file", type=Path, default=Path(".azure_spot_state.json"))
    p_cln.add_argument("--vm-name")
    p_cln.add_argument("--nic-name")
    p_cln.add_argument("--pip-name")

    p_prc = sub.add_parser("price")
    p_prc.add_argument("--device", default=os.environ.get("DEVICE", "paganic"))

    args = ap.parse_args()
    if args.cmd == "run":
        sys.exit(cmd_run(args.device, args.state_file))
    if args.cmd == "cleanup":
        cmd_cleanup(args.state_file, args.vm_name, args.nic_name, args.pip_name)
        return
    cmd_price(args.device)


if __name__ == "__main__":
    main()
