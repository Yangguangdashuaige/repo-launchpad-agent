"""Evidence-driven acceptance. Models select typed operations, not shell commands."""
import hashlib
import json
import re

from . import replay
from .agents import ModelPayloadError
from .spec import LaunchError, checks, require
from .telemetry import observe


OPERATIONS = {
    "http": "Send a read-only HTTP request to the running app and assert documented content.",
    "http_transition": "On an approved endpoint in a disposable instance, change a status and verify the change plus restoration.",
    "pair_client": "Verify an authenticated client can pair with a remote runtime.",
    "import_project": "Import a disposable sample project and verify it appears to the paired client.",
    "git_worktree": "Create an isolated Git working tree and verify it contains the sample.",
    "agent_reply": "Send a read-only sample task and read an actual assistant reply.",
    "browser_interaction": "Perform a browser interaction if an approved driver exists.",
    "manual": "Describe a documented capability that the available operations cannot represent.",
}
ORCA_OPERATIONS = frozenset({"pair_client", "import_project", "git_worktree", "agent_reply"})
FIXED_PROOFS = {
    "pair_client": "独立 Orca CLI 客户端经认证读取服务端项目列表。不包含浏览器交互。",
    "import_project": "真实 Git 样例导入后可从已配对客户端的项目列表找到。不包含侧边栏视觉检查。",
    "git_worktree": "Git 报告已注册独立 worktree，且工作区文件包含预置校验内容。",
    "agent_reply": "读取真实 Agent 会话中 assistant 回复的样例校验内容。不包含代码修改或 PR。",
    "browser_interaction": "需要真实浏览器自动化断言。",
    "manual": "没有受信的自动化判据。",
}
PRECONDITIONS = {
    "model_configuration": "点击「编辑 .env」，填写 Launchpad 模型地址和模型名，保存后点「补齐后继续」。",
    "model_connection": "检查 Launchpad 的模型地址、密钥和配额，修正 .env 后点「补齐后继续」。",
    "docker_available": "启动 Docker Desktop 并等到 Docker Engine 就绪，再点「补齐后继续」。",
    "orca_git": "Orca 验收环境缺少 Git。点「补齐后继续」可让 Launchpad 尝试构建仅增加 Git 的验收镜像，也可在 .env 指定已有的本地测试镜像。",
    "orca_agent": "Orca 环境未发现选定的编程 Agent。若已有可离线运行的本地测试镜像，在 .env 指定 LAUNCHPAD_ORCA_TEST_IMAGE 和 LAUNCHPAD_ORCA_TEST_AGENT 后继续。",
    "orca_provider": "Orca 返回的会话未读到有效回复。请确认测试镜像里的 Agent 能在断网环境完成只读任务，随后继续。",
    "orca_test_image": "确认 .env 中的 LAUNCHPAD_ORCA_TEST_IMAGE 是已在本机安装、可由 Launchpad 执行的完整镜像 ID，然后继续。",
}


class MissingInputs(Exception):
    def __init__(self, *codes):
        self.codes = tuple(dict.fromkeys(codes))
        super().__init__(" | ".join(PRECONDITIONS[code] for code in self.codes))


class PlanError(LaunchError):
    pass


def short_text(value, limit=240):
    return isinstance(value, str) and 0 < len(value.strip()) <= limit and not any(ord(c) < 32 for c in value)


def validate_discovery(reply, evidence):
    if not (isinstance(reply, dict) and set(reply) == {"capabilities"} and isinstance(reply["capabilities"], list)
            and 1 <= len(reply["capabilities"]) <= 3):
        raise PlanError("发现 Agent 未返回 1 到 3 项能力。")
    result = []
    for i, item in enumerate(reply["capabilities"], 1):
        if not (isinstance(item, dict) and set(item) == {"title", "goal", "source", "quote"}
                and short_text(item["title"], 100) and short_text(item["goal"]) and isinstance(item["source"], str)
                and item["source"] in evidence and short_text(item["quote"], 300)
                and item["quote"] in evidence[item["source"]]):
            raise PlanError("发现 Agent 的能力需要固定提交中的原文证据。")
        result.append({"id": f"C{i}", **item})
    if len({item["title"] for item in result}) != len(result):
        raise PlanError("不能重复发现同一能力。")
    return result


