"""Seed a Linux wheel cache from hash-verified public PyPI artifacts."""
import hashlib
import json
import re
import urllib.request
from urllib.parse import urlsplit

from .agents import NoRedirect


def seed(cache, requirements, architecture, stop, *, max_file_mb=32):
    # pip is a launcher prerequisite. Its vendored wheel parser understands
    # compound ABI/platform tags even on a Windows host preparing Linux inputs.
    try:
        from pip._vendor.packaging.tags import compatible_tags, cpython_tags
        from pip._vendor.packaging.utils import parse_wheel_filename
        from pip._vendor.packaging.version import Version
    except ImportError:
        return {}

    arch = {"amd64": "x86_64", "arm64": "aarch64"}.get(architecture)
    if arch is None:
        return {}
    platforms = [f"manylinux_2_{i}_{arch}" for i in range(28, 16, -1)] + [f"manylinux2014_{arch}"]
    if architecture == "amd64":
        platforms += ["manylinux2010_x86_64", "manylinux1_x86_64"]
    supported = list(cpython_tags((3, 12), ["cp312"], platforms)) + list(compatible_tags((3, 12), "cp312", platforms))
    ranks = {tag: i for i, tag in enumerate(supported)}
    opener = urllib.request.build_opener(NoRedirect())
    remaining = 96 * 1024 * 1024
    saved = {}
    for spec in requirements:
        stop()
        match = re.fullmatch(r"([a-zA-Z0-9._-]+)(?:==([a-zA-Z0-9.]+))?", spec)
        if not match:
            continue  # The Linux resolver handles ranges and transitive dependencies.
        name, version = match.groups()
        try:
            path = name + ("/" + version if version else "")
            with opener.open(f"https://pypi.org/pypi/{path}/json", timeout=8) as res:
                metadata = json.loads(res.read(4_000_000))
            choices = []
            for file in metadata["urls"]:
                filename = file["filename"]
                if file.get("yanked") or not re.fullmatch(r"[A-Za-z0-9_.+-]+\.whl", filename):
                    continue
                package, installed, _, tags = parse_wheel_filename(filename)
                if package != re.sub(r"[-_.]+", "-", name).lower() or installed != Version(metadata["info"]["version"]):
                    continue
                rank = min((ranks[t] for t in tags if t in ranks), default=None)
                if rank is not None:
                    choices.append((rank, filename, file))
            if not choices:
                continue
            _, filename, file = min(choices, key=lambda choice: choice[:2])
            url, size, expected = urlsplit(file["url"]), file["size"], file["digests"]["sha256"]
            if (url.scheme != "https" or url.netloc != "files.pythonhosted.org" or url.path.split("/")[-1] != filename
                    or not re.fullmatch("[a-f0-9]{64}", expected) or not 0 < size <= min(max_file_mb * 1024 * 1024, remaining)):
                continue
            dest = cache / filename
            if dest.is_file():
                with dest.open("rb") as existing:
                    if hashlib.file_digest(existing, "sha256").hexdigest() == expected:
                        saved[spec] = filename
                        continue
            partial = dest.with_suffix(".part")
            try:
                digest = hashlib.sha256()
                count = 0
                with opener.open(file["url"], timeout=15) as res, partial.open("wb") as stream:
                    while chunk := res.read(128 * 1024):
                        stop()
                        count += len(chunk)
                        remaining -= len(chunk)
                        if count > size or remaining < 0:
                            raise ValueError("Wheel exceeded declared size")
                        stream.write(chunk)
                        digest.update(chunk)
                if count == size and digest.hexdigest() == expected:
                    partial.replace(dest)
                    saved[spec] = filename
            finally:
                partial.unlink(missing_ok=True)
        except (OSError, ValueError, KeyError):
            continue  # The isolated Linux downloader is an independent fallback.
    return saved
