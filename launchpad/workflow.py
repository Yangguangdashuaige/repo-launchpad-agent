"""Checkpointed trial graph. Docker and all side effects stay in runtime tools."""
from typing import TypedDict

from .dependencies import activate_local

activate_local()

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import RetryPolicy
from langsmith import tracing_context

from . import replay
from .core_acceptance import evaluate as evaluate_core, verdict as core_verdict
from .agents import AcceptanceAgent, DeployAgent, DiagnosisAgent, ResearchAgent, TransientModelError
from .evidence import collect
from .spec import require
from .telemetry import current, observe


MAX_REWORK = 2
RETRY_MODEL = RetryPolicy(max_attempts=2, initial_interval=0.5, retry_on=TransientModelError)


class TrialState(TypedDict, total=False):
    observations: dict
    deployment: dict
    checks: list[dict]
    trial_results: list[dict]
    evidence: dict
    diagnosis: dict
    route: str
    failure: str
    failure_code: str
    attempt: int
    passed: bool
    deploy_repairs: int
    check_repairs: int
    changed_checks: list[int]


class CoreState(TypedDict, total=False):
    rows: list[dict]
    outcome: str


def run_core_acceptance(plan, earlier, port, sandbox, image, entry, settings, stop, save):
    """The job checkpoint owns evidence and waits. A restarted graph gets a fresh runtime."""
    graph = StateGraph(CoreState)
    parent = current()

    def execute(state):
        with observe("graph.core_execute", parent=parent):
            return {"rows": evaluate_core(plan, earlier, port, sandbox, image, entry, settings, stop, save)}

    def review(state):
        with observe("graph.core_review", parent=parent) as span:
            expected = [step["id"] for item in plan["scenarios"] for step in item["steps"]]
            require([r["id"] for r in state["rows"]] == expected, "核心验收记录不完整，不能判通过。")
            outcome = core_verdict(plan, state["rows"])
            span.add(outcome=outcome, checks=len(expected))
            return {"outcome": outcome}

    graph.add_node("execute", execute)
    graph.add_node("review", review)
    graph.add_edge(START, "execute")
    graph.add_edge("execute", "review")
    graph.add_edge("review", END)
    with tracing_context(enabled=False):
        result = graph.compile().invoke({})
    return result["rows"], result["outcome"]