def validate_plan(reply, candidates, transition_paths=()):
    if not (isinstance(reply, dict) and set(reply) == {"scenarios"} and isinstance(reply["scenarios"], list)
            and len(reply["scenarios"]) == len(candidates)):
        raise PlanError("验收计划不得遗漏已发现能力。")
    drafts = {}
    for scenario in reply["scenarios"]:
        if not (isinstance(scenario, dict) and {"id", "steps"} <= set(scenario) <= {"id", "steps", "title", "goal"}
                and isinstance(scenario["id"], str) and scenario["id"] not in drafts
                and isinstance(scenario["steps"], list) and 1 <= len(scenario["steps"]) <= 6):
            raise PlanError("每项能力需用独立的 {id, steps} 对象表达，steps 是 1 到 6 个步骤。")
        drafts[scenario["id"]] = scenario
    if set(drafts) != {item["id"] for item in candidates}:
        raise PlanError("逐字复制已发现能力的 C1、C2 等 ID，不要编号或省略。")
    scenarios = []
    for item in candidates:
        scenario = drafts[item["id"]]
        steps = []
        for step in scenario["steps"]:
            if not (isinstance(step, dict) and set(step) in ({"operation", "expect"}, {"operation", "expect", "check"})
                    and isinstance(step["operation"], str) and step["operation"] in OPERATIONS and short_text(step["expect"], 300)):
                raise PlanError("验收步骤没有使用允许的操作和可观察标准。")
            if step["operation"] == "http":
                try:
                    proposed = step.get("check")
                    require(isinstance(proposed, dict), "HTTP 步骤缺少具体断言。")
                    extended = {key: proposed[key] for key in ("header_contains", "bytes_exact") if key in proposed}
                    check = checks([{k: v for k, v in proposed.items() if k not in extended}])[0]
                    require(check["method"] == "GET", "自动验收方案仅允许只读 GET。")
                    if "header_contains" in extended:
                        headers = extended["header_contains"]
                        require(isinstance(headers, dict) and 1 <= len(headers) <= 4 and all(
                            isinstance(k, str) and re.fullmatch(r"[A-Za-z0-9-]{1,40}", k) and short_text(v, 100)
                            for k, v in headers.items()), "无效的 HTTP 响应头断言。")
                    if "bytes_exact" in extended:
                        require(type(extended["bytes_exact"]) is int and 0 <= extended["bytes_exact"] <= 128 * 1024,
                                "响应体长度断言超过观察范围。")
                    require(check["path"] != "/" or check.keys() & {"contains", "json_equals"} or extended,
                            "首页返回状态码不能单独作为核心功能的证据。")
                except LaunchError as error:
                    raise PlanError(str(error)) from None
                step = {**step, "check": {**check, **extended}}
            elif step["operation"] == "http_transition":
                step_check = step.get("check")
                if not (isinstance(step_check, dict) and set(step_check) == {"path", "status"}
                        and step_check["path"] in transition_paths and type(step_check["status"]) is int
                        and 400 <= step_check["status"] < 600):
                    raise PlanError("此状态变更没有匹配的受信执行器。")
            elif "check" in step:
                raise PlanError("非 HTTP 步骤不能带 HTTP 参数。")
            proof = FIXED_PROOFS.get(step["operation"])
            if step["operation"] == "http":
                proof = "仅按实际 HTTP 断言判定：" + json.dumps(step["check"], ensure_ascii=False)
            if step["operation"] == "http_transition":
                proof = f"目标路径 {step['check']['path']} 的状态先变为 {step['check']['status']}，再恢复到 200。"
            steps.append({**step, "id": f"{item['id']}.{len(steps) + 1}", "criterion": proof})
        if len({s["operation"] for s in steps if s["operation"] in ORCA_OPERATIONS}) != sum(
                s["operation"] in ORCA_OPERATIONS for s in steps):
            raise PlanError("同一流程不能重复定义相同的运行时操作。")
        scenarios.append({**item, "steps": steps})
    return scenarios


def ask_contract(model, role, objective, context, validate):
    for attempt in (1, 2):
        with observe("core.contract", attempt=attempt) as span:
            try:
                response = model.ask(role, objective, context)
                return validate(response)
            except (PlanError, ModelPayloadError) as error:
                span.result("error", reason_code="core_invalid_contract")
                if attempt == 2:
                    raise PlanError(str(error)) from None
                context = {**context, "correction": str(error)}


