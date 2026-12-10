"""Materialize a bounded selection of Git blobs from a fixed GitHub tree."""
import base64
import hashlib
import posixpath
import re
import zipfile
from html.parser import HTMLParser
from urllib.parse import unquote, urlsplit

from .public_preview import PublicRepository, SHA
from .snapshots import MAX_EXPANDED
from .spec import require


MAX_FILES = 64
MAX_FILE = 2 * 1024 * 1024
MAX_TOTAL = 12 * 1024 * 1024


class References(HTMLParser):
    def __init__(self):
        super().__init__()
        self.urls = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "link" and {"stylesheet", "modulepreload", "preload", "icon"}.intersection(values.get("rel", "").split()):
            self.urls.append(values.get("href"))
        if tag in {"img", "script", "source", "audio", "video", "iframe", "input"}:
            self.urls.append(values.get("src"))
        if tag in {"source", "img"}:
            self.urls.extend(v.strip().split()[0] for v in values.get("srcset", "").split(",") if v.strip())


def dependencies(name, data):
    ext = posixpath.splitext(name)[1].lower()
    if ext not in {".html", ".htm", ".css", ".js", ".mjs"}:
        return []
    code = data.decode("utf-8", "replace")
    refs = []
    if ext in {".html", ".htm"}:
        parser = References()
        parser.feed(code)
        refs += parser.urls
    refs += re.findall(r"""(?:url\(\s*|@import\s+)['"]?([^\s)'";]+)""", code)
    refs += re.findall(r"""(?:\bfrom\s*|\bimport\s*\(?\s*)['"](\.{1,2}/[^'"]+)['"]""", code)
    paths = []
    for ref in filter(None, refs):
        try:
            url = urlsplit(ref)
        except ValueError:
            continue
        if url.scheme or url.netloc or not url.path:
            continue
        path = posixpath.normpath(posixpath.join(posixpath.dirname(name), unquote(url.path))).lstrip("/")
        if not path.startswith("../"):
            paths.append(path)
    return paths


def acquire(entry, archive, stop, choose, *, only_if_large=False):
    client = PublicRepository(entry["url"])
    tree = client._get("/git/trees/" + entry["commit"] + "?recursive=1", 12 * 1024 * 1024, stop)
    nodes = tree.get("tree", [])
    files = {n["path"]: n for n in nodes if n.get("type") == "blob" and n.get("mode") in ("100644", "100755")
             and isinstance(n.get("path"), str) and SHA.fullmatch(n.get("sha", "")) and type(n.get("size")) is int}
    if only_if_large and not tree.get("truncated") and len(nodes) < 20000 and sum(n["size"] for n in files.values()) <= MAX_EXPANDED:
        return None
    candidates = [p for p, n in files.items() if 0 < n["size"] <= MAX_FILE]
    candidates.sort(key=lambda p: (0 if p.lower().endswith((".html", ".htm")) else 1 if
                    p.lower().endswith((".md", ".py", ".js", ".go", ".json", ".toml", ".sh")) else 2,
                    p.count("/"), p))
    offered = candidates[:500]
    require(offered, "固定提交未提供可按需读取的文件。")
    def validate(answer):
        paths = answer.get("paths") if isinstance(answer, dict) else None
        require(isinstance(paths, list) and 1 <= len(paths) <= 15 and all(isinstance(p, str) and p in offered for p in paths),
                "选择列表中的入口、依赖或说明文件，最多 15 个。")
        return paths
    queue = list(choose(offered, validate))
    readme = next((p for p in candidates if "/" not in p and p.lower().startswith("readme")), None)
    if readme:
        queue.append(readme)
    loaded = {}
    total = 0
    with zipfile.ZipFile(archive, "w") as output:
        for name in queue:
            if name in loaded:
                continue
            stop()
            n = files[name]
            size = n["size"]
            total += size
            require(len(loaded) < MAX_FILES and size <= MAX_FILE and total <= MAX_TOTAL, "最小示例及其资源超过按需取源预算。")
            blob = client._get("/git/blobs/" + n["sha"], 2 * size + 4096, stop)
            require(blob.get("encoding") == "base64", "Git blob 编码无效。")
            data = base64.b64decode("".join(blob["content"].split()), validate=True)
            digest = hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()
            require(len(data) == size and digest == n["sha"], "固定提交的文件大小或 Git blob SHA 不匹配。")
            loaded[name] = digest
            output.writestr(name, data)
            queue.extend(p for p in dependencies(name, data) if p in files and p not in queue)
    return {"files": loaded, "bytes": total, "commit": entry["commit"]}
