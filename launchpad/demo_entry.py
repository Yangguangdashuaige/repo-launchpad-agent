"""Bind a direct CLI demonstration to an executable file in the pinned checkout."""
import re
import json
import shlex
import tomllib
from pathlib import PurePosixPath

from .spec import require


RUNNERS = {".py": "python", ".sh": "sh", ".js": "node", ".mjs": "node", ".cjs": "node"}


def cargo_example(goal, source, *, minimal=False):
    """Run a selected conventional Cargo example with no sample arguments."""
    if goal.get("entry_kind") != "compiled" or goal.get("kind") != "cli" or goal.get("input"):
        return None
    path = PurePosixPath(goal.get("module_path", ""))
    if path.parent.name != "examples" or path.suffix != ".rs" or not re.fullmatch(r"[A-Za-z0-9_-]+", path.stem):
        return None
    manifest = path.parent.parent / "Cargo.toml"
    if not (source / manifest).is_file():
        return None
    if minimal:
        # Cargo resolves even dev/optional packages. A plain library can sometimes be compiled
        # with exactly the checked-out sources and standard library when the registry is offline.
        root = source / manifest.parent
        if (root/"build.rs").exists() or (source/manifest).stat().st_size > 131072:
            return None
        try:
            config = tomllib.loads((source/manifest).read_text(encoding="utf-8"))
            package, lib = config["package"], config.get("lib", {})
            crate = lib.get("name") or package["name"].replace("-", "_")
            edition = package.get("edition", "2015")
            file = root / lib.get("path", "src/lib.rs")
            sections = [config, *config.get("target", {}).values()]
            if any(not isinstance(v, dict) or v.get("optional") is not True
                   for section in sections for v in section.get("dependencies", {}).values()):
                return None
            if (package.get("build") or lib.get("proc-macro") or edition not in ("2015","2018","2021","2024")
                    or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", crate)
                    or not file.resolve().is_relative_to(root.resolve()) or not file.is_file()
                    or any(ex.get("name") == path.stem and ex.get("required-features") for ex in config.get("example", []))):
                return None
        except (KeyError, TypeError, AttributeError, ValueError, OSError):
            return None
        libfile = shlex.quote("/repo/" + file.resolve().relative_to(source.resolve()).as_posix())
        main = shlex.quote("/repo/" + path.as_posix())
        command = (f"set -eu\nrustc --edition {edition} --crate-name {crate} --crate-type rlib {libfile} "
                   f"-o /tmp/lib{crate}.rlib\nrustc --edition {edition} {main} --extern {crate}=/tmp/lib{crate}.rlib "
                   "-o /tmp/example\nexec /tmp/example")
        return {"runtime":"rust:1-slim", "script":command}
    # Cargo can create a lockfile. Keep it and all compiler outputs in the disposable filesystem.
    command = ("set -eu\nmkdir -p /tmp/project\ncp -R /repo/. /tmp/project/\n"
               "export CARGO_HOME=/tmp/cargo CARGO_TARGET_DIR=/tmp/target\n"
               "exec cargo run --offline --quiet --manifest-path " + shlex.quote("/tmp/project/" + str(manifest))
               + " --example " + shlex.quote(path.stem))
    return {"runtime": "rust:1-slim", "script": command}


