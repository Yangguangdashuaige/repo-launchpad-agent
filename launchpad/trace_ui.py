"""Local trace and evaluation viewer for the desktop application."""
import json
import sqlite3
import tkinter as tk
from datetime import datetime
from tkinter import filedialog, messagebox, ttk

from .telemetry import TraceDB, trace_label
from .trace_report import export_report, markdown, ms, percent, summarize


class TraceWindow:
    def __init__(self, parent, root, repositories, job=None):
        self.db = TraceDB(root)
        self.job = job
        self.window = tk.Toplevel(parent)
        self.window.title("Repo Launchpad · Trace 与效果总结")
        self.window.geometry("975x680")
        self.window.minsize(765, 460)
        self.mode = tk.StringVar(value="全部")
        self.repo = tk.StringVar(value="全部")
        self.label = tk.StringVar()
        self.message = tk.StringVar()
        header = ttk.Frame(self.window, padding=10)
        header.pack(fill="x")
        ttk.Label(header, text="仓库").pack(side="left")
        ttk.Combobox(header, values=("全部", *repositories), textvariable=self.repo, state="readonly", width=38).pack(side="left", padx=5)
        ttk.Combobox(header, values=("全部", "policy", "model"), textvariable=self.mode, state="readonly", width=9).pack(side="left", padx=5)
        ttk.Label(header, text="实验标签").pack(side="left")
        ttk.Entry(header, textvariable=self.label, width=13).pack(side="left", padx=5)
        ttk.Button(header, text="刷新", command=self.refresh).pack(side="left", padx=3)
        ttk.Button(header, text="导出总结 ZIP", command=self.export).pack(side="right")

        tabs = ttk.Notebook(self.window)
        tabs.pack(fill="both", expand=True, padx=10)
        overview = ttk.Frame(tabs, padding=8)
        detail = ttk.Frame(tabs, padding=8)
        tabs.add(overview, text="效果总结")
        tabs.add(detail, text="任务 Trace")
        self.overview = self.text(overview)
        self.detail_tab, self.tabs = detail, tabs
        selector = ttk.Frame(detail)
        selector.pack(fill="x", pady=(0, 8))
        ttk.Label(selector, text="任务").pack(side="left")
        self.selected = tk.StringVar()
        self.chooser = ttk.Combobox(selector, textvariable=self.selected, state="readonly", width=55)
        self.chooser.pack(side="left", padx=5)
        self.chooser.bind("<<ComboboxSelected>>", lambda _: self.render_trace())
        ttk.Button(selector, text="导出此任务", command=lambda: self.export(single=True)).pack(side="right")
        shape = ttk.Frame(detail)
        shape.pack(fill="both", expand=True)
        shape.columnconfigure(0, weight=1)
        shape.rowconfigure(0, weight=1)
        self.tree = ttk.Treeview(shape, columns=("start", "duration", "status"), selectmode="browse")
        for col, name, width in (("#0", "阶段与调用", 340), ("start", "开始时间", 145),
                                 ("duration", "耗时", 110), ("status", "结果", 100)):
            self.tree.heading(col, text=name)
            self.tree.column(col, width=width, stretch=col == "#0")
        scroll = ttk.Scrollbar(shape, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        self.tree.bind("<<TreeviewSelect>>", self.render_span)
        self.attributes = self.text(detail, height=7, expand=False)
        ttk.Label(self.window, textvariable=self.message, padding=(12, 6)).pack(fill="x")
        self.spans = {}
        self.snapshot = {"traces": [], "spans": []}
        self.refresh()
        if job:
            tabs.select(detail)

    @staticmethod
    def text(parent, height=12, expand=True):
        area = ttk.Frame(parent)
        area.pack(fill="both", expand=expand)
        widget = tk.Text(area, wrap="word", height=height, state="disabled", font=("Consolas", 10))
        bar = ttk.Scrollbar(area, orient="vertical", command=widget.yview)
        widget.configure(yscrollcommand=bar.set)
        widget.pack(side="left", fill="both", expand=True)
        bar.pack(side="right", fill="y")
        return widget

    @staticmethod
    def replace(widget, value):
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        widget.insert("end", value)
        widget.configure(state="disabled")

    def refresh(self):
        try:
            mode, repo, label = self.mode.get(), self.repo.get(), self.label.get().strip()
            if label and trace_label(label) != label:
                self.message.set("实验标签仅支持字母、数字、点、下划线和短横线，最多 40 字符。")
                return
            self.snapshot = self.db.snapshot(mode=None if mode == "全部" else mode, repo=None if repo == "全部" else repo,
                                             label=label or None)
            summary = summarize(self.snapshot)
            self.replace(self.overview, markdown(summary) if summary["jobs"] else "没有符合筛选条件的 Trace。新任务才会采集完整耗时，旧任务不会补造数据。")
            rows = {f"{row['job_id']} · {row['mode']} · {row['repo'].split('/')[-1]}": row["job_id"] for row in self.snapshot["traces"]}
            if self.job and self.job not in rows.values():
                single = self.db.snapshot(job_id=self.job)
                if single["traces"]:
                    rows[f"{self.job} · 当前任务"] = self.job
            for label_row, identity in rows.items():
                if identity == self.job:
                    self.selected.set(label_row)
                    break
            self.chooser.configure(values=tuple(rows))
            if self.selected.get() not in rows:
                self.selected.set(next(iter(rows), ""))
            self.render_trace()
            stats = summary["overall"]
            self.message.set(f"最近最多 200 条匹配 Trace · 已观测 {stats['jobs']} 个任务 · 展示交付 {percent(stats['preview_delivered'], stats['resolved'])}")
        except (OSError, sqlite3.Error) as error:
            self.message.set(f"无法读取 Trace（{type(error).__name__}）。")

    def render_trace(self):
        self.tree.delete(*self.tree.get_children())
        text = self.selected.get()
        identity = text.split(" · ")[0] if text else None
        data = self.db.snapshot(job_id=identity) if identity else {"spans": [], "traces": []}
        self.spans = {span["id"]: span for span in data["spans"]}
        for span in data["spans"]:
            parent = span["parent"]
            start = datetime.fromtimestamp(span["start_ns"] / 1e9).strftime("%H:%M:%S.%f")[:-3]
            label = span["name"]
            for key in ("operation", "role"):
                if span["attrs"].get(key):
                    label += f" · {span['attrs'][key]}"
            self.tree.insert(parent if parent and self.tree.exists(parent) else "", "end", iid=span["id"],
                             text=label, values=(start, ms(span["elapsed_ms"]), span["status"]),
                             open=span["name"] in {"job.run", "agent.workflow"})
        hint = f"Trace ID {data['traces'][0]['trace_id']}\n点击一个阶段查看属性。" if data["traces"] else "该任务尚未采集 Trace。"
        self.replace(self.attributes, hint)

    def render_span(self, _):
        selected = self.tree.selection()
        if selected:
            self.replace(self.attributes, json.dumps(self.spans[selected[0]], ensure_ascii=False, indent=2))

    def export(self, single=False):
        identity = self.selected.get().split(" · ")[0] if self.selected.get() else None
        try:
            data = self.db.snapshot(job_id=identity) if single and identity else self.snapshot
            if not data["traces"] or single and not identity:
                self.message.set("没有可导出的 Trace。")
                return
            path = filedialog.asksaveasfilename(parent=self.window, title="导出效果总结与 Trace", initialfile="launchpad-trace.zip",
                                                  defaultextension=".zip", filetypes=[("Trace 报告 ZIP", "*.zip")])
            if path:
                export_report(path, data)
                self.message.set("已导出 Markdown 总结、逐任务与逐 Span CSV、结构化 JSON。")
        except (OSError, sqlite3.Error) as error:
            messagebox.showerror("无法导出", type(error).__name__, parent=self.window)
