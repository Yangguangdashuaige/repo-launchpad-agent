"""Deterministic evaluation summaries and portable local trace reports."""
import csv
import io
import json
import math
import time
import zipfile
from collections import Counter, defaultdict
from statistics import median


STAGES = {"source.checkout", "source.release", "sandbox.build", "graph.research", "graph.plan_deploy", "graph.design_checks",
          "graph.verify_app", "graph.diagnose", "graph.repair_deploy", "graph.repair_checks",
          "bundle.pack", "bundle.clean_room", "bundle.publish", "source.public_pin", "source.public_evidence",
          "source.acquire", "source.github_archive", "demo.preflight", "demo.environment", "demo.dependency_download",
          "demo.dependency_install", "demo.execution", "demo.capture", "demo.browser_prepare", "demo.browser_probe",
          "demo.browser_image_fallback",
          "showcase.compose", "showcase.curation", "showcase.publish", "showcase.web_assets",
          "core.discover", "core.plan", "core.step", "core.environment",
          "graph.core_execute", "graph.core_review", "agent.core_acceptance", "graph.demo_discovery",
          "graph.demo_recipe", "graph.demo_execute", "graph.demo_review", "graph.demo_blocker_review", "demo.live_preview"}
RESOLVED = {"delivered", "demo_ready", "failed", "showcase_ready"}


def percent(count, total):
    return f"{count}/{total}（{100 * count / total:.1f}%）" if total else "—（无样本）"


def timing(samples):
    values = sorted(n for n in samples if n is not None)
    size = len(values)
    return {"n": size, "p50_ms": round(median(values), 1) if size else None,
            "p95_ms": round(values[math.ceil(.95 * size) - 1], 1) if size else None,
            "total_ms": round(sum(values), 1)}


def status_reason(spans, run):
    with_reason = [s for s in spans if s["run_id"] == run["run_id"] and s["status"] == "error"
                   and (s["name"] in STAGES or s["name"] in {"model.chat", "agent.workflow"}) and s["attrs"].get("reason_code")]
    if with_reason:
        last = with_reason[-1]
        code = last["attrs"]["reason_code"]
        http = last["attrs"].get("http_status")
        return f"{code}:{http}" if http else code
    return run["attrs"].get("phase", "unknown") + ":" + run["attrs"].get("error_type", "unknown")


