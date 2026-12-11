"""Render a portable preview from bounded facts, never from executable model output."""
import base64
import html
import hashlib
import json
import re
from html.parser import HTMLParser
from urllib.parse import quote

from .replay import local_asset_path
from .spec import LaunchError, repo_url, require
from .telemetry import observe
from .demo_phases import attempts_used
from . import presentation


KINDS = {
    "verified_demo": "已验收 · 离线演示",
    "demo_report": "阶段报告 · 验收未完成",
    "functional_http": "可操作 · HTTP 功能",
    "runtime_entry": "运行入口 · 功能未验收",
    "static_site": "静态页面 · 脚本未运行",
    "documentation": "文档导览 · 未运行仓库",
}
MAX_ARTIFACT = 512 * 1024
STYLES = """
*{box-sizing:border-box}body{margin:0;background:#eef2f4;color:#132a35;font:16px/1.65 system-ui,sans-serif}
main{max-width:880px;margin:auto;padding:44px 20px 60px}
header,section{background:white;border:1px solid #d9e3e7;border-radius:16px;padding:20px 24px;margin:16px 0}
header{background:#102f3f;color:#fff}header a{color:#ace4ee}header p{margin:8px 0}
h1,h2{line-height:1.25;margin:.5em 0;overflow-wrap:anywhere}h1{font-size:clamp(1.55rem,4vw,2.6rem)}
a{color:#005b6e}a:focus-visible{outline:2px solid currentColor}a.button{display:inline-block;padding:7px 13px;
background:#005b6e;color:white;text-decoration:none;border-radius:7px;margin:3px 8px 3px 0}
.badge{display:inline-block;background:#d7f1e7;color:#104332;border-radius:6px;padding:2px 9px;font-weight:700}
code,pre{overflow-wrap:anywhere;white-space:pre-wrap}pre{background:#f1f5f6;padding:12px;border-radius:7px}
iframe{display:block;width:100%;min-height:380px;border:1px solid #d9e3e7;border-radius:8px}
li{margin-bottom:.4em}summary{cursor:pointer}p{overflow-wrap:anywhere}
"""


def esc(value):
    return html.escape(str(value), quote=True)


class StaticHTML(HTMLParser):
    """Keep only inert structure and same-page anchors. No repository CSS, network, or code."""
    allowed = set("a abbr article aside b blockquote br caption code dd details div dl dt em figcaption figure footer "
                  "h1 h2 h3 h4 h5 h6 header hr i kbd li main mark nav ol p pre s section small span strong summary "
                  "table tbody td th thead tr u ul".split())
    blocked = {"script", "style", "head", "template", "noscript", "iframe", "object", "svg", "math", "textarea"}
    void = {"hr", "br"}
    anchor = re.compile(r"[A-Za-z0-9_:.\-]{1,100}")

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.stack, self.skip = [], [], []
        self.visible = 0

    def handle_starttag(self, tag, attrs):
        if len(self.stack) > 64 or len(self.skip) > 64 or len(self.out) > 10_000:
            raise ValueError("Static structure is too complex")
        if tag in self.blocked:
            self.skip.append(tag)
        if self.skip or tag not in self.allowed:
            return
        safe = {}
        for key, value in attrs:
            if key == "id" and isinstance(value, str) and self.anchor.fullmatch(value):
                safe[key] = value
            if tag == "a" and key == "href" and isinstance(value, str) and value.startswith("#") and self.anchor.fullmatch(value[1:]):
                safe[key] = value
        self.out.append("<" + tag + "".join(f' {key}="{esc(value)}"' for key, value in safe.items()) + ">")
        if tag not in self.void:
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if self.skip:
            if tag == self.skip[-1]:
                self.skip.pop()
            return
        if tag in self.stack:
            while self.stack:
                current = self.stack.pop()
                self.out.append(f"</{current}>")
                if current == tag:
                    break

    def handle_data(self, data):
        if not self.skip:
            self.visible += len(data.strip())
            self.out.append(esc(data))


