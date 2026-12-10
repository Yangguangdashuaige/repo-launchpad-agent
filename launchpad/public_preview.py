"""Acquire bounded public GitHub evidence, without cloning or running a project."""
import base64
import binascii
import json
import re
import urllib.error
import urllib.request
from urllib.parse import quote

from .agents import NoRedirect
from .spec import LaunchError, repo_url, require


SHA = re.compile(r"[0-9a-f]{40}")
MAX_FILE = 192 * 1024


def entry_for(entries, url):
    url = repo_url(url)
    return entries.get(url, {"name": url.split("/", 3)[-1], "url": url, "commit": "", "intake": "public"})


class PublicRepository:
    def __init__(self, url):
        self.url = repo_url(url)
        self.root = "https://api.github.com/repos/" + self.url.split("/", 3)[-1]
        self.opener = urllib.request.build_opener(NoRedirect())

    def _get(self, endpoint, limit, stop, *, optional=False):
        stop()
        request = urllib.request.Request(self.root + endpoint, headers={
            "Accept": "application/vnd.github+json", "User-Agent": "Repo-Launchpad-Preview"})
        try:
            with self.opener.open(request, timeout=12) as response:
                data = response.read(limit + 1)
            if len(data) > limit:
                if optional:
                    return {}
                raise LaunchError("GitHub 返回的数据超过预览上限。")
            value = json.loads(data)
            require(isinstance(value, dict), "GitHub 返回了无法识别的元数据。")
            return value
        except urllib.error.HTTPError as error:
            if optional and error.code in {403, 404, 429}:
                return {}
            if error.code == 404:
                raise LaunchError("找不到仓库，或仓库不是公开的。") from None
            if error.code in {403, 429}:
                raise LaunchError("GitHub 公共 API 暂时限流，请稍后重试。") from None
            # Do not silently follow renamed/moved repositories or redirect targets.
            raise LaunchError(f"GitHub 元数据请求返回 HTTP {error.code}。") from None
        except (OSError, ValueError) as error:
            if optional:
                return {}
            raise LaunchError(f"无法读取 GitHub 公共元数据（{type(error).__name__}）。") from None
        finally:
            stop()

    def pin(self, stop):
        metadata = self._get("", 128 * 1024, stop)
        require(metadata.get("private") is False and metadata.get("visibility", "public") == "public" and
                str(metadata.get("full_name", "")).lower() == self.url.split("/", 3)[-1],
                "仓库不是可访问的公开仓库，或地址已变更。")
        head = self._get("/commits/HEAD", 3 * 1024 * 1024, stop, optional=True)
        sha = head.get("sha", "")
        # Commit responses can be large when HEAD changes many files. Fall back to the small ref endpoint.
        branch = metadata.get("default_branch")
        if not (isinstance(sha, str) and SHA.fullmatch(sha)) and isinstance(branch, str) and branch:
            ref = self._get("/git/ref/heads/" + quote(branch, safe="/"), 32 * 1024, stop, optional=True)
            sha = (ref.get("object") or {}).get("sha", "")
        require(isinstance(sha, str) and SHA.fullmatch(sha), "无法固定默认分支提交。仓库可能为空，或 GitHub API 暂时不可用。")
        license_info = metadata.get("license") or {}
        return {"commit": sha, "size_kib": metadata.get("size", 0), "description": metadata.get("description") or "", "language": metadata.get("language") or "",
                "license": license_info.get("spdx_id") or ""}

    def file(self, endpoint, sha, stop):
        payload = self._get(endpoint + "?ref=" + sha, 384 * 1024, stop, optional=True)
        if payload.get("type") != "file" or payload.get("encoding") != "base64" or not isinstance(payload.get("path"), str):
            return None
        try:
            body = base64.b64decode("".join(payload["content"].split()), validate=True)
            if not body or len(body) > MAX_FILE or b"\x00" in body:
                return None
            return payload["path"], body.decode("utf-8-sig")
        except (KeyError, TypeError, ValueError, binascii.Error):
            return None

    def inspect(self, pinned, stop):
        sha = pinned["commit"]
        tree = self._get("/git/trees/" + sha, 384 * 1024, stop, optional=True)
        files = [v for v in tree.get("tree", []) if isinstance(v, dict) and isinstance(v.get("path"), str)]
        readme = self.file("/readme", sha, stop)
        root_index = next((item for item in files if item["path"] == "index.html" and item.get("type") == "blob"
                           and item.get("mode") == "100644"), None)
        static = self.file("/contents/index.html", sha, stop) if root_index else None
        package = next((item for item in files if item["path"] in {"package.json", "Cargo.toml", "pyproject.toml", "go.mod"}
                        and item.get("type") == "blob"), None)
        return {**pinned, "readme": readme, "static": static, "files": sorted(item["path"] for item in files)[:60],
                "package": package["path"] if package else ""}
