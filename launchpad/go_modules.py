"""Prepare a bounded file GOPROXY from a pinned go.sum without executing repository code."""
import hashlib
import re
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import PureWindowsPath
import ntpath
from urllib.parse import quote, urlsplit

from .spec import LaunchError, require


class StorageRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        if target.scheme == "https" and target.netloc == "storage.googleapis.com" and target.path.startswith("/proxy-golang-org-prod/"):
            return super().redirect_request(req, fp, code, msg, headers, newurl)
        raise LaunchError("Go 模块镜像返回了未批准的重定向。")


def prepare(worker, module, stop):
    checksum = module / "go.sum"
    require(checksum.stat().st_size <= 160_000, "go.sum 超出单场景的依赖准备预算。")
    content = checksum.read_bytes()
    root = worker / ("go-proxy-" + hashlib.sha256(content).hexdigest()[:20])
    root.mkdir(exist_ok=True)
    root = root.resolve(strict=True)
    require(root.parent == worker.resolve(strict=True), "Go 缓存目录须位于任务工作区。")
    files = set()
    reserved = getattr(ntpath, "isreserved", lambda part: PureWindowsPath(part).is_reserved())
    for line in content.decode().splitlines():
        parts = line.split()
        if not parts:
            continue
        require(len(parts) == 3 and parts[2].startswith("h1:"), "go.sum 包含无法识别的校验记录。")
        name, revision = parts[:2]
        version = revision.removesuffix("/go.mod")
        components = name.split("/")
        require(len(components) <= 30 and all(re.fullmatch(r"[A-Za-z0-9~_+-][A-Za-z0-9._~+-]{0,90}", p)
                and not p.endswith(".") and not reserved(p) for p in components)
                and re.fullmatch(r"v[0-9][A-Za-z0-9.+-]{0,95}", version), "Go 模块名称或版本无效。")
        escaped = lambda value: re.sub("[A-Z]", lambda m: "!" + m[0].lower(), value)
        prefix = escaped(name) + "/@v/" + escaped(version)
        files.add(prefix + ".mod")
        if revision == version:
            files.update((prefix + ".info", prefix + ".zip"))
    require(len(files) <= 360, "固定依赖数量超过本轮 Go 模块准备预算。")
    # Resolve and create each parent once before concurrent downloads inspect the same directory.
    for parent in sorted({(root / relative).parent for relative in files}):
        require(parent.resolve().is_relative_to(root), "Go 缓存路径无效。")
        parent.mkdir(parents=True, exist_ok=True)
    lock = threading.Lock()
    remaining = 120 * 1024 * 1024
    deadline = time.monotonic() + 160

    def fetch(relative):
        nonlocal remaining
        stop()
        path = root / relative
        require(path.resolve().is_relative_to(root), "Go 缓存路径无效。")
        if path.is_file():
            with lock:
                remaining -= path.stat().st_size
                require(remaining >= 0, "Go 缓存超过大小限制。")
            return
        partial = path.with_suffix(path.suffix + ".partial")
        require(not partial.is_symlink() and partial.resolve().is_relative_to(root), "Go 缓存临时路径无效。")
        target = quote(relative, safe="/!+")
        for host in ("proxy.golang.org", "goproxy.cn"):
            try:
                opener = urllib.request.build_opener(StorageRedirect())
                with opener.open("https://" + host + "/" + target, timeout=12) as response, partial.open("wb") as out:
                    while chunk := response.read(128 * 1024):
                        stop()
                        with lock:
                            remaining -= len(chunk)
                            require(remaining >= 0, "Go 模块缓存超过 120 MiB。")
                            require(time.monotonic() < deadline, "Go 模块下载超时，已完成的文件保留在任务缓存中。")
                        out.write(chunk)
                partial.replace(path)
                return
            except (OSError, urllib.error.URLError):
                if host == "goproxy.cn":
                    return  # go mod download reports whether the missing object is actually required.
            finally:
                partial.unlink(missing_ok=True)

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(fetch, sorted(files)))
    return root