def bind(goal, proposal, documents):
    path = proposal.get("entrypoint")
    kind = proposal.get("entry_kind")
    if kind:
        require(kind in ("cli", "library", "compiled"), "entry_kind 须为 cli、library 或 compiled。")
    if kind in ("library", "compiled"):
        module = proposal.get("module_path") or path or goal["source"]
        require(isinstance(module, str) and module in documents, "module_path 须指向已读取的仓库源码。")
        goal.update(entry_kind=kind, module_path=module)
        path = None
    # Older frozen goals can already identify the browser CLI as their source.
    source = goal["source"]
    code = documents.get(source, "")
    if not path and kind not in ("library", "compiled") and source.endswith(".py") and "playwright" in code and "__main__" in code and goal["kind"] == "png":
        path = source
    if path:
        require(isinstance(path, str) and path in documents and PurePosixPath(path).suffix in RUNNERS,
                "直接 CLI 使用已读取的 Python、Shell 或 Node 脚本。库函数用 entry_kind=library，编译示例用 compiled，并填写 module_path。")
        goal["entrypoint"] = path
        channel = proposal.get("input_mode")
        if channel is None and path.endswith(".py") and re.search(r"\b(?:input\s*\(|sys\.stdin\b)", documents[path]):
            channel = "stdin"
        if channel is not None:
            require(channel in ("none", "stdin", "file", "argv", "directory"), "input_mode 可选 none、stdin、file、argv 或 directory。")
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
    require(channel in (None, "none", "stdin", "file", "argv", "directory"),
            "输入方式可为 none、stdin、file、argv 或 directory。目录样例使用 {directory}。")
    if channel == "directory":
        args = ["{directory}" if a in ("/input", "/input/", "{input}") else a for a in args]
        require("{directory}" in args, "目录输入必须使用 {directory} 占位符。")
    if channel == "file":
        require("{input}" in args, "文件输入必须使用 {input} 占位符。")
    if channel == "argv":
        sample = goal.get("input")
        if sample and "{value}" not in args and args.count(sample) == 1:
            args = ["{value}" if a == sample else a for a in args]
        require("{value}" in args, "参数输入必须使用 {value} 占位符。")
    if goal["kind"] == "pptx":
        require("{output}" in args, "PPTX 输出参数须使用 {output}。")
    mapping = {"{input}": staged, "{directory}": "/tmp/launchpad-input"}
    if output:
        mapping["{output}"] = output
    argv = [*launcher, *(mapping.get(a, a) for a in args)]
    script = "set -eu\n"
    if "{input}" in args or channel in ("stdin", "argv", "directory"):
        script += 'src=/input/sample.txt\nif [ -f /input/user.txt ]; then src=/input/user.txt; fi\n'
    if "{input}" in args or channel == "directory":
        script += 'mkdir -p /tmp/launchpad-input\ncp "$src" ' + shlex.quote(staged) + "\n"
    if channel == "argv":
        # The sentinel preserves trailing newlines otherwise stripped by command substitution.
        script += 'value=$(cat "$src" && printf .)\nvalue=${value%.}\n'
    command = " ".join('"$value"' if channel == "argv" and a == "{value}" else shlex.quote(a) for a in argv)
    capture = recipe.get("output_mode")
    require(capture in (None, "inplace", "stdout"), "output_mode 可选 inplace 或 stdout。")
    if capture:
        require(goal["kind"] == "file" and "{output}" not in args, "文本捕获模式仅适用于未指定输出文件的 file 场景。")
    if channel == "stdin":
        command += ' < "$src"'
    if capture == "inplace":
        require(channel == "file" and "{input}" in args, "原地改写需要 file 输入及 {input} 参数。")
        target = shlex.quote(staged)
        # The original fixture stays read-only. Only publish a successful, changed regular file.
        return (script + command + "\n" + f'test -f {target} && test ! -L {target} || exit 1\n'
                + f'if cmp -s "$src" {target}; then echo "input file was unchanged" >&2; exit 1; else test "$?" = 1; fi\n'
                + f'exec cp {target} /tmp/result.txt'), argv
    if capture == "stdout":
        command += " > /tmp/result.txt"
    return script + "exec " + command, argv


def bind_package(goal, source):
    path = goal.get("entrypoint", "")
    if path.endswith((".js", ".mjs", ".cjs")):
        entry = source / path
        package = next((p for p in entry.parents if p.is_relative_to(source) and (p/"package.json").is_file()), None)
        if package is None or entry.stat().st_size > 8192 or (package/"package.json").stat().st_size > 131072:
            return
        try:
            manifest = json.loads((package/"package.json").read_text(encoding="utf-8"))
            code = entry.read_text(encoding="utf-8")
        except (ValueError, OSError):
            return
        scripts = manifest.get("scripts") if isinstance(manifest, dict) else None
        if not isinstance(scripts, dict) or not isinstance(scripts.get("build"), str):
            return
        for target in re.findall(r'''(?:\bimport\s+|\bfrom\s+|\brequire\(\s*)['"](\.{1,2}/[^'"]+\.m?js)['"]''', code):
            imported = (entry.parent/target).resolve()
            if imported.is_relative_to(package.resolve()) and not imported.exists():
                goal.update(npm_dir=package.relative_to(source).as_posix(), npm_dev=True, npm_build=True)
                break
        return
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
        if arg == "/tmp/launchpad-input":
            arg = "{directory}"
        elif arg.startswith("/tmp/launchpad-input/"):
            value["input_name"] = arg.rsplit("/", 1)[1]
            arg = "{input}"
        elif arg == output:
            arg = "{output}"
        value["entry_args"].append(arg)
    return value
