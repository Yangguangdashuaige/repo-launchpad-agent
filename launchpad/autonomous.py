"""Discover a demonstration, run a task-specific recipe, and review captured evidence."""
import base64
import difflib
import hashlib
import json
from pathlib import PurePosixPath
from typing import TypedDict

from . import demo_entry, replay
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
    ordered = sorted((p for p in paths if not {"node_modules", "__pycache__"}.intersection(p.split("/"))
                      and not any(p.startswith(env + "/") for env in environments)), key=rank)
    documents = read_files(source, ordered[:12], paths)
    return {"paths": ordered[:400], "documents": documents, "listings": {}}


def read_files(source, requested, known):
    require(isinstance(requested, list) and 1 <= len(requested) <= 12 and all(
        isinstance(p, str) and len(p) <= 500 for p in requested), "read 需要 1–12 个仓库相对文件路径。")
    docs = {}
    for name in requested:
        name = name.removeprefix("/repo/").removeprefix("./")
        if name not in known:
            candidates = difflib.get_close_matches(name, known, n=3)
            raise LaunchError(f"固定提交没有文件 {name!r}，可选路径 {candidates}。也可直接依据已读取的 documents 作答。")
        path = source / name
        require(path.resolve().is_relative_to(source.resolve()) and not path.is_symlink(), "证据路径无效。")
        with path.open("rb") as stream:
            chunk = stream.read(4800)
        if b"\x00" not in chunk:
            docs[name] = chunk.decode("utf-8", "replace")
    return docs


def validate_goals(reply, evidence):
    goals = reply.get("goals") if isinstance(reply, dict) else None
    require(isinstance(goals, list) and 1 <= len(goals) <= 3, "需要一至三个独立演示场景。")
    result = []
    for g in goals:
        require(isinstance(g, dict) and g.get("kind") in ("cli", "file", "png", "http"), "未知产物类型。")
        item = {k: text_field(g.get(k), limit) for k, limit in (
            ("title", 180), ("source", 300), ("quote", 500), ("expect", 650))}
        require(item["quote"] in evidence["documents"].get(item["source"], ""), "验收目标须引用实际读取的项目文件。")
        item["kind"] = g["kind"]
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
            port, requests = g.get("port"), g.get("requests")
            require(type(port) is int and 1 <= port <= 65535 and isinstance(requests, list)
                    and len(requests) == len(checks), "请求数须与断言数对应。")
            item.update(port=port, requests=[])
            for req in requests:
                require(isinstance(req, dict) and req.get("method") in ("GET", "POST") and
                        replay.local_asset_path(req.get("path")) and type(req.get("status")) is int and
                        200 <= req["status"] < 300, "HTTP 探测须是沙箱内的本地功能请求。")
                one = {k: req[k] for k in ("method", "path", "status")}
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
        if goal.get("entrypoint") and row.get("invocation", {}).get("entrypoint") != goal["entrypoint"]:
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
                if json.dumps(json.loads(output), sort_keys=True) != json.dumps(check["json_equals"], sort_keys=True):
                    return False
            except ValueError:
                return False
    return True


class ProviderUnavailable(LaunchError):
    pass


class TransientUnavailable(ProviderUnavailable):
    pass


def ask(model, role, prompt, context, validate):
    feedback = ""
    for attempt in range(3):
        try:
            answer = model.ask(role, prompt, {**context, "correction": feedback})
        except (ModelPayloadError, TransientModelError) as exc:
            feedback = str(exc)
            if isinstance(exc, TransientModelError):
                if attempt == 2:
                    raise TransientUnavailable(feedback) from exc
                notice = getattr(model, "on_retry", None)
                if notice:
                    notice("model", attempt + 1, feedback)
            continue
        except LaunchError as exc:
            raise ProviderUnavailable(str(exc)) from exc
        try:
            return validate(answer)
        except (LaunchError, TypeError, ValueError, KeyError) as exc:
            feedback = str(exc)
    raise LaunchError("Agent 输出未通过校验：" + feedback)


DISCOVER = """Read the pinned source and choose one representative, locally reproducible user outcome by default.
Cover independent explicit user requirements in separate goals. Prefer a real end-to-end action. Generate neutral
sample data or use bundled examples. Return {goals:[{title,source,quote,expect,kind,input,checks,port?,requests?}]}.
title and expect in Chinese. source is a supplied filename, quote a literal substring. input is the exact UTF-8 content
of /input/sample.txt. kind cli captures stdout, file captures /tmp/result.txt, http makes real local requests.
For an image-producing library prefer kind png, actual file /tmp/result.png, with "checks":[{"dimensions":[width,height]}].
Keep image under 72 KiB. Include the subject and operation in expect so the reviewer can inspect the real recipe.
Each check is {equals:string}, {contains:string}, or {json_equals:any}. CLI/file need exactly one check.
For HTTP choose the project's actual port and requests [{method,path,status,body?:string}] and one corresponding
functional assertion per response. For counters observe at least two successive values. Assert business output, not
health/help/import success. Do not invent routes. The plan freezes the assertion before the implementation is written.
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
script:string, npm_dir?:string,npm_dev?:boolean,go_dir?:string}. For Go set go_dir to the module's relative directory:
the environment downloads go.sum-verified modules via the Go proxy before execution. For Node set npm_dir to "." or a package subdirectory.
Production dependencies are the default. Set npm_dev only when the project build requires it.
The environment installs with npm ci/install, public registry only and install scripts disabled, in an ephemeral copy.
script is POSIX sh running in the isolated container with cwd /repo (otherwise read-only checkout), writable
/tmp, PYTHONPATH=/repo:/repo/src:/tmp/deps, fixture at /input/sample.txt and optional user sample /input/user.txt.
Use a real repository CLI/module/server or a short SDK caller. Read the sample as appropriate. Never print an
expected answer or reimplement the product. For file, use the repository to produce /tmp/result.txt; for http,
start the actual project in the foreground on the specified port. Redis is reachable at hostname redis.
For png, produce the real /tmp/result.png via the library. Python wheels are installed before execution, do not pip install them in the script. There is no Internet during
execution. No host resources. You may request {read:[exact paths]} for more source, or return
{blocked:"sample", reason:Chinese text} only when an explicitly required user-specific non-secret input cannot be
generated. For an unavailable platform or other prerequisite return {unsupported:Chinese reason with evidence}.
For Python dependencies declare imports:[module names] for the third-party modules the script needs. They are
checked offline before the script starts. Use the recorded failure phase when repairing. Preflight errors need a corrected script. A dependency download
or installation failure happened before repository code ran: address those packages or the environment.
Try equivalent documented local modes and generated fixtures before declaring anything unavailable."""


