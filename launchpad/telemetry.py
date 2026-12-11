"""Local, content-free tracing for jobs, workers and model calls."""
import contextvars
import json
import logging
import math
import re
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path


TRACE_VERSION = "0.11.0"
_CURRENT = contextvars.ContextVar("launchpad_trace", default=None)
_LOGGER = logging.getLogger(__name__)
_WARNED = False
_SAFE_STRING = re.compile(r"[a-zA-Z0-9_.:/-]{1,120}\Z")
_SECRETS = re.compile(r"(?i)(?:^|[/_:.-])(?:sk|ark|ghp|gho|xoxb)[_-][a-z0-9_\-]{14,}|AIza[0-9A-Za-z_-]{20,}")
_ATTRIBUTE_KEYS = frozenset({
    "outcome", "phase", "kind", "operation", "mode", "resumed", "reused_image", "reused_checkpoint", "reused_preview",
    "attempt", "checks", "passed_checks", "checkout_reused", "repo", "commit", "model", "role", "revision", "route",
    "http_status", "expected_status", "method", "error_type", "reason_code", "timeout_ms", "exit_code", "bytes",
    "input_tokens", "output_tokens", "total_tokens", "reasoning_tokens", "cache_tokens", "finish_reason", "provided_usage",
    "repair_deployment", "repair_checks", "run_kind", "startup_probes", "cancelled", "trigger", "baseline_count",
    "response_kind", "response_items", "contract_attempts", "correction", "degraded", "core_state", "reused_steps",
    "browser_actions", "input_mode", "artifact", "transfer_ms",
})


def failure_warning():
    global _WARNED
    if not _WARNED:
        _LOGGER.warning("Local trace storage unavailable; execution will continue without those spans.")
        _WARNED = True


def safe_text(value):
    return value if isinstance(value, str) and _SAFE_STRING.fullmatch(value) and not _SECRETS.search(value) else None


def clean_attributes(attrs):
    result = {}
    for key, value in attrs.items():
        if key not in _ATTRIBUTE_KEYS:
            continue
        if type(value) is bool or type(value) is int and -(2 ** 53) < value < 2 ** 53:
            result[key] = value
        elif type(value) is float and math.isfinite(value):
            result[key] = value
        elif safe_text(value) is not None:
            result[key] = value
    return result


def trace_label(value):
    clean = safe_text(value)
    return clean if clean and len(clean) <= 40 and re.fullmatch(r"[A-Za-z0-9_.-]+", clean) else ""


def current():
    return _CURRENT.get()


