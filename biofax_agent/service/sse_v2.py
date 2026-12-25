"""SSE v2.0 event broker: monotonic IDs, Last-Event-ID replay, 15 s heartbeats, exactly-once terminality.

Thread-safe (runs execute on worker threads while the ASGI loop streams) and optionally persisted to
JSONL so a reloaded page or restarted server replays the exact same events with zero duplicates.
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator

SSE_HEADERS = {
    "Content-Type": "text/event-stream; charset=utf-8",
    "Cache-Control": "no-cache, no-transform",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


@dataclass(frozen=True)
class SSEEvent:
    event_id: int
    event_type: str
    data: dict[str, Any]
    terminal: bool = False

    def format_wire(self) -> str:
        payload = json.dumps(self.data, separators=(",", ":"))
        return f"id: {self.event_id}\nevent: {self.event_type}\ndata: {payload}\n\n"


class SSEEventBroker:
    """Per-run SSE v2.0 buffer guaranteeing monotonic IDs and exactly-once terminal events."""

    def __init__(self, persist_dir: str | Path | None = None) -> None:
        self._streams: dict[str, list[SSEEvent]] = {}
        self._terminal_emitted: set[str] = set()
        self._lock = threading.RLock()
        self._persist_dir = Path(persist_dir) if persist_dir else None
        if self._persist_dir:
            self._persist_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ persistence
    def _path(self, run_id: str) -> Path | None:
        if self._persist_dir is None:
            return None
        return self._persist_dir / (re.sub(r"[^A-Za-z0-9_-]", "_", run_id) + ".events.jsonl")

    def _hydrate(self, run_id: str) -> None:
        """Load a previously persisted run into memory (caller holds the lock)."""
        if run_id in self._streams:
            return
        p = self._path(run_id)
        if p is None or not p.exists():
            return
        buf: list[SSEEvent] = []
        for line in p.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            buf.append(SSEEvent(int(rec["id"]), str(rec["type"]), dict(rec["data"]), bool(rec["terminal"])))
        self._streams[run_id] = buf
        if any(e.terminal for e in buf):
            self._terminal_emitted.add(run_id)

    def has_run(self, run_id: str) -> bool:
        with self._lock:
            self._hydrate(run_id)
            return run_id in self._streams

    # ------------------------------------------------------------------ publish / replay
    def publish(
        self,
        run_id: str,
        event_type: str,
        data: dict[str, Any],
        terminal: bool = False,
    ) -> SSEEvent | None:
        with self._lock:
            self._hydrate(run_id)
            if run_id in self._terminal_emitted:
                return None
            buf = self._streams.setdefault(run_id, [])
            ev = SSEEvent(event_id=len(buf) + 1, event_type=event_type, data=data, terminal=terminal)
            buf.append(ev)
            if terminal:
                self._terminal_emitted.add(run_id)
            p = self._path(run_id)
            if p is not None:
                with p.open("a", encoding="utf-8") as fh:
                    fh.write(
                        json.dumps({"id": ev.event_id, "type": ev.event_type, "data": ev.data, "terminal": ev.terminal}) + "\n"
                    )
            return ev

    def replay_since(self, run_id: str, last_event_id: int = 0) -> list[SSEEvent]:
        with self._lock:
            self._hydrate(run_id)
            return [ev for ev in self._streams.get(run_id, []) if ev.event_id > last_event_id]

    def is_terminal(self, run_id: str) -> bool:
        with self._lock:
            self._hydrate(run_id)
            return run_id in self._terminal_emitted

    async def stream(
        self,
        run_id: str,
        last_event_id: int = 0,
        heartbeat_secs: float = 15.0,
        poll_secs: float = 0.2,
        is_alive: Callable[[], bool] | None = None,
        on_orphan: Callable[[], None] | None = None,
    ) -> AsyncIterator[str]:
        """Yield events after `last_event_id`; a `: keepalive` comment only after `heartbeat_secs` of silence.

        With `is_alive`, a run that has no terminal event and no live worker (server restart / crashed worker) is orphaned:
        `on_orphan` publishes the terminal `run_failed` so the stream ends instead of sending keepalives forever.
        """
        cursor = last_event_id
        idle = 0.0
        dead_polls = 0
        while True:
            events = self.replay_since(run_id, cursor)
            for ev in events:
                cursor = ev.event_id
                idle = 0.0
                yield ev.format_wire()
                if ev.terminal:
                    return
            if not events and self.is_terminal(run_id):
                return
            if not events and is_alive is not None and not is_alive():
                dead_polls += 1
                if dead_polls >= 2 and on_orphan is not None:  # two consecutive polls: not a start/finish race
                    on_orphan()
                    dead_polls = 0
                    continue
            else:
                dead_polls = 0
            await asyncio.sleep(poll_secs)
            idle += poll_secs
            if idle >= heartbeat_secs:
                idle = 0.0
                yield ": keepalive\n\n"
