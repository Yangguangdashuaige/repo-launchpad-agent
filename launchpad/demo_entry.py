"""Bind a direct CLI demonstration to an executable file in the pinned checkout."""
import re
import shlex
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
    html = goal.get("input", "").lstrip().lower().startswith(("<!doctype html", "<html"))
    name = recipe.get("input_name", "input.html" if html else "sample.txt")
    require(isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", name),
            "input_name 须是一个简单文件名。")
    args = ["{input}" if a == "/input/sample.txt" else a for a in args]
    staged = "/tmp/launchpad-input/" + name
    output = {"png": "/tmp/result.png", "file": "/tmp/result.txt"}.get(goal["kind"])
    mapping = {"{input}": staged}
    if output:
        mapping["{output}"] = output
    argv = [RUNNERS[PurePosixPath(path).suffix], "/repo/" + path, *(mapping.get(a, a) for a in args)]
    script = "set -eu\n"
    if "{input}" in args:
        script += ('mkdir -p /tmp/launchpad-input\nsrc=/input/sample.txt\n'
                   'if [ -f /input/user.txt ]; then src=/input/user.txt; fi\ncp "$src" ' + shlex.quote(staged) + "\n")
    return script + "exec " + shlex.join(argv), argv