def consult(model, role, prompt, context, source, evidence, validate):
    known_files = None
    def interpret(value):
        nonlocal known_files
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
            return {"read": read_files(source, value["read"], known_files)}
        return {"answer": validate(value)}
    for _ in range(4):
        reply = ask(model, role, prompt, {**context, **evidence}, interpret)
        if "answer" in reply:
            return reply["answer"]
        if "listing" in reply:
            evidence["listings"].update(reply["listing"])
        else:
            evidence["documents"].update(reply["read"])
    return ask(model, role, prompt + " The inspection budget is complete. Return your final answer now using the documents already read.",
               {**context, **evidence}, validate)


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
        script, argv = demo_entry.invocation(goal, value)
        recipe = validate_recipe({**value, "script": script})
        recipe.update(entrypoint=goal["entrypoint"], argv=argv)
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

    def plan(_):
        stop()
        with observe("graph.demo_recipe", parent=parent):
            if (history and not goal.get("entrypoint") and not goal.get("capability")
                    and not history[-1]["observed"] and history[-1].get("runtime_version") != runtime.revision):
                return {"recipe": validate_recipe(history[-1]["recipe"]), "status": "run", "rows": [], "reason": ""}
            previous = checkpoint.get("previous_rounds", [])
            recent = ((previous[-1] if previous else []) + history)[-3:]
            prompt = IMPLEMENT
            if goal.get("entrypoint"):
                prompt = """Prepare the invocation of the frozen repository CLI in goal.entrypoint. Read its argument
parser if needed. Return {runtime,entry_args:[literal argv strings],input_name,packages:[]}. For capability chromium
use runtime chromium, with Python Playwright and its matching browser already available. Use {input} and {output}
as individual argv strings for the staged sample and output file. Select an appropriate input filename extension.
Omit script: the worker directly invokes the repository entry. Do not implement another renderer. You can request
{read:[path]} or return {blocked:"sample",reason} or {unsupported:reason} if genuinely necessary."""
                recent = [{"phase": a.get("phase"), "reason": a["reason"][-900:], "observed": [],
                           "argv": a.get("recipe", {}).get("argv", [])} for a in recent]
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
            return {"recipe": recipe, "status": "run", "rows": [], "reason": "", "phase": ""}

    def execute(state):
        stop()
        with observe("graph.demo_execute", parent=parent) as span:
            (fixture / "run.sh").write_bytes(state["recipe"]["script"].replace("\r\n", "\n").encode())
            try:
                rows = runtime.execute(state["recipe"], goal, source, fixture)
            except Cancelled:
                raise
            except (replay.RuntimeFailure, LaunchError, OSError) as exc:
                stage = exc.phase if isinstance(exc, PhaseFailure) else "execution"
                reason = str(exc)[-2400:]
                span.result("error", phase=stage, reason_code="demo_" + stage)
                group = budget(stage)
                if group != "execution":
                    history.append({"recipe": state["recipe"], "observed": [], "reason": reason, "phase": stage,
                                    "passed": False, "images": dict(runtime.ids), "runtime_version": runtime.revision})
                    save()
                    status = "exhausted" if attempts_used(history, group) >= 3 else "replan"
                    return {"rows": [], "reason": reason, "phase": stage, "status": status}
                return {"rows": [], "reason": reason, "phase": stage, "status": "review"}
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


def run(model, runtime, worker, requirement, memory, record, stop):
    source = worker / "source"
    evidence = inspect_source(source)
    evidence["available_images"] = runtime.inventory()
    if "demo_goals" not in memory:
        with observe("graph.demo_discovery"):
            def discover():
                return consult(model, "You are the repository research agent.", DISCOVER,
                               {"requirement": requirement}, source, evidence, lambda value: validate_goals(value, evidence))
            goals = discover()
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
        record("core_planned")
    outcomes = memory.setdefault("demo_results", {})
    for i, goal in enumerate(memory["demo_goals"]):
        stop()
        key = str(i + 1)
        row = outcomes.setdefault(key, {"attempts": []})
        if row.get("status") == "passed":
            continue
        for path in (goal.get("source"), goal.get("entrypoint")):
            if path and path not in evidence["documents"]:
                evidence["documents"].update(read_files(source, [path], {path}))
        if not goal.get("entrypoint"):
            demo_entry.bind(goal, goal, evidence["documents"])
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
