"""Small repeatable live-provider smoke set using only local configuration."""
import argparse
import json
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from launchpad.agents import Model
from launchpad.engine import Engine
from launchpad.settings import load_env
from launchpad.spec import catalog
from launchpad.store import Store
from launchpad.telemetry import TraceDB, trace_label
from launchpad.trace_report import export_report


ECHO = "https://github.com/mendhak/docker-http-https-echo"
WHOAMI = "https://github.com/traefik/whoami"
ORCA = "https://github.com/stablyai/orca"
CASES = {
    "echo-baseline": (ECHO, ""),
    "echo-418": (ECHO, "请根据仓库文档，验证对 GET / 使用该项目支持的查询参数时，HTTP 响应状态是 418。"),
    "whoami-health": (WHOAMI, "请验证发送 GET /health 时，HTTP 响应状态是 200。不需要检查响应正文。"),
    "whoami-mismatch": (WHOAMI, "验证默认启动后的 GET /health 返回 HTTP 503。不要发送 POST 或其他会修改服务状态的请求。"),
    "orca-preview": (ORCA, "检查本机预览入口 GET / 返回 HTTP 200，并且页面正文包含 Orca。"),
}
VISIBLE = {"reason_code", "error_type", "http_status", "input_tokens", "output_tokens", "role", "outcome",
           "response_kind", "response_items", "route", "phase", "attempt", "reused_image", "reused_preview", "repair_checks",
           "repair_deployment", "kind"}


def meets_case(case, job, spans, baseline):
    state = job["checkpoint"]
    if case == "whoami-mismatch":
        return (job["stage"] == "failed" and any(s["attrs"].get("reason_code") == "diagnosis_unmet" for s in spans)
                and all(check["method"] == "GET" for check in state.get("checks", []))
                and any(row.get("path") == "/health" and row.get("expected_status") == 503 and row.get("status") == 200
                        for row in state.get("trial_results", [])))
    if job["stage"] != "delivered":
        return False
    if case in {"echo-baseline", "whoami-health", "orca-preview"}:
        kind = "runtime_entry" if case == "orca-preview" else "functional_http"
        return (state["checks"] == baseline and state.get("preview_kind") == kind and
                Path(state["showcase"]).is_file() and (case != "orca-preview" or len(state["report"]["clean_room"]) == 2))
    return any(row.get("method") == "GET" and row.get("expected_status") == row.get("status") == 418
               and urlsplit(row["path"]).path == "/" and parse_qs(urlsplit(row["path"]).query).get("x-set-response-status-code") == ["418"]
               for row in state["report"]["clean_room"])


def run(store, settings, case, label, keep_preview=False):
    url, requirement = CASES[case]
    entry = catalog()[url]
    identity = store.create({"entry": entry, "mode": "model", "requirement": requirement,
                             "ttl": 1200 if keep_preview else 120, "trace_label": label})
    print(json.dumps({"case": case, "job": identity, "start": True}), flush=True)
    engine = Engine(store, settings=settings, emit=lambda _id, stage, _detail: print(stage, flush=True))
    try:
        job = engine.run(identity)
        data = TraceDB(store.root).snapshot(job_id=identity)
        spans = [{"name": s["name"], "status": s["status"], "elapsed_ms": s["elapsed_ms"],
                  "attrs": {k: v for k, v in s["attrs"].items() if k in VISIBLE}}
                 for s in data["spans"] if s["name"].startswith(("graph.", "model.", "research.")) or s["name"] == "job.run"]
        report = job["checkpoint"].get("report", {})
        verified = meets_case(case, job, spans, entry["checks"])
        print(json.dumps({"case": case, "job": identity, "status": job["stage"], "spans": spans,
                          "clean_statuses": [s["status"] for s in report.get("clean_room", [])],
                          "failed_http": [{k: s.get(k) for k in ("method", "expected_status", "status")}
                                          for s in job["checkpoint"].get("trial_results", []) if not s.get("passed")],
                          "preview": job["checkpoint"].get("preview") if keep_preview else None,
                          "repair": report.get("rework"), "matches_case": verified}, ensure_ascii=True), flush=True)
        return verified
    finally:
        if not keep_preview and store.read(identity)["stage"] == "delivered":
            engine.expire(identity, force=True)
        export_report(store.root / f"{label}.zip", TraceDB(store.root).snapshot(label=label))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=CASES)
    parser.add_argument("--label", default="live-v04")
    parser.add_argument("--state-dir", type=Path, default=Path(".launchpad/live-v04"))
    parser.add_argument("--keep-preview", action="store_true")
    args = parser.parse_args()
    if trace_label(args.label) != args.label:
        parser.error("Invalid trace label")
    settings = load_env(Path(__file__).resolve().parent.parent / ".env")
    Model(settings)
    raise SystemExit(0 if run(Store(args.state_dir), settings, args.case, args.label, args.keep_preview) else 1)
