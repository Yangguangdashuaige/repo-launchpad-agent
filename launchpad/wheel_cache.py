"""Seed a Linux wheel cache from hash-verified public PyPI artifacts."""
import hashlib
import json
import re
import shutil
import ssl
import tempfile
import time
import urllib.error
import urllib.request
from http.client import IncompleteRead
from pathlib import Path
from urllib.parse import urlsplit

from .agents import NoRedirect
from .replay import command, RuntimeFailure
from .telemetry import observe


def digest_of(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def write_receipt(path, value):
    partial = path.with_suffix(".tmp")
    partial.write_text(json.dumps(value), encoding="utf-8")
    partial.replace(path)


def restore_seeds(cache):
    """Offer pip only complete downloads backed by a receipt from the registry."""
    hashes = {}
    for receipt in cache.glob("pin-*.json"):
        try:
            filename, digest = json.loads(receipt.read_text(encoding="utf-8"))
            if isinstance(filename, str) and isinstance(digest, str):
                hashes.setdefault(filename, set()).add(digest)
        except (ValueError, TypeError, OSError):
            continue
    for path in cache.glob("*.whl"):
        if path.is_symlink() or path.name not in hashes or digest_of(path) not in hashes[path.name]:
            path.unlink()


def complete(cache):
    try:
        manifest = json.loads((cache / ".ready").read_text(encoding="utf-8"))
        folder = cache / "resolved"
        if folder.is_symlink() or not isinstance(manifest, dict) or not manifest:
            return False
        files = list(folder.iterdir())
        return (set(manifest) == {p.name for p in files} and
                all(p.suffix == ".whl" and not p.is_symlink() and p.is_file() and
                    digest_of(p) == manifest[p.name] for p in files))
    except (OSError, ValueError):
        return False


def reusable(cache, receipt, limit):
    try:
        filename, expected = json.loads(receipt.read_text(encoding="utf-8"))
        if not re.fullmatch(r"[A-Za-z0-9_.+-]+\.whl", filename) or not re.fullmatch(r"[0-9a-f]{64}", expected):
            return None
        artifact = receipt.parent / filename
        if artifact.is_symlink() or artifact.stat().st_size > limit:
            return None
        with artifact.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                return None
        if artifact.parent != cache:
            partial = (cache / filename).with_suffix(".part")
            shutil.copyfile(artifact, partial)
            partial.replace(cache / filename)
            write_receipt(cache / receipt.name, [filename, expected])
        return filename
    except (ValueError, TypeError, OSError):
        return None


def missing_requirement(diagnostic):
    """Take a single registry requirement from the target pip resolver's missing-wheel diagnostic."""
    for pattern in (r"Could not find a version that satisfies the requirement ([^\s;]+)",
                    r"No matching distribution found for ([^\s;]+)"):
        match = re.search(pattern, diagnostic, re.I)
        if match:
            candidate = match[1]
            if (not diagnostic[match.end():].lstrip().startswith("@") and len(candidate) <= 240
                    and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.\-\[\],<>=!~*+]*", candidate)):
                return candidate
    return None


def read_public(opener, url, timeout, limit, consume, stop, *, allow_prefix=False):
    """Retry one idempotent public request, including body reads, within its original limits."""
    def fetch():
        with opener.open(url, timeout=timeout) as response:
            return consume(response)

    def alternate():
        curl = shutil.which("curl")
        if not curl:
            return fetch()
        target = urlsplit(url)
        if (target.scheme != "https" or target.netloc not in {"pypi.org", "files.pythonhosted.org"}
                or target.query or target.fragment):
            raise ValueError("Unexpected public registry URL")
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "response"
            args = [curl, "-q", "--globoff", "--fail", "--silent", "--proto", "=https", "--max-time", str(timeout),
                    "--max-filesize", str(limit), "--output", str(output), "--write-out", "%{http_code}"]
            if allow_prefix:
                args.extend(["--range", f"0-{limit - 1}"])
            with observe("demo.wheel_transport", mode="curl", operation=target.hostname):
                try:
                    status = command([*args, "--", url], timeout=timeout + 2, cancel=stop)
                except RuntimeFailure as exc:
                    raise OSError("Public registry transfer failed") from exc
                if status not in {"200", "206"} or output.stat().st_size > limit:
                    raise ValueError("Unexpected registry response")
                with output.open("rb") as response:
                    return consume(response)

    try:
        return fetch()
    except urllib.error.HTTPError as exc:
        if exc.code not in {408, 429, 500, 502, 503, 504}:
            raise
    except urllib.error.URLError as exc:
        if not isinstance(exc.reason, OSError) or isinstance(exc.reason, ssl.SSLCertVerificationError):
            raise
    except (TimeoutError, ConnectionError, ssl.SSLEOFError, IncompleteRead):
        pass
    stop()
    return alternate()


def registry_metadata(opener, name, constraint, stop=lambda: None):
    """Large project indexes can exceed the byte budget even for a tiny compatible wheel."""
    base = f"https://pypi.org/pypi/{name}"
    pin = re.fullmatch(r"==([A-Za-z0-9.+!-]+)", str(constraint))
    limit = 4_000_000

    def document(response):
        length = int(getattr(response, "headers", {}).get("Content-Length", 0))
        if length > limit:
            raise ValueError("Release exceeds metadata budget")
        data = response.read(limit + 1)
        if length and len(data) < length:
            raise IncompleteRead(data, length - len(data))
        if len(data) > limit:
            raise ValueError("Release exceeds metadata budget")
        return json.loads(data)

    def read_release(version):
        return read_public(opener, f"{base}/{version}/json", 8, limit, document, stop)

    if pin:
        return read_release(pin[1])

    def project(response):
        length = int(getattr(response, "headers", {}).get("Content-Length", 0))
        if 0 < length <= limit:
            return document(response)
        # PyPI puts info before releases. Decode just that object and close the large response.
        head = bytearray()
        info = None
        while len(head) < 256 * 1024:
            chunk = response.read(16 * 1024)
            if not chunk:
                return json.loads(head)
            head.extend(chunk)
            if not length and len(chunk) < 16 * 1024:
                try:
                    return json.loads(head)
                except json.JSONDecodeError:
                    pass
            text = head.decode("utf-8", errors="ignore")
            prefix = re.match(r'\s*\{\s*"info"\s*:\s*', text)
            if not prefix:
                break
            try:
                info, _ = json.JSONDecoder().raw_decode(text, prefix.end())
                break
            except json.JSONDecodeError:
                continue
        if not isinstance(info, dict):
            if not length:
                return json.loads(head + response.read(limit - len(head)))
            raise ValueError("Registry index exceeds metadata budget")
        version = info["version"]
        if not re.fullmatch(r"[A-Za-z0-9.+!-]{1,80}", version) or version not in constraint:
            if not length:
                return json.loads(head + response.read(limit - len(head)))
            raise ValueError("Latest release outside requested range")
        return version

    result = read_public(opener, base + "/json", 8, limit, project, stop, allow_prefix=True)
    return read_release(result) if isinstance(result, str) else result


def seed(cache, requirements, architecture, stop, *, max_file_mb=32, byte_budget=96 * 1024**2):
    # pip is a launcher prerequisite. Its vendored wheel parser understands
    # compound ABI/platform tags even on a Windows host preparing Linux inputs.
    try:
        from pip._vendor.packaging.tags import compatible_tags, cpython_tags
        from pip._vendor.packaging.utils import parse_wheel_filename
        from pip._vendor.packaging.version import Version
        from pip._vendor.packaging.requirements import Requirement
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
    remaining = byte_budget
    saved = {}
    for spec in requirements:
        stop()
        try:
            req = Requirement(spec)
        except ValueError:
            continue
        if req.url or req.marker:
            continue
        name, constraint = req.name, req.specifier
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
            metadata = registry_metadata(opener, name, constraint, stop)
            version = Version(metadata["info"]["version"])
            files = metadata["urls"]
            if version not in constraint:
                releases = metadata.get("releases", {})
                compatible = [v for v in constraint.filter(releases) if releases[v] and
                              any(f.get("packagetype") == "bdist_wheel" and not f.get("yanked") for f in releases[v])]
                if not compatible:
                    continue
                selected = max(compatible, key=Version)
                version, files = Version(selected), releases[selected]
            choices = []
            for file in files:
                filename = file["filename"]
                if file.get("yanked") or not re.fullmatch(r"[A-Za-z0-9_.+-]+\.whl", filename):
                    continue
                package, installed, _, tags = parse_wheel_filename(filename)
                if package != re.sub(r"[-_.]+", "-", name).lower() or installed != version:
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
                        write_receipt(cache / receipt, [filename, expected])
                        remaining -= size
                        continue
            partial = dest.with_suffix(".part")
            try:
                def download(res):
                    nonlocal remaining
                    digest = hashlib.sha256()
                    count = 0
                    with partial.open("wb") as stream:
                        while chunk := res.read(128 * 1024):
                            stop()
                            count += len(chunk)
                            remaining -= len(chunk)
                            if count > size or remaining < 0:
                                raise ValueError("Wheel exceeded declared size")
                            stream.write(chunk)
                            digest.update(chunk)
                    if count < size:
                        raise IncompleteRead(b"", size - count)
                    return count, digest.hexdigest()
                count, actual = read_public(opener, file["url"], 15, size, download, stop)
                if count == size and actual == expected:
                    partial.replace(dest)
                    saved[spec] = filename
                    write_receipt(cache / receipt, [filename, expected])
                    with observe("demo.wheel_artifact", artifact=filename, bytes=count,
                                 transfer_ms=round((time.monotonic() - started) * 1000)):
                        pass
            finally:
                partial.unlink(missing_ok=True)
        except (OSError, ValueError, KeyError, IncompleteRead) as exc:
            with observe("demo.wheel_lookup", artifact=name, error_type=type(exc).__name__,
                         reason_code="wheel_registry_read", outcome="unavailable"):
                pass
            continue  # The isolated Linux downloader is an independent fallback.
    return saved
