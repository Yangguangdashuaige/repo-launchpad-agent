"""Discover a demonstration, run a task-specific recipe, and review captured evidence."""
import base64
import difflib
import hashlib
import json
import re
from urllib.parse import quote
from pathlib import PurePosixPath
from typing import TypedDict

from . import demo_entry, demo_tools, planning_evidence, replay
from .agents import ModelPayloadError, TransientModelError
from .demo_runtime import validate_recipe
from .demo_phases import PhaseFailure, attempts_used, budget
from .dependencies import activate_local
from .spec import Cancelled, LaunchError, require
from .telemetry import current, observe

activate_local()
from langgraph.graph import END, START, StateGraph
from langsmith import tracing_context


def text_field(value, limit):
    require(isinstance(value, str) and value.strip() and len(value) <= limit, "缺少有效文本或文本过长。")
    return value


def browser_steps(steps):
    require(isinstance(steps, list) and 1 <= len(steps) <= 6, "页面需要 1–6 个交互操作。")
    result = []
    for step in steps:
        require(isinstance(step, dict) and step.get("action") in ("fill", "press", "click"), "无效的页面操作。")
        action = {"action": step["action"], "selector": text_field(step.get("selector"), 300)}
        if step["action"] != "click":
            action["value"] = text_field(step.get("value"), 500)
        result.append(action)
    return result


def inspect_source(source):
    paths = sorted(p.relative_to(source).as_posix() for p in source.rglob("*") if p.is_file())
    def rank(path):
        name = path.lower().rsplit("/", 1)[-1]
        priority = 0 if name.startswith(("readme", "quickstart")) else 1 if (
            name in {"dockerfile", "app.py", "main.py", "requirements.txt", "package.json", "pyproject.toml",
                     "compose.yaml", "docker-compose.yml", "docker-compose.yaml", "go.mod"}) else 2
        return priority, path.count("/"), path
    environments = {p.rsplit("/", 1)[0] for p in paths if "/" in p and p.endswith("/pyvenv.cfg")}
    environments.update(p.split("/conda-meta/", 1)[0] for p in paths if "/conda-meta/" in p)
    ordered = sorted((p for p in paths if not {".git", "node_modules", "__pycache__"}.intersection(p.split("/"))
                      and not any(p.startswith(env + "/") for env in environments)), key=rank)
    documents = read_files(source, ordered[:12], paths)
    pages = [p for p in ordered if p.lower().endswith((".html", ".htm")) and (source / p).stat().st_size <= 2097152]
    pages.sort(key=lambda p: (not p.endswith(".bento.html") and not p.startswith(("demo/", "examples/", "tools/")),
                              not p.lower().endswith("/index.html"), p.count("/"), p))
    pages, templates = planning_evidence.html_entries(source, pages)
    package_roots = [str(PurePosixPath(p).parent) for p in ordered if PurePosixPath(p).name == "package.json"]
    options = planning_evidence.candidates(source, ordered, pages)
    for option in list(options.values())[:4]:
        path = option["path"]
        if path not in documents:
            documents.update(read_files(source, [path], paths))
    return {"paths": ordered[:400], "documents": documents, "listings": {}, "page_candidates": pages[:70], "entry_options": options,
            "server_templates": templates, "npm_package_roots": package_roots[:100]}


def repository_path(value):
    require(isinstance(value, str) and 0 < len(value) <= 500 and "\x00" not in value, "需要仓库相对文件路径。")
    path = PurePosixPath(value.replace("\\", "/").removeprefix("/repo/"))
    require(bool(path.parts) and not path.is_absolute() and ".." not in path.parts and ".git" not in path.parts
            and ":" not in str(path), "文件须位于固定提交的源码目录内。")
    return path.as_posix()


def read_files(source, requested, known):
    require(isinstance(requested, list) and 1 <= len(requested) <= 12 and all(
        isinstance(p, str) and len(p) <= 500 for p in requested), "read 需要 1–12 个仓库相对文件路径。")
    docs = {}
    for name in requested:
        name = repository_path(name)
        if name not in known:
            candidates = difflib.get_close_matches(name, known, n=3)
            raise LaunchError(f"固定提交没有文件 {name!r}，可选路径 {candidates}。也可直接依据已读取的 documents 作答。")
        path = source / name
        require(path.resolve().is_relative_to(source.resolve()) and not path.is_symlink(), "证据路径无效。")
        with path.open("rb") as stream:
            chunk = stream.read(4800)
            if path.stat().st_size > 4800 and path.suffix.lower() in (".py", ".js", ".mjs", ".html", ".sh"):
                stream.seek(-1600, 2)
                chunk = chunk[:3200] + b"\n... [excerpt] ...\n" + stream.read(1600)
        if b"\x00" not in chunk:
            docs[name] = chunk.decode("utf-8", "replace")
    return docs


