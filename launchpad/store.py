"""SQLite checkpoints, events and one worker per job across processes."""
import json
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from .spec import LaunchError, job_id, require


class Store:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        with self.db() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript('''
            CREATE TABLE IF NOT EXISTS jobs (
              id TEXT PRIMARY KEY, payload TEXT NOT NULL, stage TEXT NOT NULL,
              checkpoint TEXT NOT NULL, cancel INTEGER NOT NULL DEFAULT 0,
              created REAL NOT NULL, expires REAL
            );
            CREATE TABLE IF NOT EXISTS events (
              seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL,
              stamp REAL NOT NULL, stage TEXT NOT NULL, detail TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS events_job ON events(id, seq);
            ''')

    @contextmanager
    def db(self):
        conn = sqlite3.connect(self.root / "jobs.sqlite3", timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def create(self, payload):
        identity = uuid.uuid4().hex[:12]
        stamp = time.time()
        with self.db() as conn:
            conn.execute("INSERT INTO jobs(id,payload,stage,checkpoint,created) VALUES (?,?,?,?,?)",
                         (identity, json.dumps(payload), "queued", "{}", stamp))
            conn.execute("INSERT INTO events(id,stamp,stage,detail) VALUES (?,?,?,?)", (identity, stamp, "queued", "{}"))
        return identity

    def read(self, identity):
        with self.db() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id(identity),)).fetchone()
        require(row is not None, "Unknown job")
        raw = dict(row)
        return {**raw, "payload": json.loads(raw["payload"]), "checkpoint": json.loads(raw["checkpoint"])}

    def update(self, identity, stage, checkpoint, *, expires=None, **detail):
        with self.db() as conn:
            conn.execute("UPDATE jobs SET stage=?,checkpoint=?,expires=? WHERE id=?",
                         (stage, json.dumps(checkpoint), expires, job_id(identity)))
            conn.execute("INSERT INTO events(id,stamp,stage,detail) VALUES (?,?,?,?)",
                         (identity, time.time(), stage, json.dumps(detail)))

    def events(self, identity):
        self.read(identity)
        with self.db() as conn:
            rows = conn.execute("SELECT * FROM events WHERE id=? ORDER BY seq", (identity,)).fetchall()
        return [{**dict(row), "detail": json.loads(row["detail"])} for row in rows]

    def select(self, *, expired=False):
        with self.db() as conn:
            clause = "stage='delivered' AND expires<=?" if expired else "stage='queued'"
            rows = conn.execute(f"SELECT id FROM jobs WHERE {clause} ORDER BY created", (time.time(),) if expired else ()).fetchall()
        return [row["id"] for row in rows]

    def recent(self, limit=40):
        with self.db() as conn:
            rows = conn.execute("SELECT id FROM jobs ORDER BY created DESC LIMIT ?", (limit,)).fetchall()
        return [self.read(row["id"]) for row in rows]

    def open_previews(self):
        with self.db() as conn:
            rows = conn.execute("SELECT id FROM jobs WHERE stage='delivered' ORDER BY created").fetchall()
        return [row["id"] for row in rows]

    def cancellation(self, identity, flag):
        self.read(identity)
        with self.db() as conn:
            conn.execute("UPDATE jobs SET cancel=? WHERE id=?", (int(flag), identity))

    def work(self, identity):
        path = self.root / "jobs" / job_id(identity)
        path.mkdir(parents=True, exist_ok=True)
        return path

    @contextmanager
    def lease(self, identity):
        path = self.work(identity) / "worker.lock"
        with path.open("a+b") as lock:
            if os.fstat(lock.fileno()).st_size == 0:
                lock.write(b"0")
                lock.flush()
            lock.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise LaunchError("Another worker holds this job") from None
            yield