class TraceDB:
    def __init__(self, root):
        self.path = Path(root) / "trace.sqlite3"
        with self.db() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript('''
            CREATE TABLE IF NOT EXISTS traces (
              job_id TEXT PRIMARY KEY, trace_id TEXT NOT NULL UNIQUE, repo TEXT NOT NULL, revision TEXT NOT NULL,
              mode TEXT NOT NULL, workload TEXT NOT NULL, label TEXT NOT NULL, created_ns INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS spans (
              id TEXT PRIMARY KEY, trace_id TEXT NOT NULL, run_id TEXT NOT NULL, parent TEXT,
              name TEXT NOT NULL, start_ns INTEGER NOT NULL, end_ns INTEGER, elapsed_ms REAL,
              status TEXT NOT NULL, attrs TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS spans_trace_start ON spans(trace_id, start_ns);
            CREATE INDEX IF NOT EXISTS trace_order ON traces(created_ns);
            ''')

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(self.path, timeout=1.0)) as conn:
            conn.row_factory = sqlite3.Row
            with conn:
                yield conn

    def register(self, job):
        payload = job["payload"]
        with self.db() as conn:
            conn.execute("INSERT OR IGNORE INTO traces VALUES (?,?,?,?,?,?,?,?)", (
                job["id"], uuid.uuid4().hex, safe_text(payload["entry"]["url"]) or "unknown",
                safe_text(payload["entry"]["commit"]) or "unknown", safe_text(payload["mode"]) or "unknown",
                "custom" if payload["requirement"] else "baseline", trace_label(payload.get("trace_label")),
                round(job["created"] * 1_000_000_000),
            ))
            return conn.execute("SELECT trace_id FROM traces WHERE job_id=?", (job["id"],)).fetchone()[0]

    def abandon(self, trace_id):
        # Called only under the task lease on a new invocation. Never infer an
        # elapsed time from the gap between process loss and this invocation.
        with self.db() as conn:
            conn.execute("UPDATE spans SET status='interrupted' WHERE trace_id=? AND status='running'", (trace_id,))

    def start(self, item):
        with self.db() as conn:
            conn.execute("INSERT INTO spans VALUES (?,?,?,?,?,?,NULL,NULL,'running',?)", (
                item.id, item.trace_id, item.run_id, item.parent, item.name, item.start_ns, json.dumps(item.attrs)))

    def finish(self, item):
        with self.db() as conn:
            conn.execute("UPDATE spans SET end_ns=?,elapsed_ms=?,status=?,attrs=? WHERE id=?", (
                time.time_ns(), round((time.perf_counter_ns() - item.start_perf_ns) / 1e6, 3),
                item.status, json.dumps(item.attrs), item.id))

    def snapshot(self, *, job_id=None, mode=None, repo=None, label=None, limit=200):
        where, values = [], []
        for column, value in (("job_id", job_id), ("mode", mode), ("repo", repo), ("label", label)):
            if value is not None:
                where.append(f"{column}=?")
                values.append(value)
        clause = " WHERE " + " AND ".join(where) if where else ""
        limit = max(1, min(int(limit), 1000))
        with self.db() as conn:
            conn.execute("BEGIN")  # One consistent read across both tables.
            traces = [dict(x) for x in conn.execute(
                "SELECT * FROM traces" + clause + " ORDER BY created_ns DESC LIMIT ?", (*values, limit))]
            ids = [row["trace_id"] for row in traces]
            spans = [dict(x) for x in conn.execute("SELECT * FROM spans WHERE trace_id IN (" + ",".join("?" for _ in ids)
                                                  + ") ORDER BY start_ns,id", ids)] if ids else []
        for item in spans:
            item["attrs"] = json.loads(item["attrs"])
        return {"schema": 1, "limit": limit, "traces": traces, "spans": spans}

    def pin(self, trace_id, commit):
        if re.fullmatch(r"[0-9a-f]{40}", commit):
            with self.db() as conn:
                conn.execute("UPDATE traces SET revision=? WHERE trace_id=? AND revision='unknown'", (commit, trace_id))


class Span:
    def __init__(self, db=None, trace_id=None, run_id=None, parent=None, name="noop", **attrs):
        self.db, self.trace_id, self.parent, self.name = db, trace_id, parent, name
        self.id = uuid.uuid4().hex[:16] if db else None
        self.run_id = run_id or self.id
        self.start_ns, self.start_perf_ns = time.time_ns(), time.perf_counter_ns()
        self.status, self.attrs = "ok", clean_attributes(attrs) if db else {}

    def add(self, **attrs):
        if self.db:
            self.attrs.update(clean_attributes(attrs))

    def result(self, status, **attrs):
        self.status = status
        self.add(**attrs)

    def pin(self, commit):
        if self.db:
            try:
                self.db.pin(self.trace_id, commit)
            except (OSError, sqlite3.Error):
                failure_warning()


_NOOP = Span()


@contextmanager
def bind_span(item):
    try:
        item.db.start(item)
    except (sqlite3.Error, OSError):
        failure_warning()
        yield _NOOP
        return
    token = _CURRENT.set(item)
    try:
        yield item
    except BaseException as error:
        if item.status == "ok":
            status = "cancelled" if type(error).__name__ == "Cancelled" else "interrupted" if isinstance(error, KeyboardInterrupt) else "error"
            item.result(status, error_type=type(error).__name__)
        raise
    finally:
        _CURRENT.reset(token)
        try:
            item.db.finish(item)
        except (sqlite3.Error, OSError):
            failure_warning()


@contextmanager
def observe(name, *, parent=None, **attrs):
    anchor = parent if parent is not None else current()
    if not anchor or not anchor.db:
        yield _NOOP
        return
    with bind_span(Span(anchor.db, anchor.trace_id, anchor.run_id, anchor.id, name, **attrs)) as item:
        yield item


@contextmanager
def trace_job(root, job, operation="job.run", **attrs):
    try:
        db = TraceDB(root)
        identity = db.register(job)
        if operation == "job.run":
            db.abandon(identity)
    except (sqlite3.Error, OSError):
        failure_warning()
        yield _NOOP
        return
    with bind_span(Span(db, identity, name=operation, revision=TRACE_VERSION, **attrs)) as item:
        yield item