def summarize(snapshot):
    by_trace = defaultdict(list)
    for span in snapshot["spans"]:
        by_trace[span["trace_id"]].append(span)
    stages, models = defaultdict(list), defaultdict(list)
    failures, groups = Counter(), defaultdict(list)
    runs = []
    for trace in snapshot["traces"]:
        items = sorted(by_trace[trace["trace_id"]], key=lambda s: (s["start_ns"], s["id"]))
        invocations = [s for s in items if s["name"] == "job.run"]
        if not invocations:
            continue
        tail = invocations[-1]
        trial = [s for s in items if s["name"] == "graph.verify_app" and s["status"] in {"ok", "error"}]
        demo_reviews = [s for s in items if s["name"] == "graph.demo_review" and s["attrs"].get("outcome")]
        repaired = [s for s in items if s["name"] in {"graph.repair_checks", "graph.repair_deploy"}
                    and s["status"] == "ok" and s["attrs"].get("route") == "verify"]
        model_calls = [s for s in items if s["name"] == "model.chat" and s["status"] in {"ok", "error"}]
        names = {s["attrs"]["model"] for s in model_calls if "model" in s["attrs"]}
        model_name = "mixed" if len(names) > 1 else next(iter(names), tail["attrs"].get("model", "—"))
        for s in items:
            if s["name"] in STAGES and s["status"] in {"ok", "error"}:
                stages[s["name"]].append(s)
        for s in model_calls:
            attr = s["attrs"]
            models[(attr.get("role", "unknown"), attr.get("model", "unknown"))].append(s)
        answer = tail["attrs"].get("outcome", {"error": "failed", "ok": "unknown"}.get(tail["status"], tail["status"]))
        reason = status_reason(items, tail) if answer == "failed" else ""
        if reason:
            failures[reason] += 1
        run = {**trace, "outcome": answer, "preview_kind": tail["attrs"].get("kind", "unknown"),
               "core_state": tail["attrs"].get("core_state", ""),
               "release": tail["attrs"].get("revision", "unknown"), "failure": reason, "model": model_name,
               "invocations": len(invocations),
               "sample_requests": sum(s["name"] == "graph.demo_blocker_review" and
                                      s["attrs"].get("outcome") == "sample_required" for s in items),
               "alternatives_found": sum(s["name"] == "graph.demo_blocker_review" and
                                         s["attrs"].get("outcome") == "alternative_found" for s in items),
               "initial_wait_ms": round(max(0, invocations[0]["start_ns"] - trace["created_ns"]) / 1e6, 1),
               "active_ms": round(sum(s["elapsed_ms"] or 0 for s in invocations), 1),
               "incomplete_timing": any(s["elapsed_ms"] is None for s in invocations),
               "trials": len(trial) + len(demo_reviews),
               "first_trial_pass": (trial[0]["status"] == "ok" if trial else
                                    demo_reviews[0]["attrs"]["outcome"] == "passed" if demo_reviews else None),
               "repair_checks": sum(s["name"] == "graph.repair_checks" for s in repaired),
               "repair_deployment": sum(s["name"] == "graph.repair_deploy" for s in repaired) +
                                    sum(s["attrs"].get("attempt", 0) > 1 for s in demo_reviews),
               "reused_image": any(s["attrs"].get("reused_image") is True for s in invocations),
               "model_calls": len(model_calls), "usage_calls": sum(s["attrs"].get("provided_usage") is True for s in model_calls)}
        runs.append(run)
        groups[(trace["repo"], trace["revision"], trace["mode"], model_name, trace["workload"], trace["label"], run["release"])].append(run)

    def aggregate(entries):
        terminal = [r for r in entries if r["outcome"] in RESOLVED]
        tried = [r for r in terminal if r["first_trial_pass"] is not None]
        repaired = [r for r in terminal if r["repair_checks"] or r["repair_deployment"]]
        delivered = [r for r in terminal if r["outcome"] in {"delivered", "demo_ready"}]
        kinds = Counter(r["preview_kind"] for r in terminal if r["preview_kind"] != "unknown")
        return {"jobs": len(entries), "outcomes": dict(Counter(r["outcome"] for r in entries)),
                "resolved": len(terminal), "delivered": len(delivered), "first_trial_n": len(tried),
                "preview_kinds": dict(kinds), "preview_delivered": len(delivered) + kinds["documentation"] + kinds["static_site"],
                "core_states": dict(Counter(r["core_state"] for r in entries if r["core_state"])),
                "waiting_input": sum(r["outcome"] == "waiting_input" for r in entries),
                "sample_requests": sum(r["sample_requests"] for r in entries),
                "alternatives_found": sum(r["alternatives_found"] for r in entries),
                "first_trial_pass": sum(r["first_trial_pass"] for r in tried), "reworked": len(repaired),
                "reworked_delivered": sum(r["outcome"] in {"delivered", "demo_ready"} for r in repaired),
                "image_reuse": sum(r["reused_image"] for r in entries),
                "initial_wait": timing(r["initial_wait_ms"] for r in entries),
                "time": timing(r["active_ms"] for r in delivered if not r["incomplete_timing"])}

    return {"overall": aggregate(runs), "jobs": runs, "failure_reasons": failures.most_common(),
            "stages": [{"name": name, "errors": sum(i["status"] == "error" for i in items),
                        **timing(i["elapsed_ms"] for i in items)} for name, items in sorted(stages.items())],
            "models": [{"role": role, "model": model, "calls": len(items), "errors": sum(i["status"] == "error" for i in items),
                        "usage_calls": sum(i["attrs"].get("provided_usage") is True for i in items),
                        "input_calls": sum("input_tokens" in i["attrs"] for i in items),
                        "output_calls": sum("output_tokens" in i["attrs"] for i in items),
                        "input_tokens": sum(i["attrs"].get("input_tokens", 0) for i in items),
                        "output_tokens": sum(i["attrs"].get("output_tokens", 0) for i in items),
                        **timing(i["elapsed_ms"] for i in items)} for (role, model), items in sorted(models.items())],
            "cohorts": [{"repo": repo, "commit": commit, "mode": mode, "model": model, "workload": workload, "label": label, "release": release,
                         **aggregate(group)} for (repo, commit, mode, model, workload, label, release), group in sorted(groups.items())]}


def ms(value):
    return "—" if value is None else f"{value:,.0f} ms"