def validate_goals(reply, evidence):
    goals = reply.get("goals") if isinstance(reply, dict) else None
    require(isinstance(goals, list) and 1 <= len(goals) <= 3, "需要一至三个独立演示场景。")
    result = []
    for g in goals:
        if isinstance(g, dict) and g.get("kind") == "browser":
            require(g.get("page") and isinstance(g.get("browser"), dict) and not g.get("requests"),
                    "浏览器场景须指定 page 和 browser，只能描述一个页面操作。")
            g = {**g, "kind": "http"}
        require(isinstance(g, dict) and g.get("kind") in ("cli", "file", "png", "http", "pptx"), "未知产物类型。")
        item = {k: text_field(g.get(k), limit) for k, limit in (
            ("title", 180), ("source", 300), ("quote", 500), ("expect", 650))}
        observed_page = evidence.get("inspected_pages", {}).get(item["source"], {})
        require(item["quote"] in evidence["documents"].get(item["source"], "") or
                item["source"] == g.get("page") and item["quote"] in observed_page.get("body", ""),
                "验收目标须引用已读取的源码，或同一页面实际可见的文本。")
        item["kind"] = g["kind"]
        if item["kind"] == "file" and re.search(r"pptx|PowerPoint", item["title"], re.I):
            require(g.get("text_output") is True and not re.search(r"导出|生成|export|create", item["title"], re.I),
                    "file 仅能交付 UTF-8 文本。演示导出 PowerPoint 应使用 pptx 并核验幻灯片正文。")
        demo_entry.bind(item, g, evidence["documents"])
        sample = g.get("input", "")
        require(isinstance(sample, str) and len(sample) <= 4000, "输入过长。")
        item["input"] = sample
        checks = g.get("checks", g.get("check"))
        if isinstance(checks, dict):
            checks = [checks]
        require(isinstance(checks, list) and 1 <= len(checks) <= 3,
                '每个 goal 的 checks 要用数组，例如生成 PNG 时写 "checks":[{"dimensions":[21,21]}]。')
        item["checks"] = []
        for check in checks:
            require(isinstance(check, dict) and len(check) == 1, "每个结果需要一个文本或 JSON 断言。")
            op, value = next(iter(check.items()))
            require(op == "dimensions" if item["kind"] == "png" else op in ("equals", "contains", "json_equals"), "未知断言。")
            if op == "dimensions":
                require(isinstance(value, list) and len(value) == 2 and all(type(v) is int and 0 < v <= 2048 for v in value),
                        "PNG 断言需要明确宽高。")
            elif op != "json_equals":
                text_field(value, 2048)
            item["checks"].append({op: value})
        if item["kind"] == "http":
            if g.get("page") or g.get("browser"):
                page = g.get("page")
                require(page not in evidence.get("server_templates", []),
                        "服务端模板需要真实应用渲染。请读取路由和启动入口，以 HTTP 请求验证用户操作。")
                inspection = evidence.get("inspected_pages", {}).get(page, {})
                require(inspection.get("controls"), "所选页面缺少可操作控件证据。"
                        + str(inspection.get("error", ""))[-300:] + f" 可选页面：{evidence.get('page_candidates', [])[:8]}")
                browser = g.get("browser")
                require(isinstance(browser, dict), "需要 browser 对象，包含 steps、selector、read。")
                supplied = {key: g[key] for key in ("selector", "read") if key in g}
                require(all(key not in browser or browser[key] == value for key, value in supplied.items()),
                        "页面读取字段在 goal 和 browser 中不一致，请统一 selector 和 read。")
                browser = {**supplied, **browser}
                missing = [key for key in ("steps", "selector", "read") if key not in browser]
                require(not missing, f"browser 缺少字段 {missing}。沿用原断言，只补齐这些字段。")
                read = {"innerText": "text", "inputValue": "value"}.get(str(browser["read"]), browser["read"])
                require(read in ("text", "value", "visibility"), "browser.read 须为 text、value 或 visibility。")
                check = item["checks"][0]
                op = "contains" if read == "text" else "equals"
                require(len(item["checks"]) == 1 and op in check, "页面 text 使用 contains，value 或 visibility 使用 equals。")
                if read == "visibility":
                    require(check[op] in ("visible", "hidden"), "可见性须验收 visible 或 hidden。")
                steps = browser_steps(browser.get("steps"))
                item.update(page=page, browser={"steps": steps, "selector": text_field(browser.get("selector"), 300),
                            "read": read, "expected": check[op]}, port=8000,
                            requests=[{"path": "/" + quote(page), "method": "GET", "status": 200}])
                require(replay.local_asset_path(item["requests"][0]["path"]), "页面入口路径过长。")
                result.append(item)
                continue
            port, requests = g.get("port"), g.get("requests")
            require(type(port) is int and 1 <= port <= 65535 and isinstance(requests, list)
                    and len(requests) == len(checks), "请求数须与断言数对应。")
            item.update(port=port, requests=[])
            for req in requests:
                require(isinstance(req, dict) and req.get("method") in ("GET", "POST") and
                        replay.local_asset_path(req.get("path")) and type(req.get("status")) is int and
                        200 <= req["status"] < 300, "HTTP 探测须是沙箱内的本地功能请求。")
                one = {k: req[k] for k in ("method", "path", "status")}
                if re.search(r"[{}<>]", one["path"]):
                    parts = one["path"].split("/")
                    fields = []
                    for i, part in enumerate(parts):
                        if re.search(r"[{}<>]", part):
                            match = re.fullmatch(r"(?:\{([A-Za-z_]\w{0,63})\}|<([A-Za-z_]\w{0,63})>)", part, re.ASCII)
                            require(match and item["requests"], "动态路径段须是上一条 JSON 响应的字段，如 /items/{id}。")
                            key = match[1] or match[2]
                            fields.append(key)
                            parts[i] = "{" + key + "}"
                    one.update(path="/".join(parts), path_fields=fields)
                if "until" in req:
                    wait = req["until"]
                    require(one["method"] == "GET" and isinstance(wait, dict) and len(wait) == 1
                            and all(re.fullmatch(r"[A-Za-z_]\w{0,63}", k, re.ASCII) and type(v) in (bool, int, str)
                                    and len(str(v)) <= 200 for k,v in wait.items()),
                            "until 仅用于 GET，填写一个 JSON 顶层字段及其最终值。")
                    one["until"] = dict(wait)
                if "body" in req:
                    require(isinstance(req["body"], str) and len(req["body"]) <= 4000, "请求体无效。")
                    one["body"] = req["body"]
                item["requests"].append(one)
        else:
            require(len(checks) == 1, "命令或文本文件只产生一个结果。")
        result.append(item)
    return result


def assertions(goal, rows):
    if len(rows) != len(goal["checks"]):
        return False
    for i, (row, check) in enumerate(zip(rows, goal["checks"])):
        output = row["output"]
        if not output or goal["kind"] == "http" and row["status"] != goal["requests"][i]["status"]:
            return False
        if goal["kind"] == "http":
            request = goal["requests"][i]
            try:
                if request.get("path_fields"):
                    previous = json.loads(rows[i - 1]["output"])
                    if not isinstance(previous, dict) or row.get("path") != demo_tools.bound_path(request, previous):
                        return False
                if request.get("until"):
                    obj = json.loads(output)
                    if not isinstance(obj, dict) or any(type(obj.get(k)) is not type(v) or obj[k] != v
                                                        for k, v in request["until"].items()):
                        return False
            except (ValueError, KeyError, TypeError):
                return False
        if goal.get("entrypoint") and row.get("invocation", {}).get("entrypoint") != goal["entrypoint"]:
            return False
        if goal.get("browser") and (row.get("actions") != len(goal["browser"]["steps"])
                                    or row.get("initial") == output):
            return False
        if goal.get("browser", {}).get("read") == "visibility" and {row.get("initial"), output} != {"visible", "hidden"}:
            return False
        if goal["kind"] == "pptx" and (not re.fullmatch(r"[0-9a-f]{64}", row.get("pptx_sha256", ""))
                                      or not row.get("slides")):
            return False
        if "contains" in check and check["contains"] not in output:
            return False
        if row.get("excerpt") and "contains" not in check:
            return False
        if "equals" in check and output.strip() != check["equals"].strip():
            return False
        if "dimensions" in check and row.get("dimensions") != check["dimensions"]:
            return False
        if "json_equals" in check:
            try:
                expected = check["json_equals"]
                if goal["kind"] == "http" and isinstance(expected, dict):
                    # Bind only identifiers actually consumed by an adjacent request.
                    expected = dict(expected)
                    for index in (i, i + 1):
                        if 0 < index < len(rows):
                            for field in goal["requests"][index].get("path_fields", []):
                                if expected.get(field) == "{" + field + "}":
                                    expected[field] = json.loads(rows[index - 1]["output"])[field]
                if json.dumps(json.loads(output), sort_keys=True) != json.dumps(expected, sort_keys=True):
                    return False
            except (ValueError, TypeError, KeyError):
                return False
    return True


class ProviderUnavailable(LaunchError):
    pass


class TransientUnavailable(ProviderUnavailable):
    pass


