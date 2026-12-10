"""Native desktop front end. All Docker operations run off the Tk thread."""
import json
import os
import queue
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import tkinter as tk
import uuid
import webbrowser
import zipfile
from contextlib import nullcontext
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from .agents import Model
from .dependencies import activate_local, graph_available
from .engine import Engine
from .public_preview import entry_for
from .replay import Sandbox, manifest_from, reproduce
from .settings import ensure_env, load_env
from .showcase import KINDS, read_archive, write
from .spec import LaunchError, catalog, repo_url, require
from .store import Store
from .telemetry import observe, trace_job, trace_label


PROJECT_DIR = Path(__file__).resolve().parent.parent
MODES = {"规则模式（无需模型）": "policy", "模型模式（多 Agent）": "model"}
STAGES = {
    "source_pinned": "已固定仓库提交",
    "demo_ready": "核心效果已验收 · 离线预览",
    "queued": "已排队", "checkout": "获取仓库", "source_ready": "源码已就绪", "building": "构建镜像",
    "built": "构建完成", "paused": "已暂停", "image_reused": "复用已有镜像", "acceptance_plan": "制定验收项",
    "deployment_plan": "生成部署方案", "trial": "试跑与验收", "trial_passed": "试跑通过", "rejected": "验收未通过",
    "revised": "已调整部署方案", "packaging": "生成交付包", "candidate_ready": "交付包待复验",
    "clean_room": "新沙箱复验", "delivered": "已交付", "expired": "预览已回收", "cancelled": "已取消", "failed": "失败",
    "researched": "项目证据已提取", "diagnosed": "已诊断失败原因", "checks_revised": "已修正验收检查",
    "workflow_passed": "工作流验收完成",
    "release_asset": "核验官方发布包",
    "showcase_building": "生成项目展示", "showcase_ready": "展示已交付 · 未启动服务",
    "core_planning": "Agent 正在发现核心流程", "core_planned": "核心验收计划已保存",
    "core_running": "执行核心验收", "core_reviewed": "核心验收已复核", "waiting_input": "等待补充条件",
    "core_environment": "补齐验收环境",
    "retrying": "正在自动重试", "capability_probe": "验证浏览器截图能力",
}


def compose_payload(entries, repository, mode, requirement, ttl, settings, label=""):
    url = repo_url(repository.strip())
    require(mode in MODES.values(), "请选择运行模式。")
    try:
        seconds = int(ttl)
    except ValueError:
        raise LaunchError("预览保留时间请填写整数秒。") from None
    require(10 <= seconds <= 86400, "预览保留时间应在 10 到 86400 秒之间。")
    require(len(requirement) <= 1500, "验收要求最多 1500 字。")
    label = label.strip()
    require(not label or trace_label(label) == label, "实验标签仅支持字母、数字、点、下划线和短横线，最多 40 字符。")
    return {"entry": entry_for(entries, url), "mode": mode, "requirement": requirement if mode == "model" else "", "ttl": seconds,
            "trace_label": label, "core_acceptance": mode == "model"}


def open_local(path):
    if os.name == "nt":
        os.startfile(path)
    else:
        webbrowser.open(Path(path).resolve().as_uri())


