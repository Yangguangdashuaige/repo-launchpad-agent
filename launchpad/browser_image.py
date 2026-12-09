"""Verified HTTPS fallback for the one pinned Microsoft browser image."""
import hashlib
import http.client
import json
import re
import tarfile
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

from .spec import require


REGISTRY = "https://mcr.microsoft.com/v2/playwright/python/"
CHUNK = 8 * 1024 * 1024


def hex_digest(digest):
    require(isinstance(digest, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", digest), "镜像摘要格式无效。")
    return digest[7:]


def manifest(digest):
    expected = hex_digest(digest)
    with urllib.request.urlopen(REGISTRY + "manifests/" + digest, timeout=20) as response:
        raw = response.read(1024 * 1024 + 1)
    require(len(raw) <= 1024 * 1024 and hashlib.sha256(raw).hexdigest() == expected, "浏览器镜像 manifest 校验失败。")
    return raw


def download_blob(folder, descriptor, stop):
    digest, size = descriptor["digest"], descriptor["size"]
    path = folder / hex_digest(digest)
    require(type(size) is int and 0 < size <= 1200 * 1024**2, "浏览器镜像层大小超限。")
    with path.open("wb") as dest:
        dest.truncate(size)

    def fetch(start):
        end = min(start + CHUNK, size) - 1
        url = REGISTRY + "blobs/" + digest
        if size > CHUNK:
            url += "?chunk=" + str(start)
        request = urllib.request.Request(url, headers={"Range": f"bytes={start}-{end}"} if size > CHUNK else {})
        for attempt in range(2):
            stop()
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    if size > CHUNK:
                        require(response.status == 206 and response.headers.get("Content-Range") ==
                                f"bytes {start}-{end}/{size}", "镜像分段响应不匹配。")
                    data = response.read(end - start + 2)
                if len(data) != end - start + 1:
                    raise OSError("镜像传输提前结束。")
                break
            except (OSError, http.client.HTTPException) as exc:
                if attempt:
                    raise OSError("官方镜像分段传输失败。") from exc
        stop()
        with path.open("r+b") as dest:
            dest.seek(start)
            dest.write(data)

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(fetch, range(0, size, CHUNK)))
    with path.open("rb") as file:
        require(hashlib.file_digest(file, "sha256").hexdigest() == digest[7:], "浏览器镜像层内容校验失败。")


def load(runtime, base):
    digest = base.partition("@")[2]
    arch = runtime.docker("version", "--format", "{{.Server.Arch}}")
    index = json.loads(manifest(digest))
    platform = next((m for m in index["manifests"] if m["platform"]["os"] == "linux"
                     and m["platform"]["architecture"] == arch), None)
    require(platform, "浏览器镜像不支持当前 Docker 架构。")
    raw = manifest(platform["digest"])
    content = json.loads(raw)
    parts = [content["config"], *content["layers"]]
    require(len(parts) <= 20 and sum(p["size"] for p in parts) <= 1800 * 1024**2, "浏览器镜像超出下载限额。")
    deadline = time.monotonic() + 600
    def stop():
        runtime.sandbox.cancel()
        require(time.monotonic() < deadline, "镜像 HTTPS 下载超时。")

    with TemporaryDirectory(dir=runtime.worker, prefix="browser-oci-") as tmp:
        root = Path(tmp)
        blobs = root / "blobs/sha256"
        blobs.mkdir(parents=True)
        (blobs / hex_digest(platform["digest"])).write_bytes(raw)
        for part in parts:
            download_blob(blobs, part, stop)
        # Load only the verified Linux platform, then resolve the pinned multi-arch index.
        ref = {"mediaType": platform["mediaType"], "digest": platform["digest"], "size": len(raw),
               "annotations": {"org.opencontainers.image.ref.name": "repo-launchpad/browser-base:" + platform["digest"][7:23]}}
        (root / "index.json").write_text(json.dumps({"schemaVersion": 2, "manifests": [ref]}), encoding="utf-8")
        (root / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}', encoding="utf-8")
        with tarfile.open(root / "base.tar", "w") as archive:
            for item in ("blobs", "index.json", "oci-layout"):
                stop()
                archive.add(root / item, arcname=item)
        runtime.docker("load", "-i", str(root / "base.tar"), timeout=180)
    runtime.docker("pull", base, timeout=60)
