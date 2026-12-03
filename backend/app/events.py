"""In-process pub/sub so the dashboard gets step updates live (Server-Sent Events).

The pipeline runs in worker threads; subscribers are asyncio queues on the server loop.
"""
import asyncio
import threading
from typing import Any

from . import db

_subs: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = set()
_lock = threading.Lock()


def subscribe(loop: asyncio.AbstractEventLoop) -> asyncio.Queue:
    q: asyncio.Queue = asyncio.Queue(maxsize=1000)
    with _lock:
        _subs.add((loop, q))
    return q


def unsubscribe(q: asyncio.Queue) -> None:
    with _lock:
        for item in list(_subs):
            if item[1] is q:
                _subs.discard(item)


def publish(kind: str, payload: dict) -> None:
    msg = {"kind": kind, **payload}
    with _lock:
        targets = list(_subs)
    for loop, q in targets:
        try:
            loop.call_soon_threadsafe(q.put_nowait, msg)
        except Exception:  # loop closed or queue full: drop
            pass


def emit(run_id: str, step: str, status: str, message: str = "", data: Any = None) -> None:
    """Record a step event and push it to live subscribers."""
    ev = db.add_event(run_id, step, status, message, data)
    publish("event", ev)


def run_changed(run_id: str, **fields: Any) -> None:
    db.update_run(run_id, **fields)
    run = db.get_run(run_id)
    if run:
        publish("run", {"run": run})