class TrialFlow:
    def __init__(self, entry, source, requirement, model, sandbox, image_id, relay_id, stop, record):
        self.entry, self.source, self.requirement = entry, source, requirement
        self.model, self.sandbox, self.image_id, self.relay_id = model, sandbox, image_id, relay_id
        self.stop, self.record = stop, record
        self.deployer, self.verifier = DeployAgent(model), AcceptanceAgent(model)
        self.port = None  # External handles are deliberately not serialized.

    def research(self, state):
        self.stop()
        source = collect(self.source, self.entry, self.requirement)
        researcher = ResearchAgent(self.model)
        findings = researcher.collect(source, self.requirement)
        self.record("researched", sources=list(source), findings=findings, degraded=researcher.degraded)
        return {"observations": {"source": source, "findings": findings}}

    def plan_deploy(self, state):
        self.stop()
        deployment = self.deployer.propose(self.entry, state["observations"])
        self.record("deployment_plan", deployment=deployment)
        return {"deployment": deployment}

    def design_checks(self, state):
        self.stop()
        items = self.verifier.design(self.entry, state["observations"], self.requirement)
        coverage = ("catalog_covers_requirement" if items == self.entry["checks"] else "user_and_catalog") if self.requirement.strip() else "catalog"
        self.record("acceptance_plan", mode="model" if self.model else "policy",
                    source=coverage, checks=items)
        active = current()
        if active:
            active.add(checks=len(items), baseline_count=len(self.entry["checks"]), reason_code=coverage)
        return {"checks": items}

    def verify_app(self, state):
        self.stop()
        attempt = state.get("attempt", 0) + 1
        items = state["checks"]
        changed = state.get("changed_checks", [])
        prior = state.get("trial_results", [])
        partial = bool(changed and self.port and len(prior) == len(items)
                       and all(items[index]["method"] == "GET" for index in changed)
                       and all(index in changed or item.get("passed") is True for index, item in enumerate(prior)))
        self.record("trial", attempt=attempt, reused_preview=partial, check_indices=changed if partial else list(range(len(items))))
        active = current()
        if active:
            active.add(attempt=attempt, reused_preview=partial)
        try:
            if not partial:
                self.port = None
                self.port = self.sandbox.up(self.image_id, state["deployment"], self.relay_id, self.entry.get("runtime_profile", "standard"))
                results = replay.verify(self.port, items, self.stop)
            else:
                results = list(prior)
                rerun = replay.verify(self.port, [items[i] for i in changed], self.stop)
                require(len(rerun) == len(changed), "验收工具返回的复验结果不完整。")
                for i, observation in zip(changed, rerun, strict=True):
                    results[i] = observation
        except replay.RuntimeFailure as error:
            self.port = None
            detail = str(error)[-1_000:]
            self.record("rejected", attempt=attempt, evidence={"error": detail})
            return {"route": "terminal", "attempt": attempt, "passed": False, "failure": "沙箱启动失败：" + detail,
                    "failure_code": "sandbox_start"}

        if results and all(item["passed"] for item in results) and len(results) == len(items):
            self.record("trial_passed", checks=results)
            return {"route": "passed", "passed": True, "attempt": attempt, "trial_results": results, "changed_checks": []}

        evidence = {"checks": results, "logs": "Omitted for packaged preview" if "release" in self.entry else self.sandbox.logs()}
        unavailable = results and all(item.get("status") is None for item in results)
        if unavailable:
            evidence["container"] = self.sandbox.state_summary()
        self.record("rejected", attempt=attempt, evidence=evidence)
        if unavailable and evidence["container"].get("oom_killed"):
            return {"route": "terminal", "passed": False, "attempt": attempt, "trial_results": results, "evidence": evidence,
                    "changed_checks": [], "failure": "应用容器因内存不足被停止（OOMKilled），没有修改启动端口或验收断言。",
                    "failure_code": "sandbox_oom"}
        if unavailable and len(self.entry["ports"]) == 1 and not self.entry["env_options"]:
            return {"route": "terminal", "passed": False, "attempt": attempt, "trial_results": results, "evidence": evidence,
                    "changed_checks": [], "failure": "固定端口的服务未通过 HTTP 就绪探测，没有可尝试的其他配置。",
                    "failure_code": "unreachable"}
        if unavailable:
            route = "deployment"
        elif len(results) != len(items):
            route = "terminal"
        else:
            route = "diagnose"
        return {"route": route, "passed": False, "attempt": attempt, "trial_results": results, "evidence": evidence,
                "changed_checks": [], "failure": "验收失败，详见 HTTP 实测记录。",
                "failure_code": "unreachable" if unavailable else "assertion_mismatch"}

    def diagnose(self, state):
        self.stop()
        mismatch = self.observed_status_mismatch(state)
        if mismatch:
            # The exact same read-only request passed the baseline and then
            # returned the same value against a different expected status.
            # There is no invalid probe to repair or deployment to retry.
            details = [{"index": i, "expected": state["checks"][i]["status"], "actual": state["trial_results"][i]["status"]}
                       for i in mismatch]
            observed = "、".join(f"预期 {x['expected']}，实际 {x['actual']}" for x in details)
            failure = "同一只读请求的两次实测一致，未达到用户要求（" + observed + "）。"
            self.record("diagnosed", route="unmet", reason=failure, source="matching_read_only_probe", results=details)
            return {"route": "terminal", "failure": failure, "failure_code": "diagnosis_unmet"}
        if not self.model:
            return {"route": "terminal", "failure": "服务有 HTTP 响应，但未通过预设验收，已保留失败证据。",
                    "failure_code": "assertion_mismatch"}
        diagnosis = DiagnosisAgent(self.model).classify(state, len(self.entry["checks"]), self.requirement)
        self.record("diagnosed", **diagnosis)
        route = diagnosis["route"]
        if route not in {"acceptance", "deployment"}:
            return {"route": "terminal", "diagnosis": diagnosis, "failure": "验收未通过：" + diagnosis["reason"],
                    "failure_code": "diagnosis_" + route}
        return {"route": route, "diagnosis": diagnosis}

    def observed_status_mismatch(self, state):
        items, results = state["checks"], state["trial_results"]
        baseline = len(self.entry["checks"])
        if len(items) != len(results) or any(item["method"] != "GET" for item in items):
            return []
        seen = {(check["path"], row.get("status")) for check, row in zip(items[:baseline], results[:baseline], strict=True)
                if row.get("passed") is True}
        failures = [i for i, row in enumerate(results) if row.get("passed") is not True]
        if any(i < baseline or type(results[i].get("status")) is not int or results[i]["status"] == items[i]["status"]
               or (items[i]["path"], results[i]["status"]) not in seen for i in failures):
            return []
        return failures

    @staticmethod
    def can_repair(state, key):
        return not state.get(key, 0) and state.get("deploy_repairs", 0) + state.get("check_repairs", 0) < MAX_REWORK

    def repair_deploy(self, state):
        self.stop()
        if not self.can_repair(state, "deploy_repairs"):
            return {"route": "terminal", "failure": "部署返工次数已用完，已保留失败证据。", "failure_code": "deploy_repair_limit"}
        old = state["deployment"]
        revised = self.deployer.propose(self.entry, state["observations"], old, state["evidence"])
        require((revised["port"], revised["env"]) != (old["port"], old["env"]), "部署 Agent 未给出不同的受信配置。")
        self.record("revised", reason="deployment", deployment=revised)
        return {"route": "verify", "deployment": revised, "deploy_repairs": 1, "changed_checks": []}

    def repair_checks(self, state):
        self.stop()
        if not self.can_repair(state, "check_repairs"):
            return {"route": "terminal", "failure": "验收返工次数已用完，已保留失败证据。", "failure_code": "check_repair_limit"}
        diagnosis = state["diagnosis"]
        changed = diagnosis["check_indices"]
        revised = self.verifier.revise(state["checks"], changed, state["observations"], self.requirement, diagnosis)
        self.record("checks_revised", check_indices=changed, checks=[revised[i] for i in changed])
        return {"route": "verify", "checks": revised, "check_repairs": 1, "changed_checks": changed}

    def compile(self, checkpointer):
        graph = StateGraph(TrialState)
        parent = current()  # Explicitly carry the workflow span into graph scheduler threads.

        def traced(name, node):
            def call(state):
                with observe("graph." + name, parent=parent) as span:
                    update = node(state)
                    span.add(route=update.get("route"))
                    if name == "verify_app":
                        items = update.get("trial_results", [])
                        span.add(checks=len(items), passed_checks=sum(item.get("passed") is True for item in items))
                    if update.get("route") == "terminal" or name == "verify_app" and not update.get("passed"):
                        span.result("error", reason_code=update.get("failure_code"))
                    return update
            return call

        for name, node in (("research", self.research), ("plan_deploy", self.plan_deploy),
                           ("design_checks", self.design_checks), ("diagnose", self.diagnose),
                           ("repair_deploy", self.repair_deploy), ("repair_checks", self.repair_checks)):
            graph.add_node(name, traced(name, node), retry_policy=RETRY_MODEL)
        graph.add_node("verify_app", traced("verify_app", self.verify_app))
        graph.add_edge(START, "research")
        graph.add_edge("research", "plan_deploy")
        graph.add_edge("plan_deploy", "design_checks")
        graph.add_edge("design_checks", "verify_app")
        graph.add_conditional_edges("verify_app", lambda state: state["route"],
                                    {"passed": END, "terminal": END, "diagnose": "diagnose", "deployment": "repair_deploy"})
        graph.add_conditional_edges("diagnose", lambda state: state["route"],
                                    {"terminal": END, "acceptance": "repair_checks", "deployment": "repair_deploy"})
        for node in ("repair_deploy", "repair_checks"):
            graph.add_conditional_edges(node, lambda state: state["route"], {"verify": "verify_app", "terminal": END})
        return graph.compile(checkpointer=checkpointer)

    def run(self, database, thread):
        config = {"configurable": {"thread_id": thread}, "recursion_limit": 24}
        with tracing_context(enabled=False), SqliteSaver.from_conn_string(str(database)) as saver:
            saver.serde = JsonPlusSerializer(allowed_msgpack_modules=[])
            graph = self.compile(saver)
            snapshot = graph.get_state(config)
            active = current()
            if active:
                active.add(reused_checkpoint=bool(snapshot.values or snapshot.next))
            if snapshot.values and not snapshot.next:
                return snapshot.values
            return graph.invoke(None if snapshot.next else {"attempt": 0}, config, durability="sync")
