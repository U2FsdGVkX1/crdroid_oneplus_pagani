#!/usr/bin/env python3
"""Upload build artifacts to Cloudflare R2 via S3v4 multipart API (stdlib-only)."""
import concurrent.futures
import datetime as dt
import hashlib
import hmac
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

CHUNK_SIZE = int(os.environ.get("R2_CHUNK_MB", "64")) * 1024 * 1024
WORKERS = int(os.environ.get("R2_CONCURRENCY", "8"))


class R2Client:
    def __init__(self) -> None:
        self.account = _req_env("R2_ACCOUNT_ID")
        self.bucket = _req_env("R2_BUCKET")
        self.ak = _req_env("R2_ACCESS_KEY_ID")
        self.sk = _req_env("R2_SECRET_ACCESS_KEY")
        self.host = f"{self.account}.r2.cloudflarestorage.com"

    def request(self, method: str, key: str, params: dict[str, str] | None = None, body: bytes = b"") -> tuple[int, dict, bytes]:
        path = "/" + urllib.parse.quote(f"{self.bucket}/{key.lstrip('/')}", safe="/-_.~")
        query = "&".join(
            f"{urllib.parse.quote(k, safe='~')}={urllib.parse.quote(v, safe='~')}"
            for k, v in sorted((params or {}).items())
        )
        payload_hash = hashlib.sha256(body).hexdigest()

        for attempt in range(1, 4):
            now = dt.datetime.now(dt.timezone.utc)
            amz_date, date_stamp = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
            scope = f"{date_stamp}/auto/s3/aws4_request"
            canon_hdrs = f"host:{self.host}\nx-amz-content-sha256:{payload_hash}\nx-amz-date:{amz_date}\n"
            signed_hdrs = "host;x-amz-content-sha256;x-amz-date"
            canon_req = f"{method}\n{path}\n{query}\n{canon_hdrs}\n{signed_hdrs}\n{payload_hash}"
            sts = f"AWS4-HMAC-SHA256\n{amz_date}\n{scope}\n{hashlib.sha256(canon_req.encode()).hexdigest()}"
            sign = lambda k, m: hmac.new(k, m.encode(), hashlib.sha256).digest()
            k_sig = sign(sign(sign(sign(("AWS4" + self.sk).encode(), date_stamp), "auto"), "s3"), "aws4_request")
            sig = hmac.new(k_sig, sts.encode(), hashlib.sha256).hexdigest()

            url = f"https://{self.host}{path}" + (f"?{query}" if query else "")
            req = urllib.request.Request(
                url, data=body if method in ("PUT", "POST") else None, method=method,
                headers={
                    "Host": self.host,
                    "x-amz-content-sha256": payload_hash,
                    "x-amz-date": amz_date,
                    "Authorization": f"AWS4-HMAC-SHA256 Credential={self.ak}/{scope}, SignedHeaders={signed_hdrs}, Signature={sig}",
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=180) as resp:
                    return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
            except urllib.error.HTTPError as e:
                err_body = e.read()
                if e.code < 500 or attempt == 3:
                    raise RuntimeError(f"R2 {method} {key} HTTP {e.code}: {err_body.decode(errors='replace')[:300]}") from e
            except Exception:
                if attempt == 3:
                    raise
            time.sleep(2 * attempt)
        raise RuntimeError(f"R2 {method} {key} failed after retries")

    def upload_file(self, src: Path, key: str) -> None:
        size = src.stat().st_size
        t0 = time.monotonic()
        if size <= CHUNK_SIZE:
            self.request("PUT", key, body=src.read_bytes())
        else:
            self._upload_multipart(src, key, size)
        elapsed = max(time.monotonic() - t0, 0.01)
        mb = size / (1024 * 1024)
        print(f"Uploaded {src.name} ({mb:.1f} MiB in {elapsed:.1f}s, {mb / elapsed:.1f} MiB/s) -> {key}", flush=True)

    def _upload_multipart(self, src: Path, key: str, size: int) -> None:
        _, _, xml_bytes = self.request("POST", key, params={"uploads": ""})
        root = ET.fromstring(xml_bytes)
        uid_el = root.find("{*}UploadId")
        if uid_el is None or not uid_el.text:
            raise RuntimeError(f"missing UploadId in R2 response: {xml_bytes[:300]!r}")
        upload_id = uid_el.text

        parts_spec = [
            (idx + 1, off, min(CHUNK_SIZE, size - off))
            for idx, off in enumerate(range(0, size, CHUNK_SIZE))
        ]

        def _put_part(spec: tuple[int, int, int]) -> tuple[int, str]:
            part_num, offset, length = spec
            with src.open("rb") as f:
                f.seek(offset)
                chunk = f.read(length)
            _, hdrs, _ = self.request("PUT", key, params={"partNumber": str(part_num), "uploadId": upload_id}, body=chunk)
            return part_num, hdrs["etag"]

        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=WORKERS) as pool:
                etags = sorted(pool.map(_put_part, parts_spec))
            parts_xml = "".join(f"<Part><PartNumber>{n}</PartNumber><ETag>{e}</ETag></Part>" for n, e in etags)
            self.request("POST", key, params={"uploadId": upload_id}, body=f"<CompleteMultipartUpload>{parts_xml}</CompleteMultipartUpload>".encode())
        except Exception:
            try:
                self.request("DELETE", key, params={"uploadId": upload_id})
            except Exception:
                pass
            raise


def _req_env(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if not val:
        raise RuntimeError(f"{name} is required")
    return val


def main() -> None:
    if len(sys.argv) < 2 or sys.argv[1] not in ("check", "upload"):
        sys.exit(f"Usage: {sys.argv[0]} {{check|upload <release_dir>}}")
    r2 = R2Client()

    if sys.argv[1] == "check":
        probe = f".ci_probe_{os.getpid()}"
        r2.request("PUT", probe, body=b"ok\n")
        r2.request("DELETE", probe)
        print(f"R2 preflight check passed (bucket: {r2.bucket})", flush=True)
        return

    if len(sys.argv) < 3:
        sys.exit("Error: release_dir is required")
    release_dir = Path(sys.argv[2])
    files = sorted(p for p in release_dir.iterdir() if p.is_file())
    if not files:
        raise RuntimeError(f"no files found in {release_dir}")

    subdir = os.environ.get("UPLOAD_SUBDIR", "").strip().strip("/")
    prefix = subdir or f"{os.environ.get('DEVICE', 'rom')}/{release_dir.name}"
    for f in files:
        r2.upload_file(f, f"{prefix}/{f.name}")

    if pub := os.environ.get("R2_PUBLIC_URL", "").strip().rstrip("/"):
        print(f"Public URL: {pub}/{prefix}/", flush=True)


if __name__ == "__main__":
    main()