def static_fragment(source):
    parser = StaticHTML()
    try:
        parser.feed(source)
        parser.close()
    except (ValueError, AssertionError):
        return ""
    content = "".join(parser.out) + "".join(f"</{tag}>" for tag in reversed(parser.stack))
    return content if parser.visible >= 15 and len(content.encode("utf-8")) <= 180_000 else ""


def document_blocks(path, body):
    blocks = []
    source = body.splitlines()[:240]
    for start in range(0, len(source), 12):
        lines = source[start:start + 12]
        if any(line.strip() for line in lines):
            blocks.append({"path": path[:260], "line": start + 1, "text": "\n".join(lines)[:900]})
    return blocks


def choose_blocks(blocks, model, stop):
    if not model or not blocks:
        return blocks[:4]
    with observe("showcase.curation") as span:
        stop()
        try:
            choice = model.ask("You are the showcase agent. Select only source block indices. Never propose commands or make claims.",
                               "Return {indices:[...]} with 1 to 4 distinct 0-based blocks best explaining what users can do with this project and how to try it.",
                               {str(i): b["text"] for i, b in enumerate(blocks)})
            ids = choice.get("indices") if isinstance(choice, dict) else None
            if isinstance(ids, list) and 1 <= len(ids) <= 4 and all(type(i) is int and 0 <= i < len(blocks) for i in ids):
                if len(set(ids)) == len(ids):
                    return [blocks[i] for i in ids]
            span.result("error", reason_code="invalid_showcase_selection")
        except LaunchError as error:
            span.result("error", reason_code="showcase_model_unavailable", error_type=type(error).__name__)
        finally:
            stop()
    return blocks[:4]


def from_public(entry, observed, model, stop):
    readme = observed.get("readme")
    static = observed.get("static")
    fragment = static_fragment(static[1]) if static else ""
    limits = (["展示固定提交中的 index.html，保留文本、布局结构和页内锚点。没有运行原站样式、图片、表单或 JavaScript。",
               "后端接口与原站交互不在此次验收范围内。"] if fragment else
              ["没有执行这个仓库的代码或安装依赖。文档中的能力不等于本任务验证过的功能。",
               "没有命中可安全展示的根目录静态入口，也没有受信运行配方。"])
    return {"schema": 1, "repo": entry["url"], "commit": observed["commit"],
            "name": entry["name"], "kind": "static_site" if fragment else "documentation",
            "description": observed["description"][:600], "language": observed["language"], "license": observed["license"],
            "files": observed["files"], "blocks": choose_blocks(document_blocks(*readme), model, stop) if readme else [],
            "fragment": fragment,
            "steps": ["下方是仓库里的静态页面。可直接阅读内容，有页内链接时也能点击跳转。"] if fragment else
                     ["阅读下方仓库证据理解项目用途，点击对应提交的源文档查看原始示例。"] if readme else
                     ["未取得 README。可从固定版本的 GitHub 链接查看仓库文件。"],
            "limits": limits, "checks": [], "actions": [],
            "entry_path": static[0] if fragment else (readme[0] if readme else ""),
            "dependency_file": observed.get("package", "")}


def from_runtime(entry, source, results, *, failed_phase="", waiting=False):
    facts = entry.get("showcase", {})
    readme = source / "README.md"
    blocks = []
    if readme.is_file():
        with readme.open("rb") as file:
            blocks = document_blocks("README.md", file.read(32_000).decode("utf-8", "replace"))[:3]
    expected = facts.get("functional", [])
    observed = {(r.get("method"), r.get("path"), r.get("status")) for r in results if r.get("passed") is True}
    functional = expected and all(tuple(case) in observed for case in expected)
    if waiting:
        kind, actions = "documentation", []
        steps = ["回到 Launchpad，按下方提示补齐条件，然后点击「补齐后继续」。"]
        limits = ["这是阶段性验收报告，不代表运行交付。已通过的步骤会保留。"]
    elif failed_phase:
        kind, actions = "documentation", []
        steps = ["查看下方固定版本的 README 与目录证据。回到 Launchpad 的任务记录查看失败细节。"]
        limits = [f"本次原生运行未通过（阶段 {failed_phase}）。交付不包含可用的运行服务。"]
    else:
        kind = "functional_http" if functional else "runtime_entry"
        actions = [a for a in facts.get("actions", []) if ("GET", a["path"], 200) in observed]
        steps = facts.get("steps", ["通过现有的运行入口查看页面；下表列出了实际复验的 HTTP 项目。"])
        limits = facts.get("limits", ["HTTP 验收不等于登录、浏览器界面交互或整套功能通过。"])
    return {"schema": 1, "repo": entry["url"], "commit": entry["commit"], "name": entry["name"], "kind": kind,
            "description": facts.get("description", ""), "blocks": blocks, "fragment": "", "steps": steps,
            "limits": limits, "checks": [{k: r.get(k) for k in ("method", "path", "expected_status", "status", "passed")}
                                         for r in results], "actions": actions, "files": [], "entry_path": "README.md" if blocks else ""}


