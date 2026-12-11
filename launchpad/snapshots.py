"""Acquire and cache fixed-commit archives of public GitHub repositories."""
import hashlib
import http.client
import re
import time
import urllib.error
import urllib.request
import zipfile

from . import replay
from .agents import NoRedirect
from .spec import Cancelled, LaunchError, repo_url, require
from .telemetry import current, observe


MAX_DOWNLOAD = 160 * 1024 * 1024
MAX_EXPANDED = 150 * 1024 * 1024


class SnapshotLimit(LaunchError):
    """The transport or extraction exceeded the whole-checkout budget."""


class SourceUnavailable(LaunchError):
    """Both whole-repository transports failed."""


def git_archive(entry, git_dir, archive, stop, *, fetch_timeout=150):
    replay.command(["git", "init", "--bare", str(git_dir)], cancel=stop)
    git = ["git", "-C", str(git_dir), "-c", "credential.helper=", "-c", "core.hooksPath=/dev/null",
           "-c", "protocol.file.allow=never", "-c", "http.followRedirects=false"]
    if entry.get("intake") == "public":
        git += ["-c", "core.autocrlf=false", "-c", "core.eol=lf"]
    actual = None
    if (git_dir / "FETCH_HEAD").is_file():
        try:
            actual = replay.command([*git, "rev-parse", "--verify", "FETCH_HEAD^{commit}"], cancel=stop)
        except replay.RuntimeFailure:
            pass
    if actual != entry["commit"]:
        replay.command([*git, "fetch", "--depth=1", "--no-tags", entry["url"] + ".git", entry["commit"]],
                       timeout=fetch_timeout, cancel=stop)
        actual = replay.command([*git, "rev-parse", "--verify", "FETCH_HEAD^{commit}"], cancel=stop)
    require(actual == entry["commit"], "Fetched commit does not match the pinned revision")
    files = []
    if "release" in entry:
        from .release import ORCA_DOCS
        listing = replay.command([*git, "ls-tree", "-r", "--name-only", actual, "--", *ORCA_DOCS], cancel=stop)
        files = [path for path in listing.splitlines() if path in ORCA_DOCS]
        require(files, "发布版本缺少可供调研的项目文档。")
    replay.command([*git, "archive", "--format=zip", f"--output={archive}", actual, *(["--", *files] if files else [])],
                   cancel=stop)


def download(entry, archive, stop):
    slug = repo_url(entry["url"]).split("/", 3)[-1]
    url = f"https://codeload.github.com/{slug}/zip/{entry['commit']}"
    opener = urllib.request.build_opener(NoRedirect())
    stop()
    deadline = time.monotonic() + 600  # Allow slow transfers; socket reads still time out on stalls.
    span = current()
    for attempt in range(2):
        stop()
        try:
            with opener.open(url, timeout=20) as response, archive.open("wb") as output:
                size = 0
                length = response.headers.get("Content-Length")
                if length is not None:
                    require(length.isdecimal(), "源码 ZIP 大小无效。")
                    if int(length) > MAX_DOWNLOAD:
                        raise SnapshotLimit("源码 ZIP 超过下载上限。")
                while chunk := response.read(256 * 1024):
                    stop()
                    size += len(chunk)
                    if span:
                        span.add(bytes=size, attempt=attempt + 1)
                    if size > MAX_DOWNLOAD:
                        raise SnapshotLimit("源码 ZIP 超过下载上限。")
                    require(time.monotonic() <= deadline, "源码 ZIP 下载超时。")
                    output.write(chunk)
                if length is not None and size != int(length):
                    raise ConnectionError("源码归档传输未完成。")
            break
        except urllib.error.HTTPError as exc:
            if attempt or exc.code not in {408, 429, 500, 502, 503, 504}:
                raise
        except (OSError, http.client.HTTPException):
            if attempt:
                raise
        require(time.monotonic() < deadline, "源码 ZIP 下载超时。")
    stop()


def digest(path, stop):
    if path.stat().st_size > MAX_DOWNLOAD:
        raise SnapshotLimit("源码 ZIP 超过大小限制。")
    value = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            stop()
            value.update(chunk)
    return value.hexdigest()


def extract(entry, archive, stage, kind, unpack, stop):
    commit = entry["commit"]
    prefix = ""
    with zipfile.ZipFile(archive) as content:
        require(content.comment == commit.encode("ascii"), "源码 ZIP 的提交标识与固定版本不一致。")
        if kind == "github":
            expected = repo_url(entry["url"]).rsplit("/", 1)[1] + "-" + commit
            entries = content.infolist()
            require(entries, "GitHub 源码 ZIP 为空。")
            prefix = entries[0].orig_filename.partition("/")[0] + "/"
            require(prefix.lower() == expected.lower() + "/", "GitHub 源码 ZIP 的仓库或提交目录不匹配。")
    unpack(archive, stage, omit_links=True, prefix=prefix, stop=stop)


def acquire(entry, root, git_dir, archive, stage, stop, unpack, clear_stage):
    commit = entry["commit"]
    require(re.fullmatch("[0-9a-f]{40}", commit), "源码下载需要完整的固定提交。")
    key = hashlib.sha256(repo_url(entry["url"]).encode()).hexdigest()
    cache = root / "source-cache" / "v1" / key / commit
    for cached in sorted(cache.glob("*.zip")):
        parts = cached.name.split(".")
        if len(parts) != 3 or parts[1] not in {"git", "github"} or not re.fullmatch("[a-f0-9]{64}", parts[0]):
            continue
        try:
            require(digest(cached, stop) == parts[0], "源码缓存校验失败。")
            extract(entry, cached, stage, parts[1], unpack, stop)
        except Cancelled:
            raise
        except (OSError, LaunchError, zipfile.BadZipFile):
            clear_stage()
        else:
            return "cache"
    try:
        git_archive(entry, git_dir, archive, stop, fetch_timeout=40)
        kind = "git"
    except replay.RuntimeFailure as git_error:
        stop()
        with observe("source.github_archive"):
            try:
                download(entry, archive, stop)
            except (Cancelled, SnapshotLimit):
                raise
            except (OSError, http.client.HTTPException, LaunchError) as exc:
                raise SourceUnavailable(f"获取固定提交失败。Git：{git_error}。GitHub 源码归档：{exc}") from None
        kind = "github"
    checksum = digest(archive, stop)
    extract(entry, archive, stage, kind, unpack, stop)
    # The job-local file and cache share a filesystem. Readers see only complete
    # archives; concurrent producers of identical bytes publish the same object.
    try:
        cache.mkdir(parents=True, exist_ok=True)
        archive.replace(cache / f"{checksum}.{kind}.zip")
    except OSError:
        pass  # The validated working copy remains usable when the cache is unavailable.
    return kind
