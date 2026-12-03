"""Tiny SQLite store for runs and their step events."""
import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

_lock = threading.Lock()
_conn: sqlite3.Connection | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    status TEXT NOT NULL,           -- queued | running | fixed | failed | no_failure
    trigger TEXT NOT NULL,          -- workflow_run | pull_request | manual | demo
    repo TEXT NOT NULL,             -- owner/name or local path
    ref TEXT,                       -- branch
    sha TEXT,
    title TEXT,
    summary TEXT,
    root_cause TEXT,
    diff TEXT,
    pr_url TEXT,
    meta TEXT
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    ts REAL NOT NULL,
    step TEXT NOT NULL,             -- checkout | reproduce | analyze | fix | verify | pr | done
    status TEXT NOT NULL,           -- started | ok | error | info
    message TEXT,
    data TEXT
);
CREATE INDEX IF NOT EXISTS events_run ON events(run_id, id);
"""


def init(data_dir: Path) -> None:
    global _conn
    data_dir.mkdir(parents=True, exist_ok=True)
    _conn = sqlite3.connect(data_dir / "selfheal.db", check_same_thread=False)
    _conn.row_factory = sqlite3.Row
    _conn.executescript(SCHEMA)


def _db() -> sqlite3.Connection:
    assert _conn is not None, "db.init() not called"
    return _conn


def create_run(trigger: str, repo: str, ref: str | None, sha: str | None, title: str, meta: dict | None = None) -> str:
    run_id = uuid.uuid4().hex[:12]
    now = time.time()
    with _lock:
        _db().execute(
            "INSERT INTO runs (id, created_at, updated_at, status, trigger, repo, ref, sha, title, meta)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (run_id, now, now, "queued", trigger, repo, ref, sha, title, json.dumps(meta or {})),
        )
        _db().commit()
    return run_id


def update_run(run_id: str, **fields: Any) -> None:
    if not fields:
        return
    fields["updated_at"] = time.time()
    if "meta" in fields and not isinstance(fields["meta"], str):
        fields["meta"] = json.dumps(fields["meta"])
    cols = ", ".join(f"{k} = ?" for k in fields)
    with _lock:
        _db().execute(f"UPDATE runs SET {cols} WHERE id = ?", (*fields.values(), run_id))
        _db().commit()


def add_event(run_id: str, step: str, status: str, message: str = "", data: Any = None) -> dict:
    ts = time.time()
    with _lock:
        cur = _db().execute(
            "INSERT INTO events (run_id, ts, step, status, message, data) VALUES (?,?,?,?,?,?)",
            (run_id, ts, step, status, message, json.dumps(data) if data is not None else None),
        )
        _db().commit()
    return {"id": cur.lastrowid, "run_id": run_id, "ts": ts, "step": step, "status": status,
            "message": message, "data": data}


def _run_dict(row: sqlite3.Row) -> dict:
    d = dict(row)
    d["meta"] = json.loads(d["meta"] or "{}")
    return d


def get_run(run_id: str) -> dict | None:
    row = _db().execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
    return _run_dict(row) if row else None


def list_runs(limit: int = 100) -> list[dict]:
    rows = _db().execute("SELECT * FROM runs ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
    return [_run_dict(r) for r in rows]


def get_events(run_id: str, after_id: int = 0) -> list[dict]:
    rows = _db().execute(
        "SELECT * FROM events WHERE run_id = ? AND id > ? ORDER BY id", (run_id, after_id)
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["data"] = json.loads(d["data"]) if d["data"] else None
        out.append(d)
    return out