def from_demo(entry, memory):
    cards = []
    for i, goal in enumerate(memory.get("demo_goals", []), 1):
        result = memory.get("demo_results", {}).get(str(i), {})
        attempts = result.get("attempts", [])
        last = attempts[-1] if attempts else {}
        history = [a for batch in result.get("previous_rounds", []) for a in batch] + attempts
        pending_review = int(bool(result.get("unreviewed")))
        legacy = sum(not a.get("phase") for a in history)
        cards.append({"title": goal["title"], "kind": goal["kind"], "expect": goal["expect"],
                      "source": goal["source"], "quote": goal["quote"], "input": goal["input"],
                      "entrypoint": goal.get("entrypoint"), "capability": goal.get("capability"),
                      "requests": goal.get("requests", []), "port": goal.get("port"),
                      "browser": goal.get("browser"),
                      "checks": goal["checks"], "status": result.get("status", "pending"),
                      "reason": result.get("reason") or last.get("reason", ""),
                      "observed": last.get("observed", []), "images": last.get("images", {}),
                      "recipe": last.get("recipe"), "attempts": len(history) + pending_review,
                      "preflight_failures": attempts_used(history, "preflight"),
                      "environment_failures": attempts_used(history, "environment"),
                      "legacy_attempts": legacy,
                      "execution_attempts": attempts_used(history, "execution") - legacy + pending_review})
    return {"schema": 1, "repo": entry["url"], "commit": entry["commit"], "name": entry["name"],
            "kind": "verified_demo" if memory["core_status"] == "passed" else "demo_report",
            "description": memory["public_pin"].get("description", ""), "demos": cards,
            "limits": [r["instruction"] for r in memory.get("missing", [])] + [
                f"先前场景未通过：{goal['title']}。{memory['prior_demo_plan']['results'][str(i)]['reason']}"
                for i, goal in enumerate(memory.get("prior_demo_plan", {}).get("goals", []), 1)] + [
                f"未通过的页面预演：{r['title']}（{r['page']}），预期 {r['expected']}。{r['reason']}"
                for r in memory.get("browser_trial_failures", [])] + (
                ["首个页面规划未完成：" + memory["browser_planning_error"]]
                if memory.get("browser_planning_error") and not memory.get("browser_trial_failures") else []),
            "checks": [], "files": [],
            "steps": [], "actions": [], "blocks": [], "fragment": ""}