def ask(model, role, prompt, context, validate, *, repair=None, save_repair=None):
    repair = {} if repair is None else repair
    feedback = repair.get("correction", "")
    previous = {k: repair[k] for k in ("previous_proposal",) if k in repair}
    for attempt in range(3):
        try:
            inputs = context() if callable(context) else context
            answer = model.ask(role, prompt, {**inputs, **previous, "correction": feedback})
        except (ModelPayloadError, TransientModelError) as exc:
            if isinstance(exc, TransientModelError):
                if attempt == 2:
                    raise TransientUnavailable("模型服务重试后仍不可用。" + str(exc)) from exc
                timeout = getattr(model, "timeout", None)
                if "超时" in str(exc) and isinstance(timeout, (int, float)) and timeout < 150:
                    model.timeout = min(150, timeout + 30)
                notice = getattr(model, "on_retry", None)
                if notice:
                    notice("model", attempt + 1, str(exc))
            elif not feedback:
                feedback = str(exc)
            continue
        except LaunchError as exc:
            raise ProviderUnavailable(str(exc)) from exc
        try:
            if isinstance(answer, dict) and set(answer) == {"browser_patch"}:
                patch = answer["browser_patch"]
                original = previous.get("previous_proposal", {})
                goals = original.get("goals") if isinstance(original, dict) else None
                require(isinstance(goals, list) and isinstance(patch, dict) and type(patch.get("goal")) is int
                        and 0 <= patch["goal"] < len(goals), "browser_patch 须指定上一版场景的索引。")
                target = goals[patch["goal"]]
                fields = patch.get("browser")
                require(isinstance(target, dict) and target.get("kind") in ("http", "browser") and target.get("page")
                        and isinstance(fields, dict) and fields and set(fields) <= {"steps", "selector", "read"},
                        "只可修正上一版浏览器场景的 steps、selector、read。")
                old = target.get("browser")
                for key in fields.keys() & {"selector", "read"}:
                    target.pop(key, None)
                target["browser"] = {**(old if isinstance(old, dict) else {}), **fields}
                answer = original
            return validate(answer)
        except (Cancelled, ProviderUnavailable):
            raise
        except (LaunchError, TypeError, ValueError, KeyError) as exc:
            feedback = str(exc)
            if not isinstance(answer, dict) or "browser_patch" not in answer:
                previous = {"previous_proposal": answer} if len(json.dumps(answer)) <= 8000 else {}
            repair.clear()
            repair.update(previous, correction=feedback[:1800])
            if save_repair:
                save_repair()
    raise LaunchError("Agent 输出未通过校验：" + feedback)


DISCOVER = """Read the pinned source and choose one representative, locally reproducible user outcome by default.
entry_options contains candidate IDs tied to verified checkout paths. When an option fits, use entry_ref:"E1"
(with its actual ID) on the goal; the worker fills its entry path. Choose the behavior, sample and checks yourself.
Read a candidate's source to confirm the operation. You may choose another real entry or request more files.
Compose entries describe service topology: trace the user operation across required services when feasible, and
describe the scope actually tested. A declared console callable can be invoked through its real package API.
Cover independent explicit user requirements in separate goals. Prefer a real end-to-end action. Generate neutral
sample data or use bundled examples. Return {goals:[{title,source,quote,expect,kind,input,checks,port?,requests?}]}.
title and expect in Chinese. source is a supplied filename, quote a literal substring. input is the exact UTF-8 content
of /input/sample.txt. kind cli captures stdout, file captures /tmp/result.txt, http makes real local requests.
For slide export use kind pptx, /tmp/result.pptx, checking actual slide text. file is only UTF-8.
For an image-producing library prefer kind png, actual file /tmp/result.png, with "checks":[{"dimensions":[width,height]}].
Keep image under 72 KiB. Include the subject and operation in expect so the reviewer can inspect the real recipe.
Each check is {equals:string}, {contains:string}, or {json_equals:any}. CLI/file need exactly one check.
For textual exports verify a distinctive input-derived result. Only assert exact surrounding whitespace or delimiters
when the user's goal or the observed writer code calls for them.
For HTTP choose the project's actual port and requests [{method,path,status,body?:string}] and one corresponding
functional assertion per response. For counters observe at least two successive values. Assert business output, not
health/help/import success. Do not invent routes. The plan freezes the assertion before the implementation is written.
For create-then-read APIs, /items/{id} binds the exact top-level id in the preceding JSON response.
For an asynchronous status GET add "until":{"status":"complete"} using the actual field and value from source.
For a direct CLI declare input_mode stdin, file, or argv based on how it consumes the sample. For Node monorepos
identify the working package with package.json, provide npm_dir and npm_dev if a build tool is required.
When requirements are blank and the repository itself includes a representative runnable user-facing HTML app,
prefer interacting with that app. Request {inspect_page:"exact path from page_candidates"} to see its real controls.
server_templates require the actual backend. Read the routing code and plan a real HTTP request to its application.
Optionally include steps:[{action:"click",selector:"..."}] in an inspect_page request to explore a panel before selecting its output.
If a page has more controls, request the same page and steps with offset:20 or offset:40 to see the next selectors.
For an inspected app use kind http, page, browser:{steps:[{action:"fill"|"click"|"press",selector,value?}],
selector,read:"value"|"text"}, checks:[{equals:"changed field value"}] or [{contains:"changed text"}].
For a real UI state change such as entering or leaving a mode, use read:"visibility", a unique existing
state indicator selector and checks:[{equals:"hidden"}] or [{equals:"visible"}]. Its state must change.
On browser validation errors you can return {browser_patch:{goal:0,browser:{steps?,selector?,read?}}}
to repair only those fields of the preceding proposal. Preserve the user request and the expected business result.
Use unique actual Playwright selectors and measure the result in a different element from the input you filled.
For a complex UI an actual navigation, add-slide operation, or opening a functional panel and checking its
previously hidden contents is preferable to guessing generic input selectors. Use button[title^="..."] for titled controls.
Declare entry_kind "cli" only for an executable Python, Shell or Node script. A library uses entry_kind "library"
and a compiled example uses "compiled". For both use module_path (real source file), omit entrypoint, and let the
deployment agent call the public API or build the example offline in the language's official image.
For a CLI that processes a sample directory, use input_mode "directory" and input as one real file's content.
To scan an existing repository directory use a literal argument with input_mode "none".
For a direct repository CLI, read the executable and return entrypoint (exact file path). For Python Playwright
Chromium return capability:"chromium". For SDK usage cite the real module. Consider capability probe results before
choosing an optional scenario. Explicit requirements must survive an unavailable capability.
If you need to inspect other files first, return {read:[exact paths]} or {list:"relative/directory"}."""
IMPLEMENT = """Design or repair a disposable execution recipe from the evidence and prior diagnostic.
For goal.entrypoint use entry_args:[literal argv strings], optional input_name:"input.html", and omit script.
Use {input} for the staged sample, {output} for the captured file. You may also use existing /repo/... inputs.
For goal.capability chromium use runtime:"chromium": the matching Python Playwright and Chromium are installed.
Return {runtime:"python"|"chromium"|"node"|"go" or an official Docker Library image:tag with sh, packages:[PyPI wheel names, optional ==version],
services:[] or ["redis"] or up to three {alias,image:"official-name:tag",args:[strings],env:{literal demo values},
packages?:[wheel names for python:3.12-slim sidecars installed in /tmp/deps]}. If a service image is unavailable,
consider a real service binary distributed in a wheel running in a Python sidecar. For example redislite bundles
/tmp/deps/redislite/bin/redis-server. Fake/stub services cannot prove a real integration.
script:string, build_script?:string, npm_dir?:string,npm_dev?:boolean,go_dir?:string}. If compilation or asset
generation is necessary, put it in build_script. Its output files persist into script, its shell variables and cwd do
not. Only script produces accepted output. Use the reported stage and diagnostics when repairing.
For Go set go_dir to the module's relative directory:
the environment downloads go.sum-verified modules via the Go proxy before execution. For Node set npm_dir to "." or a package subdirectory.
Production dependencies are the default. Set npm_dev only when the project build requires it.
The environment installs with npm ci/install, public registry only and install scripts disabled, in an ephemeral copy.
script is POSIX sh running in the isolated container with cwd /repo (otherwise read-only checkout), writable
/tmp, PYTHONPATH=/repo:/repo/src:/tmp/deps, fixture at /input/sample.txt and optional user sample /input/user.txt.
Use a real repository CLI/module/server or a short SDK caller. Read the sample as appropriate. Never print an
expected answer or reimplement the product. For cli (including an SDK caller), emit the actual result to
stdout. For file, use the repository to produce /tmp/result.txt; for http,
start the actual project in the foreground on the specified port. Redis is reachable at hostname redis.
For png, produce the real /tmp/result.png via the library. Python wheels are installed before execution, do not pip install them in the script. There is no Internet during
execution. No host resources. You may request {read:[exact paths]} for more source, or return
{blocked:"sample", reason:Chinese text} only when an explicitly required user-specific non-secret input cannot be
generated. For an unavailable platform or other prerequisite return {unsupported:Chinese reason with evidence}.
For Python dependencies declare imports:[module names] for the third-party modules the script needs. They are
checked offline before the script starts. Use the recorded failure phase when repairing. Preflight errors need a corrected script. A dependency download
or installation failure happened before repository code ran: address those packages or the environment.
Try equivalent documented local modes and generated fixtures before declaring anything unavailable."""


