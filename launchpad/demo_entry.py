"""Bind a direct CLI demonstration to an executable file in the pinned checkout."""
import re
import shlex
import tomllib
from pathlib import PurePosixPath

from .spec import require


RUNNERS = {".py": "python", ".sh": "sh", ".js": "node", ".mjs": "node", ".cjs": "node"}


def bind(goal, proposal, documents):
    path = proposal.get("entrypoint")
    # Older frozen goals can already identify the browser CLI as their source.
    source = goal["source"]
    code = documents.get(source, "")
    if not path and source.endswith(".py") and "playwright" in code and "__main__" in code and goal["kind"] == "png":
        path = source
    if path:
        require(isinstance(path, str) and path in documents and PurePosixPath(path).suffix in RUNNERS,
                "入口须是已读取的仓库 Python、Shell 或 Node 脚本。")
        goal["entrypoint"] = path
        channel = proposal.get("input_mode")
        if channel is None and path.endswith(".py") and re.search(r"\b(?:input\s*\(|sys\.stdin\b)", documents[path]):
            channel = "stdin"
        if channel is not None:
            require(channel in ("stdin", "file", "argv"), "input_mode 仅支持 stdin、file 或 argv。")
            goal["input_mode"] = channel
    capability = proposal.get("capability")
    if path and path.endswith(".py") and "playwright" in documents[path] and "chromium" in documents[path]:
        capability = "chromium"
    if capability:
        require(capability == "chromium", "未知沙箱能力。")
        goal["capability"] = capability


def invocation(goal, recipe):
    """Build the actual command from validated argv, never from a claimed script."""
    path = goal["entrypoint"]
    args = recipe.get("entry_args")
    require(isinstance(args, list) and len(args) <= 32 and all(
        isinstance(a, str) and len(a) <= 500 and "\x00" not in a for a in args),
        "请返回 entry_args 参数数组，执行器会直接调用已固定的仓库入口。")
    require(not recipe.get("script"), "已固定入口，请仅提供 entry_args，无需自行编写替代脚本。")
    launcher = [RUNNERS[PurePosixPath(path).suffix], "/repo/" + path]
    if goal.get("python_module"):
        launcher = ["python", "-m", goal["python_module"]]
    if args[:len(launcher)] == launcher:
        args = args[len(launcher):]
    html = goal.get("input", "").lstrip().lower().startswith(("<!doctype html", "<html"))
    name = recipe.get("input_name", "input.html" if html else "sample.txt")
    require(isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", name),
            "input_name 须是一个简单文件名。")
    args = ["{input}" if a == "/input/sample.txt" else a for a in args]
    staged = "/tmp/launchpad-input/" + name
    output = {"png": "/tmp/result.png", "file": "/tmp/result.txt", "pptx": "/tmp/result.pptx"}.get(goal["kind"])
    channel = goal.get("input_mode") or recipe.get("input_mode")
    require(channel in (None, "stdin", "file", "argv"), "无效的入口输入方式。")
    if channel == "file":
        require("{input}" in args, "文件输入必须使用 {input} 占位符。")
    if channel == "argv":
        require("{value}" in args, "参数输入必须使用 {value} 占位符。")
    if goal["kind"] == "pptx":
        require("{output}" in args, "PPTX 输出参数须使用 {output}。")
    mapping = {"{input}": staged}
    if output:
        mapping["{output}"] = output
    argv = [*launcher, *(mapping.get(a, a) for a in args)]
    script = "set -eu\n"
    if "{input}" in args or channel in ("stdin", "argv"):
        script += 'src=/input/sample.txt\nif [ -f /input/user.txt ]; then src=/input/user.txt; fi\n'
    if "{input}" in args:
        script += 'mkdir -p /tmp/launchpad-input\ncp "$src" ' + shlex.quote(staged) + "\n"
    if channel == "argv":
        # The sentinel preserves trailing newlines otherwise stripped by command substitution.
        script += 'value=$(cat "$src" && printf .)\nvalue=${value%.}\n'
    command = " ".join('"$value"' if channel == "argv" and a == "{value}" else shlex.quote(a) for a in argv)
    return script + "exec " + command + (' < "$src"' if channel == "stdin" else ""), argv


def bind_package(goal, source):
    path = goal.get("entrypoint", "")
    if not path.endswith(".py"):
        return
    file = source / path
    parent = file.parent
    segments = [file.stem]
    while parent != source and (parent / "__init__.py").is_file():
        segments.insert(0, parent.name)
        parent = parent.parent
    if len(segments) > 1 and all(s.isidentifier() for s in segments) and parent in (source, source / "src"):
        goal["python_module"] = ".".join(segments)
        manifest = source / "pyproject.toml"
        if manifest.is_file() and manifest.stat().st_size <= 128 * 1024:
            from .demo_runtime import PACKAGE
            try:
                with manifest.open("rb") as stream:
                    project = tomllib.load(stream).get("project", {})
                    dependencies = project.get("dependencies", []) if isinstance(project, dict) else []
            except (tomllib.TOMLDecodeError, UnicodeDecodeError):
                return
            if isinstance(dependencies, list) and len(dependencies) <= 12:
                goal["python_packages"] = []
                for item in dependencies:
                    if not isinstance(item, str):
                        continue
                    spec, _, marker = item.partition(";")
                    if marker:
                        # Wheel preparation targets CPython 3.12. Leave platform and complex markers to planning.
                        match = re.fullmatch(r"""\s*python_version\s*(<=|>=|<|>|==|!=)\s*['"](\d+)\.(\d+)['"]\s*""", marker)
                        if not match:
                            continue
                        target, version = (3, 12), (int(match[2]), int(match[3]))
                        if not {"<": target < version, ">": target > version, "==": target == version,
                                "<=": target <= version, ">=": target >= version, "!=": target != version}[match[1]]:
                            continue
                    if PACKAGE.fullmatch(spec.strip()):
                        goal["python_packages"].append(spec.strip())


def dependency_repair(goal, attempt):
    """Rebuild an existing bound invocation when its declared wheels were omitted."""
    old = attempt["recipe"]
    if (not goal.get("python_module") or attempt.get("phase") != "execution"
            or old.get("entrypoint") != goal.get("entrypoint")):
        return None
    def names(packages):
        return {re.split("[=~<>]", p)[0].lower().replace("-", "_") for p in packages}
    if not names(goal.get("python_packages", [])) - names(old.get("packages", [])):
        return None
    args = old["argv"]
    args = args[3:] if args[:2] == ["python", "-m"] else args[2:]
    value = {k: v for k, v in old.items() if k not in ("script", "argv", "entrypoint")}
    value["entry_args"] = []
    output = {"png": "/tmp/result.png", "file": "/tmp/result.txt", "pptx": "/tmp/result.pptx"}.get(goal["kind"])
    for arg in args:
        if arg.startswith("/tmp/launchpad-input/"):
            value["input_name"] = arg.rsplit("/", 1)[1]
            arg = "{input}"
        elif arg == output:
            arg = "{output}"
        value["entry_args"].append(arg)
    return value
