"""Bounded, read-only evidence from a pinned checkout."""
import re


def collect(source, entry, requirement):
    context = source / entry.get("context", ".")
    paths = [source / "README.md", context / "README.md", context / entry.get("dockerfile", "Dockerfile")]
    if "release" in entry:
        paths.extend(source / name for name in ("docs/site/content/docs/remote-servers.mdx",
                                                "docs/site/content/docs/cli/reference.mdx", "docs/development.md"))
    paths.extend(context / name for name in ("openapi.yaml", "openapi.json", "index.js", "src/index.js", "app.go",
                                              "main.go", "app.py", "main.py", "package.json", "pyproject.toml"))
    requested = set(re.findall(r"[a-zA-Z][a-zA-Z0-9_-]{2,}|\b\d{3}\b", requirement.lower()))
    keywords = ("listen", "port", "expose", "health", "response status", "status code", "status-code", "query", "environment")
    excerpts, ranked = {}, []
    for path in dict.fromkeys(paths):
        if not path.is_file() or not path.resolve().is_relative_to(source.resolve()):
            continue
        relative = path.relative_to(source).as_posix()
        with path.open("rb") as file:
            lines = file.read(120_000).decode("utf-8", "replace").splitlines()
        for start in range(0, len(lines), 10):
            end = min(start + 14, len(lines))
            text = "\n".join(lines[start:end])[:1_450]
            if not text.strip():
                continue
            label = f"{relative}:{start + 1}-{end}"
            lower = text.lower()
            bonus = 4 if "status code" in lower or "status-code" in lower else 0
            score = bonus + sum(word in lower for word in keywords) + 4 * sum(word in lower for word in requested)
            if start == 0 and len(excerpts) < 5:
                excerpts[label] = text
            if score:
                ranked.append((score, label, text))
    for _, label, text in sorted(ranked, key=lambda item: item[0], reverse=True):
        if len(excerpts) >= 16:
            break
        excerpts.setdefault(label, text)
    return excerpts
