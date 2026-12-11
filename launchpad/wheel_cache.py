"""Seed a Linux wheel cache from hash-verified public PyPI artifacts."""
import hashlib
import json
import re
import shutil
import time
import urllib.request
from urllib.parse import urlsplit

from .agents import NoRedirect
from .telemetry import observe


def reusable(cache, receipt, limit):
    try:
        filename, expected = json.loads(receipt.read_text(encoding="utf-8"))
        if not re.fullmatch(r"[A-Za-z0-9_.+-]+\.whl", filename) or not re.fullmatch(r"[0-9a-f]{64}", expected):
            return None
        artifact = receipt.parent / filename
        if artifact.stat().st_size > limit:
            return None
        with artifact.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                return None
        if artifact.parent != cache:
            shutil.copyfile(artifact, cache / filename)
        return filename
    except (ValueError, TypeError, OSError):
        return None


def seed(cache, requirements, architecture, stop, *, max_file_mb=32):
    # pip is a launcher prerequisite. Its vendored wheel parser understands
    # compound ABI/platform tags even on a Windows host preparing Linux inputs.
    try:
        from pip._vendor.packaging.tags import compatible_tags, cpython_tags
        from pip._vendor.packaging.utils import parse_wheel_filename
        from pip._vendor.packaging.version import Version
        from pip._vendor.packaging.specifiers import SpecifierSet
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
        match = re.fullmatch(r"([a-zA-Z0-9._-]+)((?:==|>=|<=|~=)[a-zA-Z0-9.]+)?", spec)
        if not match:
            continue  # The Linux resolver handles ranges and transitive dependencies.
        name, constraint = match.groups()
        started = time.monotonic()
        receipt = "pin-" + hashlib.sha256((architecture + ":" + spec).encode()).hexdigest() + ".json"
        candidates = [cache / receipt]
        if cache.name.startswith("wheels-"):
            candidates.extend(p for p in cache.parent.glob("wheels-*/" + receipt) if p.parent != cache)
        cached = next((found for p in candidates if (found := reusable(cache, p, min(max_file_mb * 1024**2, remaining)))), None)
        if cached:
            saved[spec] = cached
            remaining -= (cache / cached).stat().st_size
            with observe("demo.wheel_artifact", artifact=cached, bytes=(cache / cached).stat().st_size, reused_checkpoint=True):
                pass
            continue
        try:
            path = name + ("/" + constraint[2:] if constraint and constraint.startswith("==") else "")
            with opener.open(f"https://pypi.org/pypi/{path}/json", timeout=8) as res:
                metadata = json.loads(res.read(4_000_000))
            if constraint and Version(metadata["info"]["version"]) not in SpecifierSet(constraint):
                continue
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
                        (cache / receipt).write_text(json.dumps([filename, expected]), encoding="utf-8")
                        remaining -= size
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
                    (cache / receipt).write_text(json.dumps([filename, expected]), encoding="utf-8")
                    with observe("demo.wheel_artifact", artifact=filename, bytes=count,
                                 transfer_ms=round((time.monotonic() - started) * 1000)):
                        pass
            finally:
                partial.unlink(missing_ok=True)
        except (OSError, ValueError, KeyError):
            continue  # The isolated Linux downloader is an independent fallback.
    return saved
