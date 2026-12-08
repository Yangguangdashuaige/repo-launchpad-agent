"""Obtain and verify the narrow set of official release build inputs."""
import hashlib
import shutil
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from .spec import LaunchError, require
from .telemetry import observe


ORCA_ASSET = "orca-server-linux-x64.tar.gz"
ORCA_DOCS = ("README.md", "package.json", "docs/development.md",
             "docs/site/content/docs/first-session.mdx", "docs/site/content/docs/remote-servers.mdx",
             "docs/site/content/docs/cli/reference.mdx")
MAX_RELEASE = 150 * 1024 * 1024
MAX_WEB_RELEASE = 240 * 1024 * 1024
RELEASE_HOSTS = {"github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com"}


def allowed_url(url):
    try:
        value = urlsplit(url)
        return (value.scheme == "https" and value.hostname in RELEASE_HOSTS and value.port in {None, 443}
                and value.username is None and value.password is None and not value.fragment)
    except ValueError:
        return False


class GitHubReleaseRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        require(allowed_url(newurl), "官方发布包重定向到了未批准的地址。")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def digest(path, stop):
    sha = hashlib.sha256()
    with path.open("rb") as file:
        while data := file.read(1024 * 1024):
            stop()
            sha.update(data)
    return sha.hexdigest()


def prepare(entry, archive_dir, worker, stop):
    artifact = entry["release"]
    archive_dir.mkdir(parents=True, exist_ok=True)
    context = worker / "release-context"
    context.mkdir(exist_ok=True)
    copy_asset(entry["url"], artifact, archive_dir, context / ORCA_ASSET, stop)
    copy_asset(entry["url"], {**artifact["web"], "tag": artifact["tag"]}, archive_dir, context / "orca-web-source.deb", stop)
    shutil.copyfile(Path(__file__).with_name("orca-web.Dockerfile"), context / "Dockerfile")
    return context


def copy_asset(url, artifact, archive_dir, dest, stop):
    is_web = artifact["asset"].endswith(".deb")
    extension = ".deb" if is_web else ".tar.gz"
    size_limit = MAX_WEB_RELEASE if is_web else MAX_RELEASE
    stored = archive_dir / (artifact["sha256"] + extension)
    with observe("source.release", operation="web" if is_web else "headless") as span:
        if not stored.is_file() or stored.stat().st_size > size_limit or digest(stored, stop) != artifact["sha256"]:
            download(url, artifact, stored, stop, size_limit)
        else:
            span.add(reused_checkpoint=True)
        span.add(bytes=stored.stat().st_size)
        shutil.copyfile(stored, dest)


def download(url, artifact, target, stop, size_limit=MAX_RELEASE):
    uri = f"{url}/releases/download/{artifact['tag']}/{artifact['asset']}"
    require(allowed_url(uri), "未批准的官方发布包地址。")
    partial = target.with_name(f".{target.name}.{uuid.uuid4().hex}.part")
    sha, length = hashlib.sha256(), 0
    limit = time.monotonic() + 180
    request = urllib.request.Request(uri, headers={"User-Agent": "Repo-Launchpad/release-trial"})
    try:
        with urllib.request.build_opener(GitHubReleaseRedirect()).open(request, timeout=30) as response, partial.open("xb") as out:
            require(allowed_url(response.geturl()), "未批准的发布包响应地址。")
            while chunk := response.read(1024 * 1024):
                stop()
                length += len(chunk)
                require(length <= size_limit and time.monotonic() < limit, "官方发布包下载超过大小或时间限制。")
                sha.update(chunk)
                out.write(chunk)
        require(sha.hexdigest() == artifact["sha256"], "官方发布包 SHA-256 校验不通过。")
        partial.replace(target)
    except urllib.error.HTTPError as error:
        raise LaunchError(f"官方发布包下载返回 HTTP {error.code}。") from None
    except (urllib.error.URLError, TimeoutError) as error:
        raise LaunchError(f"官方发布包下载失败（{type(error).__name__}）。") from None
    finally:
        partial.unlink(missing_ok=True)