def markdown(summary):
    numbers = summary["overall"]
    delays = numbers["time"]
    lines = ["# Repo Launchpad 效果总结", "", f"- 已观测任务 {numbers['jobs']} 个，完成态 {numbers['resolved']} 个。",
             f"- 展示交付率 {percent(numbers['preview_delivered'], numbers['resolved'])}，其中运行交付 {percent(numbers['delivered'], numbers['resolved'])}。",
             f"- 核心验收通过 {numbers['core_states'].get('passed', 0)}，等待补齐条件 {numbers['waiting_input']}。等待不算失败。",
             f"- 陌生仓库已验证演示 {numbers['preview_kinds'].get('verified_demo', 0)}，未完成的演示报告 {numbers['preview_kinds'].get('demo_report', 0)}。",
             f"- 阻塞复核发现可继续尝试的办法 {numbers['alternatives_found']} 次，确认需要补充样例 {numbers['sample_requests']} 次。",
             f"- 新分级：HTTP 功能 {numbers['preview_kinds'].get('functional_http', 0)}，运行入口 {numbers['preview_kinds'].get('runtime_entry', 0)}，静态页面 {numbers['preview_kinds'].get('static_site', 0)}，文档导览 {numbers['preview_kinds'].get('documentation', 0)}。",
             f"- 首轮验收通过率 {percent(numbers['first_trial_pass'], numbers['first_trial_n'])}。",
             f"- 返工后交付 {percent(numbers['reworked_delivered'], numbers['reworked'])}，已有镜像复用 {numbers['image_reuse']} 个任务。",
             f"- 成功交付的活跃耗时 P50 {ms(delays['p50_ms'])}，P95 {ms(delays['p95_ms'])}，有效样本 {delays['n']}。",
             f"- 创建到首次执行的等待 P50 {ms(numbers['initial_wait']['p50_ms'])}，单独统计，不计入活跃耗时。",
             "", "## 可比较的实验分组", "",
             "| 仓库 / 提交 | 模式 / 模型 | 需求 | 标签 | 版本 | 展示 / 运行 | 首轮验收 | 返工后交付 | P50 / P95 |",
             "|---|---|---|---|---|---|---|---|---|"]
    for row in summary["cohorts"]:
        t = row["time"]
        lines.append(f"| {row['repo'].removeprefix('https://github.com/')} / `{row['commit'][:8]}` | {row['mode']} / {row['model']} | {row['workload']} | "
                     f"{row['label'] or '—'} | {row['release']} | {row['preview_delivered']} / {row['delivered']} | "
                     f"{percent(row['first_trial_pass'], row['first_trial_n'])} | {percent(row['reworked_delivered'], row['reworked'])} | "
                     f"{ms(t['p50_ms'])} / {ms(t['p95_ms'])} (n={t['n']}) |")
    lines.extend(["", "## 失败原因与耗时", ""])
    if not summary["failure_reasons"]:
        lines.append("无可分组的最终失败记录。")
    for reason, count in summary["failure_reasons"]:
        lines.append(f"- `{reason}` · {count} 个任务")
    lines.extend(["", "| 阶段 | 样本 | 失败次数 | P50 | P95 |", "|---|---:|---:|---:|---:|"])
    for stage in sorted(summary["stages"], key=lambda s: s["p50_ms"] or 0, reverse=True):
        lines.append(f"| `{stage['name']}` | {stage['n']} | {stage['errors']} | {ms(stage['p50_ms'])} | {ms(stage['p95_ms'])} |")
    lines.extend(["", "## 模型调用", "", "| 角色 | 模型 | 调用 / 失败 | Token 覆盖 | 已知输入 / 输出 Token | P50 / P95 |",
                  "|---|---|---|---|---|---|"])
    for item in summary["models"]:
        inp = f"{item['input_tokens']:,}" if item["input_calls"] else "—"
        out = f"{item['output_tokens']:,}" if item["output_calls"] else "—"
        lines.append(f"| {item['role']} | {item['model']} | {item['calls']} / {item['errors']} | "
                     f"{item['usage_calls']}/{item['calls']} | {inp} / {out} | {ms(item['p50_ms'])} / {ms(item['p95_ms'])} |")
    lines.extend(["", "## 统计口径与下一轮比较", "",
                  "- 交付率分母为最后一次执行已交付或失败的任务，不含暂停、取消、运行中与只有回收记录的旧任务。文档与静态页面不会算成运行交付。旧版本没有分级，仅保留原运行交付口径。",
                  "- 首轮通过率仅统计已有验收结果的完成态任务。返工后交付是相关性，不代表返工带来的因果提升。",
                  "- 活跃耗时为各次执行片段之和，不含暂停等待。存在未关闭片段的任务不进入耗时分位数。P95 使用最近秩，样本少于 20 时不宜下尾延迟结论。各阶段有父子重叠，不能相加成总耗时。",
                  "- Token 只累计供应商明确返回的计数，不用 0 填补缺失，不从 Token 直接估算费用。",
                  "- 先看失败次数高的分支，再看同组中位耗时最高的阶段。做改动前后对照时，尽量固定仓库提交、验收要求、镜像缓存条件和模型，并用相同实验标签标识重复样本。"])
    return "\n".join(lines) + "\n"


def csv_data(rows, fields):
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({k: "'" + v if isinstance(v, str) and v.startswith(("=", "+", "-", "@")) else v for k, v in row.items()})
    return stream.getvalue().encode("utf-8-sig")


def export_report(path, snapshot):
    report = summarize(snapshot)
    job_fields = ("job_id", "trace_id", "repo", "revision", "mode", "model", "workload", "label", "release", "outcome", "preview_kind", "core_state", "failure",
                  "invocations", "initial_wait_ms", "active_ms", "incomplete_timing", "trials", "first_trial_pass", "repair_checks", "repair_deployment",
                  "reused_image", "model_calls", "usage_calls")
    span_fields = ("id", "trace_id", "run_id", "parent", "name", "start_ns", "end_ns", "elapsed_ms", "status", "attrs")
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("效果总结.md", markdown(report))
        archive.writestr("jobs.csv", csv_data(report["jobs"], job_fields))
        archive.writestr("spans.csv", csv_data([{**s, "attrs": json.dumps(s["attrs"], sort_keys=True)} for s in snapshot["spans"]], span_fields))
        archive.writestr("traces.json", json.dumps({**snapshot, "exported_unix": time.time(), "summary": report}, ensure_ascii=False, indent=2))
    return report