def consult(model, role, prompt, context, source, evidence, validate, inspect_page=None, save_evidence=None, inspection_budget=4,
            *, repair=None, save_repair=None):
    known_files = None
    def observations():
        docs = evidence["documents"]
        goal = context.get("goal", {})
        names = [goal.get("source"), goal.get("entrypoint"), goal.get("module_path"), *list(docs)[:2], *reversed(docs)]
        selected = {}
        remaining = 16000
        for name in names:
            if name in docs and name not in selected and remaining > 0:
                selected[name] = docs[name][:remaining]
                remaining -= len(selected[name])
        return {**context, **evidence, "documents": selected,
                "paths": evidence.get("paths", [])[:120],
                "inspected_pages": planning_evidence.page_summaries(evidence.get("inspected_pages", {}))}
    def interpret(value):
        nonlocal known_files
        if isinstance(value, dict) and "inspect_page" in value and inspect_page:
            name = value["inspect_page"]
            require(isinstance(name, str) and name in evidence["page_candidates"],
                    f"请选择真实页面，可选路径包括 {evidence['page_candidates'][:12]}。")
            offset = value.get("offset", 0)
            require(type(offset) is int and 0 <= offset < 64, "控件 offset 须为 0 至 63 的整数。")
            probe = {"steps": browser_steps(value["steps"])} if "steps" in value else None
            cached = evidence.get("inspected_pages", {}).get(name, {})
            try:
                if cached.get("controls") and cached.get("probe_steps") == (probe or {}).get("steps", []):
                    info = dict(cached)
                else:
                    info = dict(inspect_page(source, name, probe), probe_steps=(probe or {}).get("steps", []))
            except Cancelled:
                raise
            except (LaunchError, replay.RuntimeFailure, OSError, ValueError) as exc:
                info = {"error": str(exc)[-500:]}
            return {"page": {name: {**info, "offset": offset}}}
        if isinstance(value, dict) and "list" in value:
            name = text_field(value["list"], 300)
            path = source / name
            require(not PurePosixPath(name).is_absolute() and not any(c in name for c in ("\\", ":")) and
                    ".." not in PurePosixPath(name).parts and path.resolve().is_relative_to(source.resolve())
                    and path.is_dir(), "需要固定提交中的相对子目录。")
            children = sorted(path.iterdir(), key=lambda p: (not p.is_dir(), p.name))[:100]
            listing = [p.relative_to(source).as_posix() + ("/" if p.is_dir() else "") for p in children]
            return {"listing": {name: listing}}
        if isinstance(value, dict) and "read" in value:
            if known_files is None:
                known_files = {p.relative_to(source).as_posix() for p in source.rglob("*") if p.is_file() and not p.is_symlink()}
            names = value["read"]
            if isinstance(names, list) and 1 <= len(names) <= 12 and all(isinstance(n, str) for n in names):
                names = [repository_path(n) for n in names]
                absent = [n for n in names if n not in known_files]
                if absent:
                    found = [n for n in names if n in known_files]
                    return {"read": read_files(source, found, known_files) if found else {},
                            "absent": {n[:300]: difflib.get_close_matches(n[:300], known_files, n=3) for n in absent}}
            return {"read": read_files(source, value["read"], known_files)}
        return {"answer": validate(value)}
    for _ in range(inspection_budget):
        reply = ask(model, role, prompt, observations, interpret, repair=repair, save_repair=save_repair)
        if "answer" in reply:
            return reply["answer"]
        if "listing" in reply:
            evidence["listings"].update(reply["listing"])
        elif "page" in reply:
            for name in reply["page"]:
                evidence.setdefault("inspected_pages", {}).pop(name, None)
            evidence.setdefault("inspected_pages", {}).update(reply["page"])
            evidence["documents"].update(read_files(source, list(reply["page"]), list(reply["page"])))
        else:
            if reply.get("absent"):
                evidence.setdefault("missing_paths", {}).update(reply["absent"])
            for name, content in reply["read"].items():
                evidence["documents"].pop(name, None)
                evidence["documents"][name] = content
        if save_evidence:
            save_evidence()
    def final():
        return {k: v for k, v in observations().items() if k not in {"listings", "paths"}}
    return ask(model, role, prompt + " Inspection complete. Return your final answer now using the observed documents/pages. "
               "Use the smallest functional sample and concise checks.", final, validate, repair=repair, save_repair=save_repair)


def recipe_or_condition(value, goal=None):
    require(isinstance(value, dict), "执行方案格式无效。")
    if value.get("blocked") == "sample":
        return {"blocked": "sample", "reason": text_field(value.get("reason"), 600)}
    if "unsupported" in value:
        return {"unsupported": text_field(value["unsupported"], 600)}
    goal = goal or {}
    if goal.get("capability"):
        require(value.get("runtime") == goal["capability"], "该场景需要运行环境 " + goal["capability"])
    if goal.get("entrypoint"):
        require("build_script" not in value, "固定 CLI 入口的构建由 Worker 管理。")
        script, argv = demo_entry.invocation(goal, value)
        recipe = validate_recipe({**value, **{k: goal[k] for k in ("npm_dir", "npm_dev", "npm_build") if k in goal}, "script": script})
        if goal.get("python_packages") and recipe["runtime"] in ("python", "chromium"):
            names = {re.split("[=~<>]", p)[0].lower().replace("_", "-") for p in recipe["packages"]}
            declared = [p for p in goal["python_packages"] if re.split("[=~<>]", p)[0].lower().replace("_", "-") not in names]
            recipe = validate_recipe({**recipe, "packages": [*recipe["packages"], *declared]})
        recipe.update(entrypoint=goal["entrypoint"], argv=argv)
        if value.get("output_mode"):
            recipe["output_mode"] = value["output_mode"]
        if goal.get("input_mode") or value.get("input_mode"):
            recipe["input_mode"] = goal.get("input_mode") or value["input_mode"]
        return recipe
    return validate_recipe(value)


def review(value):
    require(isinstance(value, dict) and type(value.get("passed")) is bool, "验收 Agent 需要给出明确结论。")
    return {"passed": value["passed"], "reason": text_field(value.get("reason"), 900)}


class VerifierUnavailable(LaunchError):
    """The verifier could not measure the artifact; retain it for review."""


class MeasurementMismatch(LaunchError):
    """The independent reader measured a value outside the frozen assertion."""