class LaunchpadWindow:
    def __init__(self, root, project=PROJECT_DIR, state=None):
        self.root, self.project = root, Path(project)
        self.env = ensure_env(self.project)
        self.store = Store(Path(state) if state else self.project / ".launchpad")
        self.entries = catalog()
        self.messages = queue.SimpleQueue()
        self.selected, self.busy, self.running_job = None, False, None
        self.cleaning, self.closing, self.last_event, self.last_gc = False, False, 0, 0.0
        self.repository = tk.StringVar(value=next(iter(self.entries)))
        self.mode = tk.StringVar(value=next(iter(MODES)))
        self.ttl = tk.StringVar(value="900")
        self.trace_label = tk.StringVar()
        self.pause = tk.BooleanVar(value=False)
        self.history = tk.StringVar()
        self.status = tk.StringVar(value="就绪")
        self.config_status = tk.StringVar()
        self.artifact_status = tk.StringVar(value="尚未生成预览或交付包")
        root.title("Repo Launchpad · 仓库试跑与交付")
        root.geometry("850x675")
        root.minsize(760, 575)
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.build()
        self.refresh_config(choose=True)
        self.refresh_history(select_latest=True)
        self.tick()

    def build(self):
        panel = ttk.Frame(self.root, padding=(18, 13))
        panel.pack(fill="both", expand=True)
        panel.columnconfigure(0, weight=1)
        panel.rowconfigure(5, weight=1)
        top = ttk.Frame(panel)
        top.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        ttk.Label(top, text="仓库试跑与交付", font=("Microsoft YaHei UI", 17, "bold")).pack(side="left")
        ttk.Button(top, text="编辑 .env", command=self.edit_env).pack(side="right")
        ttk.Button(top, text="刷新配置", command=lambda: self.refresh_config(choose=True)).pack(side="right", padx=6)
        ttk.Button(top, text="Trace 与效果总结", command=self.open_trace).pack(side="right")

        inputs = ttk.LabelFrame(panel, text="新建试跑", padding=(12, 8))
        inputs.grid(row=1, column=0, sticky="ew")
        inputs.columnconfigure(1, weight=1)
        ttk.Label(inputs, text="公开 GitHub 仓库").grid(row=0, column=0, sticky="w", padx=(0, 10))
        ttk.Combobox(inputs, textvariable=self.repository, values=tuple(self.entries)).grid(row=0, column=1, sticky="ew")
        ttk.Label(inputs, text="运行模式").grid(row=1, column=0, sticky="w", pady=6)
        modes = ttk.Frame(inputs)
        modes.grid(row=1, column=1, sticky="ew", pady=6)
        chooser = ttk.Combobox(modes, textvariable=self.mode, values=tuple(MODES), state="readonly", width=23)
        chooser.pack(side="left", padx=(0, 10))
        chooser.bind("<<ComboboxSelected>>", lambda _: self.mode_changed())
        ttk.Label(modes, textvariable=self.config_status).pack(side="left")
        ttk.Label(inputs, text="验收要求").grid(row=2, column=0, sticky="nw")
        self.requirement = tk.Text(inputs, height=2, wrap="word", relief="solid", borderwidth=1,
                                   font=("Microsoft YaHei UI", 10))
        self.requirement.grid(row=2, column=1, sticky="ew")
        options = ttk.Frame(inputs)
        options.grid(row=3, column=1, sticky="ew", pady=(7, 0))
        ttk.Label(options, text="预览保留（秒）").pack(side="left")
        ttk.Entry(options, textvariable=self.ttl, width=8).pack(side="left", padx=(6, 10))
        ttk.Checkbutton(options, text="受信项目构建后暂停", variable=self.pause).pack(side="left")
        ttk.Label(options, text="实验标签（选填）").pack(side="left", padx=(10, 3))
        ttk.Entry(options, textvariable=self.trace_label, width=11).pack(side="left")
        self.start_btn = ttk.Button(options, text="开始试跑", command=self.start)
        self.start_btn.pack(side="right")

        top_status = ttk.Frame(panel)
        top_status.grid(row=2, column=0, sticky="ew", pady=(10, 5))
        ttk.Label(top_status, text="历史任务").pack(side="left")
        self.history_box = ttk.Combobox(top_status, textvariable=self.history, state="readonly", width=33)
        self.history_box.pack(side="left", padx=8)
        self.history_box.bind("<<ComboboxSelected>>", self.choose_job)
        self.spinner = ttk.Progressbar(top_status, mode="indeterminate", length=86)
        self.spinner.pack(side="right")

        commands = ttk.Frame(panel)
        commands.grid(row=3, column=0, sticky="ew", pady=(0, 6))
        self.resume_btn = ttk.Button(commands, text="恢复任务", command=self.resume)
        self.cancel_btn = ttk.Button(commands, text="取消任务", command=self.cancel)
        self.preview_btn = ttk.Button(commands, text="打开效果展示", command=self.preview)
        self.stop_btn = ttk.Button(commands, text="关闭预览", command=self.stop)
        self.save_btn = ttk.Button(commands, text="另存 ZIP", command=self.save_bundle)
        self.replay_btn = ttk.Button(commands, text="打开 / 重放 ZIP", command=self.replay_bundle)
        self.trace_btn = ttk.Button(commands, text="当前 Trace", command=lambda: self.open_trace(self.selected))
        for button in (self.resume_btn, self.cancel_btn, self.preview_btn, self.stop_btn, self.save_btn, self.replay_btn, self.trace_btn):
            button.pack(side="left", padx=(0, 6))
        ttk.Label(panel, textvariable=self.artifact_status, wraplength=710).grid(row=4, column=0, sticky="w", pady=(0, 6))

        log_frame = ttk.LabelFrame(panel, text="运行与验收记录", padding=6)
        log_frame.grid(row=5, column=0, sticky="nsew")
        self.log = tk.Text(log_frame, state="disabled", wrap="word", height=7, font=("Consolas", 10))
        scroll = ttk.Scrollbar(log_frame, orient="vertical", command=self.log.yview)
        self.log.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.log.pack(side="left", fill="both", expand=True)
        ttk.Label(panel, textvariable=self.status, wraplength=720).grid(row=6, column=0, sticky="w", pady=(7, 0))

    def open_trace(self, job=None):
        from .trace_ui import TraceWindow
        try:
            urls = tuple(dict.fromkeys((*self.entries, *(item["payload"]["entry"]["url"] for item in self.store.recent()))))
            TraceWindow(self.root, self.store.root, urls, job)
        except (OSError, sqlite3.Error) as error:
            self.status.set(f"无法打开本地 Trace（{type(error).__name__}）。")

    def mode_changed(self):
        self.requirement.configure(state="normal" if MODES[self.mode.get()] == "model" else "disabled")

    def refresh_config(self, choose=False):
        try:
            Model(load_env(self.env))
            self.config_status.set("已读取模型配置，尚未测试服务连通性")
            if choose:
                self.mode.set(next(name for name, key in MODES.items() if key == "model"))
        except (LaunchError, ValueError, OSError):
            self.config_status.set("模型未配置或 .env 格式不正确")
        self.mode_changed()

    def edit_env(self):
        try:
            if os.name == "nt":
                subprocess.Popen(["notepad.exe", str(self.env)])
            else:
                open_local(self.env)
        except OSError as error:
            self.status.set(f"无法打开 .env：{error}")

    def refresh_history(self, select_latest=False):
        jobs = self.store.recent()
        self.history_box.configure(values=tuple(f"{job['id']}  ·  {job['payload']['entry']['name']}" for job in jobs))
        if select_latest and jobs:
            self.select(jobs[0]["id"])

    def choose_job(self, _):
        self.select(self.history.get().split()[0])

    def select(self, identity):
        job = self.store.read(identity)
        self.selected, self.last_event = identity, 0
        self.history.set(f"{identity}  ·  {job['payload']['entry']['name']}")
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")
        self.render_job(job)

    def append(self, value):
        self.log.configure(state="normal")
        self.log.insert("end", value + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def render_job(self, job):
        for event in self.store.events(job["id"]):
            if event["seq"] <= self.last_event:
                continue
            stamp = time.strftime("%H:%M:%S", time.localtime(event["stamp"]))
            title = STAGES.get(event["stage"], event["stage"])
            self.append(f"{stamp}  {title}" + ("\n" + json.dumps(event["detail"], ensure_ascii=False, indent=2) if event["detail"] else ""))
            self.last_event = event["seq"]
        checkpoint = job["checkpoint"]
        if job["stage"] == "retrying":
            notice = checkpoint.get("retry_notice", {})
            step = {"model": "模型调用", "dependency_download": "依赖下载"}.get(notice.get("step"), "当前步骤")
            artifact = f"{step}暂时中断，自动重试第 {notice.get('attempt', 1)} 次。无需补充材料。"
        elif job["stage"] == "paused" and checkpoint.get("retry_notice"):
            artifact = checkpoint["retry_notice"]["reason"]
        elif job["stage"] == "waiting_input":
            conditions = checkpoint.get("missing", [])
            artifact = "等待补充条件 · " + " ".join(item["instruction"] for item in conditions)
        elif checkpoint.get("showcase"):
            kind = KINDS.get(checkpoint.get("preview_kind"), "效果展示")
            suffix = "本机服务可用" if job["stage"] == "delivered" else "可离线查看，也可另存 ZIP"
            if checkpoint.get("core_status") == "passed":
                suffix += " · 核心验收通过"
            elif checkpoint.get("core_status") in {"failed", "incomplete", "unknown"}:
                suffix += " · 核心验收未完全通过"
            artifact = f"{kind}    ·    {suffix}"
        elif job["stage"] == "delivered":
            artifact = f"预览 {checkpoint['preview']}    ·    ZIP 可另存"
        elif checkpoint.get("bundle"):
            artifact = "预览已回收，交付 ZIP 仍可另存或重放。"
        else:
            artifact = f"当前任务：{STAGES.get(job['stage'], job['stage'])}"
        self.artifact_status.set(artifact)
        self.buttons(job)

    def buttons(self, job=None):
        stage = job["stage"] if job else None
        idle = not self.busy and not self.closing
        self.resume_btn.configure(text="补齐后继续" if stage == "waiting_input" else "恢复任务")
        legacy_public = (job and stage == "showcase_ready" and job["payload"]["mode"] == "model"
                         and job["payload"]["entry"].get("intake") == "public")
        resumable = legacy_public or stage not in {None, "demo_ready", "delivered", "expired", "showcase_ready"}
        for widget, active in ((self.start_btn, idle), (self.resume_btn, idle and resumable),
                               (self.cancel_btn, bool(self.running_job) or idle and stage == "waiting_input"), (self.stop_btn, idle and stage == "delivered"),
                               (self.preview_btn, bool(job and (job["checkpoint"].get("showcase") or stage == "delivered"))),
                               (self.save_btn, idle and job and job["checkpoint"].get("bundle")), (self.replay_btn, idle),
                               (self.trace_btn, bool(job))):
            widget.state(["!disabled"] if active else ["disabled"])

    def perform(self, label, action, identity=None):
        if self.busy or self.closing:
            return
        self.busy, self.running_job = True, identity
        self.status.set(label + "…")
        self.spinner.start(12)
        self.buttons(self.store.read(self.selected) if self.selected else None)

        def target():
            try:
                result = action()
                self.messages.put(("action", label, result, None))
            except Exception as err:
                self.messages.put(("action", label, None, str(err)))
        threading.Thread(target=target, daemon=True).start()

    def tick(self):
        while not self.messages.empty():
            kind, label, result, error = self.messages.get()
            if kind == "close":
                if not error or messagebox.askyesno("未能关闭预览", "Docker 暂时无法回收预览。仍要退出窗口吗？", parent=self.root):
                    self.root.destroy()
                    return
                self.closing = False
            elif kind == "gc":
                self.cleaning = False
                continue
            else:
                self.busy, self.running_job = False, None
            self.spinner.stop()
            if error:
                self.status.set(label + "失败，请查看记录")
                self.append(f"{label}失败\n{error}")
            elif isinstance(result, dict) and "stage" in result:
                self.status.set(f"任务 {result['id']} · {STAGES.get(result['stage'], result['stage'])}")
            elif isinstance(result, str):
                self.status.set(label + "完成")
                self.append(result)
            else:
                self.status.set(label + "完成")
        if self.selected:
            self.render_job(self.store.read(self.selected))
        else:
            self.buttons()
        if not self.closing and not self.cleaning and time.monotonic() - self.last_gc >= 5:
            self.last_gc = time.monotonic()
            self.cleaning = True
            threading.Thread(target=self.reclaim, daemon=True).start()
        self.root.after(320, self.tick)

    def start(self):
        try:
            settings = load_env(self.env)
            payload = compose_payload(self.entries, self.repository.get(), MODES[self.mode.get()],
                                      self.requirement.get("1.0", "end-1c").strip(), self.ttl.get(), settings, self.trace_label.get())
            identity = self.store.create(payload)
            self.refresh_history()
            self.select(identity)
            paused = self.pause.get()
            self.perform("试跑", lambda: Engine(self.store, settings=settings).run(identity, pause_after_build=paused), identity)
        except (LaunchError, OSError, ValueError) as error:
            self.status.set(str(error))

    def resume(self):
        identity = self.selected
        try:
            settings = load_env(self.env)
            job = self.store.read(identity)
            payload = job["payload"]
            for item in job["checkpoint"].get("missing", []):
                if item["code"] != "demo_sample":
                    continue
                key = item["scenario"]
                target = self.store.work(identity) / ("demo-input-" + key) / "user.txt"
                if target.is_file():
                    continue
                path = filedialog.askopenfilename(parent=self.root, title=f"场景 {key} · 选择可用于公开演示的 UTF-8 文本样例")
                if not path:
                    return
                with Path(path).open("rb") as file:
                    sample = file.read(16385)
                require(0 < len(sample) <= 16384, "演示样例应为 1 至 16384 字节的 UTF-8 文本。")
                sample.decode("utf-8")
                target.write_bytes(sample)
            if payload["mode"] == "model" and not payload.get("core_acceptance") and payload["entry"].get("intake") != "public":
                Model(settings)
            self.perform("恢复任务", lambda: Engine(self.store, settings=settings).run(identity, resume=True), identity)
        except (LaunchError, OSError, ValueError) as error:
            self.status.set(str(error))

    def cancel(self):
        if self.running_job:
            self.store.cancellation(self.running_job, True)
            self.status.set(f"已请求取消任务 {self.running_job}，正在等待安全停止…")
        elif self.selected and self.store.read(self.selected)["stage"] == "waiting_input":
            Engine(self.store).abandon_pending(self.selected)
            self.render_job(self.store.read(self.selected))

    def preview(self):
        job = self.store.read(self.selected)
        local = job["checkpoint"].get("showcase")
        if local and Path(local).is_file():
            webbrowser.open(Path(local).resolve().as_uri())
            return
        url = job["checkpoint"].get("preview")
        if job["stage"] == "delivered" and url:
            webbrowser.open(url)

    def stop(self):
        identity = self.selected
        self.perform("关闭预览", lambda: Engine(self.store).expire(identity, force=True))

    def save_bundle(self):
        source = Path(self.store.read(self.selected)["checkpoint"]["bundle"])
        target = filedialog.asksaveasfilename(parent=self.root, title="另存交付 ZIP", initialfile="delivery.zip",
                                              defaultextension=".zip", filetypes=[("ZIP 交付包", "*.zip")])
        if target and source.resolve() != Path(target).resolve():
            self.perform("保存 ZIP", lambda: self.copy_bundle(source, target))

    @staticmethod
    def copy_bundle(source, target):
        shutil.copyfile(source, target)
        return f"已保存 ZIP\n{target}"

    def replay_bundle(self):
        checkpoint = self.store.read(self.selected)["checkpoint"] if self.selected else {}
        stored = Path(checkpoint["bundle"]) if checkpoint.get("bundle") else None
        path = filedialog.askopenfilename(parent=self.root, title="选择交付 ZIP（仅重放可信镜像）",
                                          initialdir=str(stored.parent) if stored else str(self.project),
                                          initialfile=stored.name if stored else "", filetypes=[("ZIP 交付包", "*.zip")])
        if path:
            self.perform("打开 / 重放 ZIP", lambda: self.verify_bundle(path))

    def verify_bundle(self, path):
        sandbox = Sandbox(f"launchpad-replay-{uuid.uuid4().hex[:12]}")
        try:
            with zipfile.ZipFile(path) as archive:
                if "manifest.json" not in archive.namelist() and "showcase.json" in archive.namelist():
                    # Re-render imported structured data. Do not open untrusted HTML straight from the ZIP.
                    imported = self.store.root / "imports"
                    imported.mkdir(exist_ok=True)
                    data = read_archive(archive, imported)
                    page = imported / f"{uuid.uuid4().hex}.html"
                    write(page, data)
                    webbrowser.open(page.resolve().as_uri())
                    return "已打开离线效果展示。此交付包没有运行镜像。"
                origin = manifest_from(archive).get("launchpad_job")
            job = None
            if isinstance(origin, str):
                try:
                    job = self.store.read(origin)
                except LaunchError:  # An exported bundle can be opened on another machine.
                    pass
            with trace_job(self.store.root, job, "bundle.manual_replay") if job else nullcontext():
                try:
                    manifest, _, results = reproduce(Path(path), sandbox)
                    evidence = json.dumps(results, ensure_ascii=False, indent=2)
                    require(all(item["passed"] for item in results), "ZIP 未通过复验\n" + evidence)
                    return f"重放验收通过 · {manifest['repo']}\n{evidence}"
                finally:
                    sandbox.down()
        except zipfile.BadZipFile:
            raise LaunchError("所选文件不是有效的交付 ZIP。") from None

    def reclaim(self, close=False):
        try:
            identities = self.store.open_previews() if close else self.store.select(expired=True)
            for identity in identities:
                try:
                    Engine(self.store).expire(identity, force=close)
                except Exception:
                    if close:
                        raise
            self.messages.put(("close" if close else "gc", "回收预览", None, None))
        except Exception as error:
            self.messages.put(("close" if close else "gc", "回收预览", None, str(error)))

    def close(self):
        if self.closing:
            return
        if self.busy:
            messagebox.showinfo("任务正在执行", "请等待操作完成，或先点击取消任务。", parent=self.root)
            return
        if self.cleaning:
            self.root.after(400, self.close)
            return
        if not self.store.open_previews():
            self.root.destroy()
            return
        self.closing = True
        self.status.set("正在关闭本机预览，已交付 ZIP 将保留…")
        threading.Thread(target=lambda: self.reclaim(close=True), daemon=True).start()


def main():
    if not graph_available() and not first_run_dependencies():
        return 1
    root = tk.Tk()
    try:
        LaunchpadWindow(root)
    except (LaunchError, OSError, ValueError) as error:
        root.withdraw()
        messagebox.showerror("Repo Launchpad 无法启动", str(error), parent=root)
        root.destroy()
        return 1
    root.mainloop()
    return 0


def first_run_dependencies():
    root = tk.Tk()
    root.title("Repo Launchpad · 首次启动")
    root.resizable(False, False)
    panel = ttk.Frame(root, padding=20)
    panel.pack(fill="both", expand=True)
    ttk.Label(panel, text="正在安装项目本地的 LangGraph 运行依赖。").pack(anchor="w")
    status = tk.StringVar(value="需要联网，仅首次启动时安装。")
    ttk.Label(panel, textvariable=status).pack(anchor="w", pady=8)
    bar = ttk.Progressbar(panel, mode="indeterminate", length=300)
    bar.pack(fill="x")
    bar.start(20)
    root.protocol("WM_DELETE_WINDOW", lambda: None)
    answer = queue.SimpleQueue()
    ready = False

    def install():
        try:
            target = activate_local()
            target.mkdir(parents=True, exist_ok=True)
            result = subprocess.run([sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--no-input",
                                     "--timeout", "15", "--retries", "2", "--upgrade",
                                     "--target", str(target), "-r", str(PROJECT_DIR / "requirements.txt")],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    timeout=240, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            answer.put(result.returncode == 0)
        except (OSError, subprocess.TimeoutExpired):
            answer.put(False)

    def poll():
        nonlocal ready
        if answer.empty():
            root.after(150, poll)
            return
        bar.stop()
        ready = answer.get() and graph_available()
        if not ready:
            messagebox.showerror("运行依赖未安装", "请确认能访问 Python 包源且 Python 带有 pip，再重新双击窗口入口。", parent=root)
        root.destroy()

    threading.Thread(target=install, daemon=True).start()
    root.after(150, poll)
    root.mainloop()
    return ready
