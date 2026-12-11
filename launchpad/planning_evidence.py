"""Find source-backed entry choices without importing or executing a checkout."""
import json
import re
from pathlib import PurePosixPath
import tomllib


def html_entries(root, paths):
    pages, templates = [], []
    # Look for render instructions, not bare {{...}} which also occurs in client-side apps.
    directive = re.compile(rb"{%-?\s*(?:extends|include|block|load|url|csrf_token)\b|{{\s*(?:url_for\(|\.\w+\s*}})|<\?php\s", re.I)
    for name in paths:
        path = root / name
        if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
            continue
        with path.open("rb") as stream:
            head = stream.read(16384)
        fragment = ("templates" in PurePosixPath(name).parts and
                    re.fullmatch(rb"\s*<(footer|header)\b.*?</\1>\s*", head, re.I | re.S))
        if directive.search(head) or fragment:
            if len(templates) < 24:
                templates.append(name)
        else:
            pages.append(name)
            if len(pages) == 70:
                break
    return pages, templates


def page_summaries(pages):
    """Keep exact selectors in the model view and full measurements in the checkpoint."""
    result = {}
    for name in list(pages)[-4:]:
        info = pages[name]
        row = {k: info[k] for k in ("title", "body", "result_ids", "error") if k in info}
        controls = info.get("controls", [])
        offset = info.get("offset", 0)
        row["controls"] = [{k: c[k] for k in ("selector", "tag", "type", "label", "reachable") if k in c}
                           for c in controls[offset:offset + 20] if isinstance(c, dict)]
        if len(controls) > 20:
            row["total_controls"] = len(controls)
            row["offset"] = offset
        result[name] = row
    return result


def _manifest(root, path):
    file = root / path
    if file.is_symlink() or not file.resolve().is_relative_to(root.resolve()):
        return {}
    try:
        with file.open("rb") as stream:
            raw = stream.read(65537)
        if len(raw) > 65536:
            return {}
        doc = (json.loads(raw) if path.endswith(".json") else tomllib.loads(raw.decode("utf-8")))
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def candidates(root, paths, pages):
    known = set(paths)
    choices = {}
    counts = {}
    def add(kind, path, evidence, detail):
        if counts.get(kind, 0) >= 4 or path not in known or len(path) > 300 or (kind, path) in choices:
            return
        file = root / path
        if file.is_symlink() or not file.resolve().is_relative_to(root.resolve()):
            return
        choices[kind, path] = dict(kind=kind, path=path, evidence=evidence, detail=detail[:150])
        counts[kind] = counts.get(kind, 0) + 1

    for page in pages[:3]:
        add("page", page, page, "HTML entry; inspect actual controls")
    manifests = sorted((p for p in paths if PurePosixPath(p).name in {"package.json", "pyproject.toml"}),
                       key=lambda p:(p.count("/"), p))
    for name in manifests[:16]:
        parent = PurePosixPath(name).parent
        doc = _manifest(root, name)
        if name.endswith("package.json"):
            bins = doc.get("bin")
            values = bins.values() if isinstance(bins, dict) else [bins]
            for target in values:
                if isinstance(target, str) and PurePosixPath(target).suffix in {".js", ".mjs", ".cjs"}:
                    add("cli", str(parent/target), name, "package.json bin")
            exports = doc.get("exports")
            if isinstance(exports, dict):
                exports = exports.get(".", exports)
            targets = [exports.get(k) for k in ("import", "require", "default")] if isinstance(exports, dict) else [exports]
            for target in [*targets, doc.get("main"), "index.js"]:
                if isinstance(target, str) and PurePosixPath(target).suffix in {".js", ".cjs", ".mjs"}:
                    add("library", str(parent/target), name, "Node package entry")
        else:
            project = doc.get("project")
            scripts = project.get("scripts") if isinstance(project, dict) else None
            for command, ref in (scripts.items() if isinstance(scripts, dict) else ()):
                if not isinstance(ref, str) or ":" not in ref:
                    continue
                module, _, function = ref.partition(":")
                stem = module.replace(".", "/")
                for prefix in ("src", "."):
                    for suffix in (".py", "/__init__.py"):
                        add("library", str(parent/prefix/(stem+suffix)), name, f"console script {command} calls {module}:{function}")
    for path in sorted(paths, key=lambda p:(p.count("/"), p)):
        p = PurePosixPath(path)
        if p.name == "__main__.py":
            add("cli", path, path, "Python module entry")
        elif p.name == "main.go" or (p.suffix == ".rs" and ("examples" in p.parts or p.name in {"main.rs", "lib.rs"})):
            add("compiled", path, path, "compiled source or example; check its build manifest")
        elif p.name in {"compose.yaml","compose.yml","docker-compose.yaml","docker-compose.yml"}:
            add("compose", path, path, "service topology; read this file before planning a multi-service flow")
    # Reserve room for each family in monorepos with many examples or frontends.
    families = {k:[v for (kind, _), v in choices.items() if kind == k][:4]
                for k in ("cli", "library", "compiled", "page", "compose")}
    ordered = [rows[i] for i in range(4) for rows in families.values() if i<len(rows)]
    return {f"E{i}": row for i,row in enumerate(ordered,1)}