def verify_image(goal, observation, model, runtime, fixture, stop, previous_check=None):
    """Examine the captured bytes without the producer's source or process."""
    folder = fixture.parent / (fixture.name + "-review")
    folder.mkdir(exist_ok=True)
    empty = folder / "empty"
    empty.mkdir(exist_ok=True)
    (folder / "result.png").write_bytes(base64.b64decode(observation["png"], validate=True))
    user_sample = fixture / "user.txt"
    sample = (user_sample if user_sample.is_file() else fixture / "sample.txt").read_bytes()
    sample_hash = hashlib.sha256(sample).hexdigest()
    (folder / "sample.txt").write_bytes(sample)
    previous = ""
    # Re-run a previously successful independent reader on the new bytes, even
    # when the old producer failed provenance review. Never reuse its verdict.
    cached = None
    if (previous_check and previous_check.get("script") and
            (previous_check.get("sample_sha256") == sample_hash or
             not previous_check.get("sample_sha256") and not user_sample.is_file())):
        script = previous_check["script"]
        packages = previous_check.get("packages")
        if packages is None:  # Older checkpoints retained only the reader source.
            packages = [p for token, p in (("PIL", "pillow"), ("zxingcpp", "zxing-cpp")) if token in script]
        cached = validate_recipe({"runtime": "python", "script": script, "packages": packages})
    for attempt in range(2):
        stop()
        recipe = cached if attempt == 0 and cached else ask(model, "You are an independent acceptance agent.", """
Design a Python-based check for the actual PNG from another agent. Return {script:POSIX sh, packages:[wheel names]}.
The original project is absent. Read /input/result.png and /input/sample.txt. Use an independent reader. For codes,
decode the real image with zxing-cpp and pillow and compare the decoded value to the input. For other images
check a property relevant to the specific goal beyond width/height. For a measured mismatch print a final line
starting with MISMATCH: and the actual measurement, and exit zero. Reserve nonzero exit for checker errors. On success print
the measured property or decoded content. Do not generate a second image or echo the expected answer.""",
                     {"goal": goal, "last_error": previous},
                     lambda v: validate_recipe({"runtime": "python", "script": v["script"], "packages": v.get("packages", [])}))
        (folder / "run.sh").write_bytes(recipe["script"].replace("\r\n", "\n").encode())
        try:
            rows = runtime.execute(recipe, {"kind": "cli"}, empty, folder)
        except Cancelled:
            raise
        except (LaunchError, replay.RuntimeFailure, OSError) as exc:
            previous = str(exc)[-1200:]
        else:
            output = rows[0]["output"].strip()
            if not output:
                previous = "校验器退出成功但没有输出观测值。"
                continue
            if output.splitlines()[-1].startswith("MISMATCH:"):
                raise MeasurementMismatch("独立图像校验不符：" + output.splitlines()[-1][:1200])
            return {"script": recipe["script"], "packages": recipe["packages"], "observed": output[:2000],
                    "reused_reader": bool(cached and attempt == 0), "sha256": observation.get("sha256"),
                    "sample_sha256": sample_hash}
    raise VerifierUnavailable("独立校验器运行失败，已保留原图：" + previous)


class Step(TypedDict, total=False):
    recipe: dict
    rows: list
    status: str
    reason: str
    phase: str