def design(model, evidence, requirement, transition_paths=()):
    if not evidence:
        raise PlanError("未获得足够的源代码或文档来发现核心能力。")
    with observe("core.discover") as span:
        candidates = ask_contract(
            model,
            "You are the core capability discovery agent. Find what end users are meant to accomplish. Return only "
            '{capabilities:[{title,goal,source,quote}]}. Choose 1 to 3 distinct representative user outcomes in priority order. '
            "Use Chinese for title and goal, source key verbatim and an exact single-line quote from that source. A website loading is "
            "not the purpose of a project. Prefer quickstarts and official workflows. Include later substantive steps, not just setup.",
            "Discover core user outcomes of this product from its pinned documentation.",
            {"source": evidence, "requested_focus": requirement}, lambda value: validate_discovery(value, evidence))
        span.add(checks=len(candidates))
    with observe("core.plan") as span:
        scenarios = ask_contract(
            model,
            "You are the core acceptance planning agent. Return {scenarios:[{id,steps:[{operation,expect,check?}]}]}. "
            "Copy the exact capability IDs such as C1 and C2. Use 1 to 5 steps per capability; do not drop hard steps or replace them with homepage checks. "
            "Use only the operation types provided. Put independent workflows in distinct scenarios. Use browser_interaction or manual "
            "when the exact workflow cannot be automated. Keep the check exactly as strong as the expectation you claim to observe. "
            "For remote project workflows distinguish authenticated client pairing, folder import, a real Git worktree, and seeing an assistant reply. "
            "Use http for documented GET endpoints. check has method/path/status plus any relevant contains, json_equals, "
            "header_contains (object mapping response header names to required strings), or bytes_exact (integer). "
            "For approved http_transition paths only, use {path,status} to test a change to that error status and automatic restoration. "
            "For other operations omit check. Scope expectations to the exact observable proof, not the entire capability. "
            "Write in Chinese. No shell, URLs, credentials or other tool arguments.",
            "Make a read-only acceptance plan (except writes within the disposable project fixture).",
            {"capabilities": candidates, "source": evidence,
             "operations": {k: v for k, v in OPERATIONS.items() if k != "http_transition" or transition_paths},
             "approved_transition_paths": list(transition_paths), "requested_focus": requirement},
            lambda value: validate_plan(value, candidates, transition_paths))
        span.add(checks=sum(len(s["steps"]) for s in scenarios))
    return {"schema": 1, "scenarios": scenarios, "digest": hashlib.sha256(
        json.dumps(scenarios, sort_keys=True, ensure_ascii=False).encode()).hexdigest()}


def evaluate(plan, previous, port, sandbox, image, entry, settings, stop, save):
    """Resume from previously verified steps. Transient or blocked steps can be retried."""
    results = {r["id"]: r for r in previous if r["status"] == "passed"}
    for scenario in plan["scenarios"]:
        earlier = []
        for step in scenario["steps"]:
            stop()
            identity, op = step["id"], step["operation"]
            if identity in results:
                earlier.append(results[identity])
                continue
            with observe("core.step", operation=op) as span:
                pending = next((r for r in earlier if r["status"] != "passed"), None)
                if pending:
                    result = {"status": "not_run", "detail": f"前置步骤 {pending['id']} 未通过。"}
                elif op == "http" and port is not None:
                    actual = replay.request(port, step["check"], collect_assertions=True)
                    result = {"status": "passed" if actual["passed"] else "failed",
                              "detail": f"{actual['method']} {actual['path']} · 预期 {actual['expected_status']} / 实际 {actual['status']}",
                              "actual": {k: actual.get(k) for k in ("status", "expected_status", "passed", "assertions")}}
                elif op == "http_transition" and port is not None and step["check"]["path"] in entry.get("acceptance_transitions", []):
                    result = health_transition(port, step["check"], stop)
                elif op in ORCA_OPERATIONS and entry.get("runtime_profile") == "orca_web":
                    from .orca_acceptance import execute
                    result = execute(op, sandbox, image, settings)
                else:
                    result = {"status": "unsupported", "detail": "当前沙箱没有此操作的受信执行器。"}
                row = {"id": identity, "operation": op, **result}
                results[identity] = row
                earlier.append(row)
                span.add(outcome=row["status"], reason_code=row.get("condition"))
                save(list(results.values()))
    return [results[s["id"]] for item in plan["scenarios"] for s in item["steps"]]


def verdict(plan, results):
    if not plan or not results:
        return "unknown"
    observed = [row["status"] for row in results]
    if all(status == "passed" for status in observed):
        return "passed"
    if "failed" in observed:
        return "failed"
    if "blocked" in observed:
        return "blocked"
    return "incomplete"


def health_transition(port, check, stop):
    path, target = check["path"], check["status"]
    stop()
    before = replay.request(port, {"method": "GET", "path": path, "status": 200})
    if not before["passed"]:
        return {"status": "failed", "detail": "一次性实例的状态变更前置检查未通过。",
                "actual": {"initial": before["status"]}}
    try:
        write = replay.request(port, {"method": "POST", "path": path, "status": 200, "body": target})
        changed = replay.request(port, {"method": "GET", "path": path, "status": target})
    finally:
        restored = replay.request(port, {"method": "POST", "path": path, "status": 200, "body": 200})
        after = replay.request(port, {"method": "GET", "path": path, "status": 200})
    actual = {"initial": before["status"], "set_request": write["status"], "changed": changed["status"],
              "reset_request": restored["status"], "restored": after["status"]}
    stop()
    return {"status": "passed" if all(row["passed"] for row in (write, changed, restored, after)) else "failed",
            "detail": f"一次性实例实测 {before['status']} → {changed['status']} → {after['status']}。",
            "actual": actual}