def render_demos(data, source_url, runtime):
    states = {"passed": "验收通过", "blocked": "等待样例", "unsupported": "当前环境缺少能力",
              "exhausted": "返工未通过", "pending": "待执行"}
    chunks = []
    offered = False
    for card in data["demos"]:
        chunks.append(f'<section><h2>{esc(card["title"])}</h2><p>{esc(card["expect"])}</p>')
        if runtime and not offered and card["status"] == "passed":
            path = next((r["path"] for r in card["requests"] if r["method"] == "GET" and local_asset_path(r["path"])), None)
            if local_asset_path(card.get("live_path")):
                path = card["live_path"]
            if path:
                chunks.append(f'<p><a class="button" href="{esc(runtime.rstrip("/") + path)}" target="_blank" rel="noopener noreferrer">在本机体验</a></p>')
                offered = True
        if card["input"]:
            chunks.append(f'<h3>演示输入</h3><pre>{esc(card["input"])}</pre>')
        if card.get("browser"):
            chunks.append('<details><summary>浏览器实测操作</summary><pre>' +
                          esc(json.dumps(card["browser"]["steps"], ensure_ascii=False, indent=2)) + '</pre></details>')
        for i, obs in enumerate(card["observed"]):
            if obs.get("invocation"):
                chunks.append('<h3>实测仓库入口</h3><pre>' +
                              esc(json.dumps(obs["invocation"]["argv"], ensure_ascii=False)) + '</pre>')
            if i < len(card["requests"]):
                req = card["requests"][i]
                chunks.append(f'<h3>{esc(req["method"])} {esc(req["path"])} · HTTP {esc(obs["status"])}</h3>')
                if req.get("body"):
                    chunks.append(f'<pre>{esc(req["body"])}</pre>')
            caption = "实际输出（节选）" if obs.get("excerpt") else "实际输出"
            chunks.append(f'<h3>{caption}</h3><pre>{esc(obs["output"])}</pre>')
            digest = obs.get("pptx_sha256")
            if card["status"] == "passed" and isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest):
                chunks.append(f'<a download="presentation.pptx" href="results/{digest}.pptx">下载已验收的 PPTX</a>')
            if card["kind"] == "png" and re.fullmatch(r"[A-Za-z0-9+/=]{1,98304}", obs.get("png", "")):
                chunks.append(f'<img alt="{esc(card["title"])}" style="max-width:100%;height:auto" src="data:image/png;base64,{obs["png"]}">')
                if obs.get("verification"):
                    chunks.append(f'<h3>独立读取结果</h3><pre>{esc(obs["verification"]["observed"])}</pre>')
        chunks.append(f'<p><strong>{esc(states.get(card["status"], "待执行"))}</strong> · '
                      f'{esc(card["reason"])}</p><details><summary>验收依据及尝试次数（{esc(card["attempts"])}）</summary>'
                      f'<p>语法预检失败 {esc(card.get("preflight_failures", 0))} 次 · '
                      f'环境准备失败 {esc(card.get("environment_failures", 0))} 次 · '
                      f'功能试跑 {esc(card.get("execution_attempts", 0))} 次 · '
                      f'旧记录阶段未知 {esc(card.get("legacy_attempts", card["attempts"]))} 次</p>'
                      f'<pre>{esc(json.dumps(card["checks"], ensure_ascii=False, indent=2))}</pre>'
                      f'<blockquote>{esc(card.get("quote", ""))}</blockquote>'
                      f'<a href="{esc(source_url(card["source"]))}">{esc(card["source"])}</a></details></section>')
    if data["limits"]:
        chunks.append("<section><h2>运行条件</h2>" + "".join(f"<p>{esc(v)}</p>" for v in data["limits"]) + "</section>")
    return "".join(chunks)