def run_goal(goal, source, fixture, model, runtime, evidence, history, save, stop, checkpoint=None):
    parent = current()
    graph = StateGraph(Step)
    diagnoses = []
    checkpoint = {} if checkpoint is None else checkpoint
    start_attempts = len(history)
    goal_key = hashlib.sha256(json.dumps(goal, sort_keys=True).encode()).hexdigest()

    def dependencies(recipe):
        return (recipe.get("runtime"), sorted(recipe.get("packages", [])), recipe.get("npm_dir"),
                recipe.get("npm_dev", False), recipe.get("npm_build", False), recipe.get("go_dir"), recipe.get("services", []))

    def plan(_):
        stop()
        with observe("graph.demo_recipe", parent=parent) as span:
            pending = checkpoint.get("pending_wheel_recipe", {})
            if pending.get("goal") == goal_key:
                recipe = pending["recipe"]
                validate_recipe(recipe)
                span.add(reused_checkpoint=True)
                return {"recipe": recipe, "status": "run", "rows": [], "reason": ""}
            if goal.get("browser"):
                if history and history[-1].get("phase") == "execution":
                    return {"status": "exhausted", "reason": "相同页面操作已失败：" + history[-1]["reason"][-800:]}
                return {"recipe": {**validate_recipe({"runtime": "python", "script":
                    "exec python -I /opt/launchpad-tool.py static"}), "static_page": goal["page"]},
                    "status": "run", "rows": [], "reason": ""}
            earlier = checkpoint.get("previous_rounds", [])
            if not history and not earlier:
                example = demo_entry.cargo_example(goal, source)
                if example:
                    return {"recipe": validate_recipe(example), "status": "run", "rows": [], "reason": ""}
            recent = ((earlier[-1] if earlier else []) + history)[-3:]
            if (recent and recent[-1].get("retry_with_cache") and attempts_used(history, "environment") < 3
                    and (recent[-1].get("runtime_version") == runtime.revision or recent[-1].get("phase") == "dependency_download")):
                validate_recipe(recent[-1]["recipe"])
                return {"recipe": recent[-1]["recipe"], "status": "run", "rows": [], "reason": ""}
            if recent and "offline mode" in recent[-1].get("reason", ""):
                example = demo_entry.cargo_example(goal, source, minimal=True)
                if example and not any(a["recipe"].get("script") == example["script"] for a in recent):
                    return {"recipe": validate_recipe(example), "status": "run", "rows": [], "reason": ""}
            proposal = demo_entry.dependency_repair(goal, recent[-1]) if recent else None
            if proposal:
                repaired = recipe_or_condition(proposal, goal)
                if repaired != recent[-1]["recipe"] and not any(a["recipe"] == repaired for a in history):
                    return {"recipe": repaired, "status": "run", "rows": [], "reason": ""}
            if (history and not goal.get("entrypoint") and not goal.get("capability")
                    and not history[-1]["observed"] and history[-1].get("runtime_version") != runtime.revision):
                return {"recipe": validate_recipe(history[-1]["recipe"]), "status": "run", "rows": [], "reason": ""}
            prompt = IMPLEMENT
            if goal.get("entrypoint"):
                prompt = """Prepare the invocation of the frozen repository CLI in goal.entrypoint. Read its argument
parser if needed. Return {runtime,entry_args:[literal argv strings],input_mode,input_name,packages:[],npm_dir?,npm_dev?}.
For stdin use no input argument. For argv use {value}. For a sample directory use input_mode "directory" with
entry_args containing {directory}; it contains the frozen sample as sample.txt or input_name. For a literal path
use "none". For a Node monorepo declare the directory of the required
package.json and npm_dev:true when it needs build tooling. For pptx use {output}, the worker verifies Open XML.
For kind file, pass {output} only when the tool accepts an output path. If it rewrites its input,
use output_mode:"inplace", input_mode:"file", {input}, a representative filename extension, and any
documented switch for success on a change. If it writes the result to stdout, use output_mode:"stdout".
entry_args contains ONLY options/positional arguments after the interpreter and module/script. Check pyproject.toml
for real Python runtime/optional dependencies of the operation, and preserve required packages on repair.
For capability chromium
use runtime chromium, with Python Playwright and its matching browser already available. Use {input} and {output}
as individual argv strings for the staged sample and output file. Select an appropriate input filename extension.
Omit script: the worker directly invokes the repository entry. Do not implement another renderer. You can request
{read:[path]} or return {blocked:"sample",reason} or {unsupported:reason} if genuinely necessary."""
                recent = [{"phase": a.get("phase"), "reason": a["reason"][-900:], "observed": [],
                           "argv": a.get("recipe", {}).get("argv", []),
                           "packages": a.get("recipe", {}).get("packages", []),
                           "npm_dir": a.get("recipe", {}).get("npm_dir")} for a in recent]
            recipe = consult(model, "You are the deployment agent for an isolated demo.", prompt,
                             {"goal": goal, "previous_attempts": [
                                 {**h, "observed": [{k: v for k, v in r.items() if k != "png"}
                                                    for r in h["observed"]]} for h in recent],
                              "diagnoses": diagnoses,
                              "has_user_sample": (fixture / "user.txt").is_file()}, source, evidence,
                             lambda value: recipe_or_condition(value, goal))
            if "blocked" in recipe or "unsupported" in recipe:
                detail = recipe.get("reason") or recipe["unsupported"]
                with observe("graph.demo_blocker_review", parent=parent) as assessment:
                    verdict = ask(model, "You are the failure diagnosis agent.", """
Audit the proposed blocker against the fixed checkout and failed attempts. Look for example inputs, documented
local modes, official images, local services, wheels and npm packages, achievable without changing the goal.
Return {passed:true,reason:Chinese evidence} only if the obstacle is genuine. A user sample is only necessary
when explicitly requested by the user or intrinsically private; otherwise propose an alternative executable recipe
in {passed:false,reason:Chinese concrete next action}. Never ask for private credentials.""",
                                  {"goal": goal, "proposed": recipe, "documents": evidence["documents"],
                                   "diagnoses": diagnoses, "failures": [h["reason"] for h in history]}, review)
                    assessment.add(outcome=("sample_required" if "blocked" in recipe else "platform_limit")
                                   if verdict["passed"] else "alternative_found")
                if not verdict["passed"] and len(diagnoses) < 2:
                    diagnoses.append(verdict["reason"])
                    return {"status": "replan"}
                status = "blocked" if "blocked" in recipe and verdict["passed"] else "unsupported"
                return {"status": status, "reason": detail + " · " + verdict["reason"]}
            if any(r.get("recipe") == recipe and r.get("runtime_version") == runtime.revision
                   and budget(r.get("phase")) != "environment" for r in history):
                return {"status": "exhausted", "reason": "执行方案与已失败的尝试相同，未获得新证据。"}
            if len(history) > start_attempts:
                last = history[-1]
                if last.get("dependency_stalled") and dependencies(last["recipe"]) == dependencies(recipe):
                    checkpoint["dependency_paused"] = True
                    save()
                    raise TransientUnavailable("依赖获取方式与上次相同，下载超时且没有新增缓存。"
                                               "待包仓库可访问后继续。" + last["reason"][-400:])
            return {"recipe": recipe, "status": "run", "rows": [], "reason": "", "phase": ""}

    def execute(state):
        stop()
        with observe("graph.demo_execute", parent=parent) as span:
            span.add(input_mode=state["recipe"].get("input_mode"), kind=goal["kind"],
                     browser_actions=len(goal.get("browser", {}).get("steps", [])))
            (fixture / "run.sh").write_bytes(state["recipe"]["script"].replace("\r\n", "\n").encode())
            recipe = state["recipe"]
            if recipe.get("packages") or any(isinstance(s, dict) and s.get("packages") for s in recipe.get("services", [])):
                checkpoint["pending_wheel_recipe"] = {"goal": goal_key, "recipe": recipe}
                save()
            before = runtime.dependency_bytes()
            try:
                rows = runtime.execute(state["recipe"], goal, source, fixture)
            except Cancelled:
                raise
            except (replay.RuntimeFailure, LaunchError, OSError) as exc:
                checkpoint.pop("pending_wheel_recipe", None)
                stage = exc.phase if isinstance(exc, PhaseFailure) else "execution"
                reason = str(exc)[-2400:]
                span.result("error", phase=stage, reason_code="demo_" + stage)
                group = budget(stage)
                if group != "execution":
                    attempt = {"recipe": state["recipe"], "observed": [], "reason": reason, "phase": stage,
                               "passed": False, "images": dict(runtime.ids), "runtime_version": runtime.revision}
                    if stage in ("dependency_download", "dependency_install") and isinstance(before, int):
                        delta = max(0, runtime.dependency_bytes() - before)
                        attempt["cache_growth_bytes"] = delta
                        span.add(bytes=delta)
                        transient = any(word in reason.lower() for word in (
                            "timed out", "exceeded", "timeout", "econnreset", "eai_again", "connection reset",
                            "temporary failure in name resolution", "remotedisconnected", "下载超时"))
                        attempt["dependency_stalled"] = transient and delta == 0
                        attempt["retry_with_cache"] = transient and (delta > 0 or stage == "dependency_download")
                    history.append(attempt)
                    save()
                    if ((attempt.get("dependency_stalled") or stage == "dependency_download" and attempt.get("retry_with_cache"))
                            and attempts_used(history, group) >= 3):
                        checkpoint["dependency_paused"] = True
                        save()
                        raise TransientUnavailable("依赖获取持续超时，待包仓库可访问后继续。" + reason[-400:])
                    status = "exhausted" if attempts_used(history, group) >= 3 else "replan"
                    return {"rows": [], "reason": reason, "phase": stage, "status": status}
                return {"rows": [], "reason": reason, "phase": stage, "status": "review"}
            checkpoint.pop("pending_wheel_recipe", None)
            checkpoint["unreviewed"] = {"recipe": state["recipe"], "rows": rows, "reason": "",
                                        "images": dict(runtime.ids)}
            save()
            return {"rows": rows, "reason": "", "status": "review", "phase": "review"}

    def verify(state):
        stop()
        with observe("graph.demo_review", parent=parent) as span:
            rows = state.get("rows", [])
            passed = assertions(goal, rows)
            reason = state.get("reason") or "产物与预先固定的功能断言不符。"
            if passed and goal["kind"] == "png" and "verification" not in rows[0]:
                prior = next((obs["verification"] for batch in reversed([*checkpoint.get("previous_rounds", []), history])
                              for attempt in reversed(batch) for obs in attempt.get("observed", [])
                              if obs.get("verification", {}).get("observed")), None)
                try:
                    rows[0]["verification"] = verify_image(goal, rows[0], model, runtime, fixture, stop, prior)
                except (Cancelled, ProviderUnavailable):
                    raise
                except MeasurementMismatch as exc:
                    passed, reason = False, str(exc)
                except LaunchError as exc:
                    span.result("error", phase="review", reason_code="demo_verifier_unavailable")
                    return {"status": "exhausted", "reason": str(exc)}
                else:
                    save()
            if passed:
                documents = evidence["documents"]
                if goal.get("entrypoint"):
                    documents = {key: documents[key] for key in (goal["source"], goal["entrypoint"]) if key in documents}
                result = ask(model, "You are an independent acceptance agent.", """
Review the frozen goal, source evidence, actual recipe and captured outputs. Return {passed:boolean,reason:Chinese}.
Reject fabricated or hard-coded output, synthetic implementations, or a different capability. Check that data flows
through the actual repository code. State the observed result. Judge only this scenario.""",
                             {"goal": goal, "recipe": state["recipe"], "observed": [
                                 {k: v for k, v in r.items() if k != "png"} for r in rows],
                              "source": documents}, review)
                passed, reason = result["passed"], result["reason"]
            captured = checkpoint.pop("unreviewed", {})
            stage = state.get("phase") or "review"
            history.append({"recipe": state["recipe"], "observed": rows, "reason": reason, "passed": passed, "phase": stage,
                            "images": captured.get("images", dict(runtime.ids)), "runtime_version": runtime.revision})
            save()
            count = attempts_used(history, "execution")
            status = "passed" if passed else "exhausted" if count >= 3 else "retry"
            span.add(outcome=status, attempt=count, phase=stage)
            if not passed:
                span.result("error", reason_code="demo_evidence_rejected" if rows else "demo_runtime")
            return {"status": status, "reason": reason}

    graph.add_node("plan", plan)
    graph.add_node("execute", execute)
    graph.add_node("verify", verify)
    saved = checkpoint.get("unreviewed", {})
    if not saved and history and goal["kind"] == "png":
        last = history[-1]
        if (last.get("runtime_version") != runtime.revision and last["reason"].startswith("独立图像校验未通过")
                and assertions(goal, last["observed"])):
            saved = {"recipe": last["recipe"], "rows": last["observed"], "reason": "", "images": last["images"]}
            checkpoint["unreviewed"] = saved
            save()
    graph.add_edge(START, "verify" if saved else "plan")
    graph.add_conditional_edges("plan", lambda s: {"run": "execute", "replan": "plan"}.get(s["status"], END))
    graph.add_conditional_edges("execute", lambda s: {"replan": "plan", "review": "verify"}.get(s["status"], END))
    graph.add_conditional_edges("verify", lambda s: "plan" if s["status"] == "retry" else END)
    with tracing_context(enabled=False):
        return graph.compile().invoke(saved, {"recursion_limit": 40})