def render(data, runtime=None):
    url = repo_url(data["repo"])
    kind, sha = data["kind"], data["commit"]
    require(kind in KINDS and isinstance(sha, str) and re.fullmatch("[a-f0-9]{40}", sha), "无效的展示类型或提交。")
    valid_runtime = isinstance(runtime, str) and re.fullmatch(r"http://127\.0\.0\.1:[0-9]{1,5}/", runtime)
    def source_url(path, line=None):
        return url + "/blob/" + sha + "/" + quote(str(path).lstrip("/"), safe="/") + (f"#L{line}" if type(line) is int else "")

    def items(values):
        return "<ul>" + "".join(f"<li>{esc(v)}</li>" for v in values) + "</ul>"

    actions = ""
    if valid_runtime and kind in {"runtime_entry", "functional_http"}:
        actions = f'<p><a class="button" href="{runtime}" target="_blank" rel="noopener noreferrer">打开运行入口</a>'
        for action in data["actions"]:
            if local_asset_path(action["path"]) and action["path"] != "/":
                actions += f'<a class="button" href="{esc(runtime.rstrip("/") + action["path"])}" target="_blank" rel="noopener noreferrer">{esc(action["label"])}</a>'
        actions += "</p><p>运行入口只在当前本机沙箱开启时可访问。</p>"
    elif kind in {"runtime_entry", "functional_http"}:
        actions = "<p>这是离线副本。运行入口需要 Launchpad 启动交付 ZIP 内的服务。</p>"
    fragment = static_fragment(data["fragment"]) if kind == "static_site" else ""
    if fragment:
        policy = "default-src 'none'; base-uri 'none'; form-action 'none'"
        frame = f'<meta http-equiv="Content-Security-Policy" content="{policy}">' + fragment
        actions += f'<iframe title="仓库固定提交的静态页面" sandbox="" referrerpolicy="no-referrer" srcdoc="{esc(frame)}"></iframe>'
    checks = "".join(f"<li><code>{esc(r['method'])} {esc(r['path'])}</code> · "
                     f"预期 {esc(r['expected_status'])} / 实际 {esc(r['status'])} · "
                     f"{'通过' if r['passed'] is True else '未通过'}</li>" for r in data["checks"])
    blocks = "".join(f'<details{(" open" if i == 0 else "")}><summary><a href="{esc(source_url(b["path"], b["line"]))}" '
                     f'target="_blank" rel="noopener noreferrer">{esc(b["path"])} · 第 {esc(b["line"])} 行</a></summary>'
                     f'<pre>{esc(b["text"])}</pre></details>' for i, b in enumerate(data["blocks"]))
    metadata = [data.get("language"), data.get("license"), data.get("dependency_file")]
    project = " · ".join(esc(v) for v in metadata if v)
    entry = data.get("entry_path")
    source_link = f'<p><a href="{esc(source_url(entry))}" target="_blank" rel="noopener noreferrer">查看固定版本的 {esc(entry)}</a></p>' if entry else ""
    files = ("<details><summary>仓库根目录</summary>" + items(data["files"]) + "</details>") if data["files"] else ""
    acceptance = render_acceptance(data.get("acceptance"), source_url)
    body = render_demos(data, source_url, runtime if valid_runtime else None) if "demos" in data else f"""
<section><h2>你可以怎么试</h2>{items(data['steps'])}{actions}</section>
<section><h2>实际验收与范围</h2>{'<ul>' + checks + '</ul>' if checks else '<p>没有运行时功能验收记录。</p>'}{items(data['limits'])}</section>
{acceptance}<section><h2>仓库证据</h2>{source_link}{blocks or '<p>没有取得可展示的 README 摘录。</p>'}{files}</section>"""
    return f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; img-src data:; frame-src 'self'; base-uri 'none'; form-action 'none'">
<meta name="referrer" content="no-referrer"><title>{esc(data['name'])} · Launchpad</title><style>{STYLES}</style>
<main><header><span class="badge">{KINDS[kind]}</span><h1>{esc(data['name'])}</h1><p>{esc(data['description'])}</p>
<p>{project}</p><a href="{url}/tree/{sha}" target="_blank" rel="noopener noreferrer">GitHub · <code>{sha[:12]}</code></a></header>
{body}</main></html>"""


def render_acceptance(data, source_url):
    if not isinstance(data, dict):
        return ""
    states = {"passed": "通过", "failed": "不通过", "unknown": "无有效计划", "blocked": "等待补充",
              "incomplete": "部分覆盖", "not_run": "未运行", "unsupported": "暂不支持"}
    source = data.get("plan") or {}
    results = {r["id"]: r for r in data.get("results", [])}
    chunks = [f"<section><h2>Agent 核心验收 · {esc(states.get(data['status'], '未知'))}</h2>"]
    if data.get("plan_error"):
        chunks.append("<p>" + esc(data["plan_error"]) + "</p>")
    for item in source.get("scenarios", []):
        chunks.append(f"<h3>{esc(item['title'])}</h3><p>{esc(item['goal'])}</p>")
        ref, _, lines = item["source"].rpartition(":")
        line = lines.split("-", 1)[0]
        link = source_url(ref, int(line)) if ref and line.isdecimal() and len(line) <= 6 else ""
        reference = (f'<a href="{esc(link)}" target="_blank" rel="noopener noreferrer">{esc(item["source"])}</a>'
                     if link else esc(item["source"]))
        chunks.append(f"<p>{reference} · {esc(item['quote'])}</p><ul>")
        for step in item["steps"]:
            result = results.get(step["id"], {})
            status = states.get(result.get("status"), "未运行")
            observed = result.get("actual") or {}
            assertion = observed.get("assertions")
            proof = f" <code>{esc(json.dumps(assertion, ensure_ascii=False))}</code>" if assertion else ""
            criterion = f"<br>判据 {esc(step['criterion'])}" if step.get("criterion") else ""
            chunks.append(f"<li>计划 {esc(step['expect'])}{criterion}<br><strong>{esc(status)}</strong> · {esc(result.get('detail', ''))}{proof}</li>")
        chunks.append("</ul>")
    if data.get("missing"):
        chunks.append("<h3>补充后可继续</h3><ul>")
        chunks.extend(f"<li>{esc(item['instruction'])}</li>" for item in data["missing"])
        chunks.append("</ul>")
    chunks.append("</section>")
    return "".join(chunks)


def write(path, data, runtime=None):
    temp = path.with_suffix(".partial")
    temp.write_text(render(data, runtime), encoding="utf-8")
    temp.replace(path)


def archive_showcase(archive, data, worker=None):
    payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
    require(len(payload) <= MAX_ARTIFACT, "展示数据超过交付上限。")
    archive.writestr("showcase.json", payload)
    archive.writestr("preview.html", render(data))
    if "demos" in data:
        archive.writestr("acceptance.json", json.dumps(data["demos"], ensure_ascii=False, indent=2))
        for i, card in enumerate(data["demos"], 1):
            if card["status"] == "passed":
                if card.get("recipe"):
                    archive.writestr(f"recipes/{i}/run.sh", card["recipe"]["script"].encode("utf-8"))
                    archive.writestr(f"recipes/{i}/sample.txt", card["input"].encode("utf-8"))
                for j, observation in enumerate(card["observed"], 1):
                    if "pptx_sha256" in observation:
                        digest = observation["pptx_sha256"]
                        require(worker is not None and re.fullmatch("[0-9a-f]{64}", digest), "PPTX 摘要无效。")
                        name = f"results/{digest}.pptx"
                        raw = (worker / name).read_bytes()
                        require(hashlib.sha256(raw).hexdigest() == digest, "发布前 PPTX 摘要发生变化。")
                        if name not in archive.namelist():
                            archive.writestr(name, raw)
                    elif "png" in observation:
                        archive.writestr(f"results/{i}-{j}.png", base64.b64decode(observation["png"], validate=True))
                    else:
                        archive.writestr(f"results/{i}-{j}.txt", observation["output"].encode("utf-8"))
    if "acceptance" in data:
        archive.writestr("acceptance.json", json.dumps(data["acceptance"], ensure_ascii=False, indent=2))


def read_archive(archive, destination=None):
    info = archive.getinfo("showcase.json")
    require(info.file_size <= MAX_ARTIFACT, "展示数据超过交付上限。")
    data = json.loads(archive.read(info))
    require(isinstance(data, dict) and data.get("schema") == 1, "无效的展示数据版本。")
    if destination is not None:
        for card in data.get("demos", []):
            for row in card.get("observed", []):
                digest = row.get("pptx_sha256")
                if card.get("status") == "passed" and digest is not None:
                    require(isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest), "PPTX 摘要无效。")
                    name = f"results/{digest}.pptx"
                    require(archive.getinfo(name).file_size <= presentation.MAX_BYTES, "导入的 PPTX 过大。")
                    raw = archive.read(name)
                    require(presentation.inspect(raw)["pptx_sha256"] == digest, "导入的 PPTX 摘要不匹配。")
                    target = destination / name
                    target.parent.mkdir(exist_ok=True)
                    target.write_bytes(raw)
    return data