def demo_route(goal):
    if goal.get("browser"):
        return ("page", goal["page"], [(s["action"], s["selector"]) for s in goal["browser"]["steps"]])
    if goal.get("requests"):
        return ("http", [(r["method"], r["path"]) for r in goal["requests"]])
    return ("source", goal.get("entrypoint") or goal.get("module_path") or goal["source"])


def run(model, runtime, worker, requirement, memory, record, stop):
    rows = _run_scenarios(model, runtime, worker, requirement, memory, record, stop)
    goals = memory.get("demo_goals", [])
    if (requirement.strip() or not goals or memory.get("prior_demo_plan") or len(rows) != len(goals)
            or any(r.get("status") not in {"exhausted", "unsupported"} or r.get("unreviewed") for r in rows.values())):
        return rows
    # An empty request delegates the choice of showcase to research. Preserve the failed plan before replacing it.
    memory["prior_demo_plan"] = {"goals": memory.pop("demo_goals"), "results": memory.pop("demo_results")}
    record("core_planning")
    with observe("graph.demo_alternative", trigger="routes_exhausted"):
        return _run_scenarios(model, runtime, worker, requirement, memory, record, stop)


def _run_scenarios(model, runtime, worker, requirement, memory, record, stop):
    source = worker / "source"
    evidence = inspect_source(source)
    evidence["available_images"] = runtime.inventory()
    old_goals = memory.get("demo_goals", [])
    old_row = memory.get("demo_results", {}).get("1", {})
    previous = old_row.get("previous_rounds", [])
    if (not requirement.strip() and len(old_goals) == 1 and old_goals[0].get("browser") and previous
            and not old_row.get("attempts") and not memory.get("superseded_browser_goal") and not memory.get("prior_demo_plan")):
        memory["superseded_browser_goal"] = {"goal": old_goals[0], "result": old_row}
        del memory["demo_goals"], memory["demo_results"]
        record("core_planning")
    if "demo_goals" not in memory:
        record("core_planning")
        with observe("graph.demo_discovery"):
            saved = memory.get("research_evidence", {})
            repair = memory.setdefault("research_repair", {})
            reads = saved.get("read_steps", 3 if saved else 0)
            for filename in saved.get("files", []):
                evidence["documents"].update(read_files(source, [filename], {filename}))
            evidence["listings"].update(saved.get("listings", {}))
            evidence["inspected_pages"] = {name: info for name, info in saved.get("inspected_pages", {}).items()
                                           if name in evidence["page_candidates"] and info.get("controls")
                                           and saved.get("probe_revision") == runtime.revision}
            evidence["missing_paths"] = saved.get("missing_paths", {})
            def save_evidence():
                nonlocal reads
                reads += 1
                memory["research_evidence"] = {"files": list(evidence["documents"]), "listings": evidence["listings"],
                                               "inspected_pages": evidence["inspected_pages"], "read_steps": reads,
                                               "missing_paths": evidence["missing_paths"], "probe_revision": runtime.revision}
                record("core_planning")
            checkout_paths = None
            def validate(value):
                with observe("graph.demo_proposal") as span:
                    goals = validate_proposal(value)
                    span.add(response_items=len(goals), outcome="validated")
                    return goals

            def validate_proposal(value):
                nonlocal checkout_paths
                proposed = value.get("goals") if isinstance(value, dict) else None
                for raw in proposed if isinstance(proposed, list) and len(proposed) <= 3 else ():
                    if not isinstance(raw, dict):
                        continue
                    if "entry_ref" in raw:
                        ref = raw["entry_ref"]
                        options = evidence["entry_options"]
                        require(isinstance(ref, str) and ref in options, f"请选择实际的 entry_ref：{list(options)}")
                        option = options[ref]
                        kind, path = option["kind"], option["path"]
                        if kind in {"compiled", "library", "cli"}:
                            require(raw.get("entry_kind", kind) == kind, f"{ref} 的 entry_kind 是 {kind}。")
                            raw["entry_kind"] = kind
                        field = {"cli":"entrypoint", "library":"module_path", "compiled":"module_path", "page":"page"}.get(kind)
                        if field:
                            require(field not in raw or repository_path(raw[field]) == path, f"{ref} 对应 {path}。")
                            raw[field] = path
                        raw.setdefault("source", path)
                    for key in ("source", "entrypoint", "module_path", "page"):
                        if not raw.get(key):
                            continue
                        path = raw[key] = repository_path(raw[key])
                        if path not in evidence["documents"]:
                            known = evidence["paths"]
                            if path not in known:
                                if checkout_paths is None:
                                    checkout_paths = sorted(p.relative_to(source).as_posix() for p in source.rglob("*")
                                                            if p.is_file() and not p.is_symlink())
                                known = checkout_paths
                            try:
                                evidence["documents"].update(read_files(source, [path], known))
                            except LaunchError as exc:
                                raise LaunchError(f"{key}：{exc}") from exc
                    page = raw.get("page")
                    if isinstance(page, str) and page in evidence["page_candidates"] and page not in evidence["inspected_pages"]:
                        with observe("demo.inspect_controls"):
                            try:
                                info = runtime.inspect_page(source, page)
                            except (replay.RuntimeFailure, OSError) as exc:
                                info = {"error": str(exc)[-500:]}
                            evidence["inspected_pages"][page] = info
                            evidence["documents"].update(read_files(source, [page], [page]))
                            save_evidence()
                goals = validate_goals(value, evidence)
                prior = memory.get("prior_demo_plan", {}).get("goals", [])
                for goal in goals:
                    require(all(demo_route(goal) != demo_route(old) for old in prior),
                            "该入口已经用尽返工次数。请选择有源码依据的其他入口、页面操作或 API 路由。")
                for goal, raw in zip(goals, value["goals"]):
                    if goal.get("browser"):
                        try:
                            runtime.inspect_page(source, goal["page"], goal["browser"])
                        except replay.RuntimeFailure as exc:
                            failure = {"title": goal["title"], "page": goal["page"], "expected": goal["browser"]["expected"],
                                       "reason": str(exc)[-650:]}
                            failures = memory.setdefault("browser_trial_failures", [])
                            if failure not in failures and len(failures) < 12:
                                failures.append(failure)
                                record("core_planning")
                            hint = ("修正操作以满足原要求。" if requirement.strip() else
                                    "可另选有控件证据的功能，原预演结果将一并展示。")
                            raise LaunchError("页面预演未通过。" + hint + str(exc)[-650:]) from exc
                    path = goal.get("entrypoint", "")
                    if not path.endswith((".js", ".mjs", ".cjs")):
                        continue
                    package = raw.get("npm_dir")
                    if package is None:
                        hint = re.search(r"\b([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*)/node_modules\b",
                                         evidence["documents"].get(path, ""))
                        package = hint[1] if hint else None
                    if package is not None:
                        checked = validate_recipe({"runtime": "node", "script": "true", "npm_dir": package,
                                                   "npm_dev": raw.get("npm_dev", True)})
                        require((source / checked["npm_dir"] / "package.json").is_file(), "选定的依赖目录缺少 package.json。")
                        goal.update(npm_dir=checked["npm_dir"], npm_dev=checked.get("npm_dev", False))
                        if goal["kind"] == "pptx":
                            cache = memory.setdefault("node_environment_probes", {})
                            key = json.dumps([goal["npm_dir"], goal["npm_dev"], runtime.revision])
                            if key not in cache:
                                record("core_environment")
                                try:
                                    cache[key] = runtime.probe_node_package(source, goal["npm_dir"], goal["npm_dev"])
                                except (replay.RuntimeFailure, OSError, PhaseFailure) as exc:
                                    detail = "冻结前准备 npm 环境失败：" + str(exc)[-650:]
                                    if any(w in str(exc).lower() for w in ("timeout", "timed out", "exceeded", "econnreset", "eai_again")):
                                        raise TransientUnavailable(detail) from exc
                                    raise LaunchError(detail) from exc
                                save_evidence()
                return goals
            def discover():
                context = {"requirement": requirement, "prior_browser_error": str(
                           memory.get("superseded_browser_goal", {}).get("result", {}).get("reason", ""))[-650:]}
                prompt = DISCOVER
                if prior := memory.get("prior_demo_plan"):
                    context["failed_routes"] = [{"route": demo_route(g), "title": g["title"],
                        "reason": prior["results"][str(i)]["reason"][-650:]} for i, g in enumerate(prior["goals"], 1)]
                    prompt += ("\nThe original routes exhausted their budget. Select one different source-backed user feature "
                               "or documented example with a runnable entry and a meaningful observable result. "
                               "Retain the original scope in the report. Do not lower assertions to health/help/import.")
                return consult(model, "You are the repository research agent.", prompt, context,
                               source, evidence, validate, runtime.inspect_page, save_evidence, 4,
                               repair=repair, save_repair=lambda: record("core_planning"))
            try:
                goals = discover()
            except (Cancelled, ProviderUnavailable):
                raise
            except LaunchError as exc:
                pages = {p: info for p, info in evidence["inspected_pages"].items()
                         if info.get("controls") and info.get("body", "").strip()}
                if requirement.strip() or not pages:
                    raise
                memory["browser_planning_error"] = str(exc)[-800:]
                record("core_planning")
                # Quote an observed page and construct the contract around the action chosen by the agent.
                def browser_goal(proposal):
                    require(isinstance(proposal, dict), "需要页面操作对象。")
                    page = proposal.get("page")
                    require(isinstance(page, str) and page in pages, f"可选页面：{list(pages)[:12]}")
                    read = proposal.get("read")
                    require(read in ("text", "value", "visibility"), "read 可取 text、value 或 visibility。")
                    title = text_field(proposal.get("title"), 180)
                    expected = text_field(proposal.get("expected"), 650)
                    return validate({"goals": [{"title": title, "kind": "http", "source": page, "page": page,
                        "quote": pages[page]["body"].strip()[:120], "expect": title + " → " + expected[:350],
                        "browser": {"read": read, "steps": proposal.get("steps"), "selector": proposal.get("selector")},
                        "checks": [{"contains" if read == "text" else "equals": expected}]}]})
                with observe("demo.browser_replan"):
                    goals = ask(model, "You are the independent browser scenario planner.",
                        'Choose one observable user feature from these actual controls. Return ONLY '
                        '{page,title,steps:[{action,selector,value?}],selector,read:"text"|"value"|"visibility",expected}. '
                        'For visibility require a real before/after transition of an existing state indicator to hidden or visible. '
                        'Use the actual reachable selectors. Choose another genuine feature if the first cannot run. '
                        'Check a meaningful changed value or newly visible result. Title in Chinese.',
                        {"pages": planning_evidence.page_summaries(pages), "prior_error": str(exc)[-700:],
                         "failed_trials": memory.get("browser_trial_failures", [])[-3:]}, browser_goal)
            if any(g.get("capability") == "chromium" for g in goals):
                record("capability_probe")
                try:
                    image = runtime.image("chromium")
                except Cancelled:
                    raise
                except (LaunchError, replay.RuntimeFailure, OSError) as exc:
                    memory["capability_probe"] = {"chromium": {"available": False, "reason": str(exc)[-1000:]}}
                    evidence["capability_probe"] = memory["capability_probe"]
                    if not requirement.strip():
                        goals = discover()
                else:
                    memory["capability_probe"] = {"chromium": {"available": True, "image": image}}
            memory["demo_goals"] = goals
            memory.pop("research_repair", None)
        record("core_planned")
    outcomes = memory.setdefault("demo_results", {})
    for i, goal in enumerate(memory["demo_goals"]):
        stop()
        key = str(i + 1)
        row = outcomes.setdefault(key, {"attempts": []})
        if row.pop("dependency_paused", False) and row["attempts"]:
            row.setdefault("previous_rounds", []).append(row["attempts"])
            row["attempts"] = []
        if row.get("status") == "passed":
            continue
        for path in (goal.get("source"), goal.get("entrypoint"), goal.get("module_path")):
            if path and path not in evidence["documents"]:
                evidence["documents"].update(read_files(source, [path], {path}))
        demo_entry.bind(goal, goal, evidence["documents"])
        demo_entry.bind_package(goal, source)
        if row["attempts"] and row["attempts"][-1]["passed"]:
            row.update(status="passed", reason=row["attempts"][-1]["reason"])
            continue
        if (not row.get("unreviewed") and row["attempts"]
                and attempts_used(row["attempts"], budget(row["attempts"][-1].get("phase"))) >= 3):
            row.update(status="exhausted", reason=row["attempts"][-1]["reason"])
            continue
        fixture = worker / ("demo-input-" + key)
        fixture.mkdir(exist_ok=True)
        (fixture / "sample.txt").write_bytes(goal["input"].encode())
        row.pop("status", None)
        row.pop("reason", None)
        record("core_running")
        try:
            result = run_goal(goal, source, fixture, model, runtime, evidence, row["attempts"],
                              lambda: record("core_running"), stop, row)
        except (Cancelled, ProviderUnavailable):
            raise
        except LaunchError as exc:
            result = {"status": "exhausted", "reason": str(exc)[-1200:]}
        row.update(status=result["status"], reason=result["reason"])
        if row["status"] == "blocked":
            row["reason"] += " 请在窗口补充此场景所需的非敏感文本样例，然后继续。"
        record("core_reviewed")
    return outcomes
