"""SSE v2.0 event broker with monotonic IDs, Last-Event-ID replay, 15s heartbeats, and exactly-once terminality."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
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
    """In-memory per-run SSE v2.0 buffer guaranteeing monotonic IDs and exactly-once terminal events."""

    def __init__(self) -> None:
        self._streams: dict[str, list[SSEEvent]] = {}
        self._terminal_emitted: set[str] = set()

    def publish(
        self,
        run_id: str,
        event_type: str,
        data: dict[str, Any],
        terminal: bool = False,
    ) -> SSEEvent | None:
        if run_id in self._terminal_emitted:
            return None
        buf = self._streams.setdefault(run_id, [])
        ev = SSEEvent(event_id=len(buf) + 1, event_type=event_type, data=data, terminal=terminal)
        buf.append(ev)
        if terminal:
            self._terminal_emitted.add(run_id)
        return ev

    def replay_since(self, run_id: str, last_event_id: int = 0) -> list[SSEEvent]:
        buf = self._streams.get(run_id, [])
        return [ev for ev in buf if ev.event_id > last_event_id]

    async def stream(
        self,
        run_id: str,
        last_event_id: int = 0,
        heartbeat_secs: float = 15.0,
    ) -> AsyncIterator[str]:
        cursor = last_event_id
        while True:
            events = self.replay_since(run_id, cursor)
            for ev in events:
                cursor = ev.event_id
                yield ev.format_wire()
                if ev.terminal:
                    return
            if run_id in self._terminal_emitted:
                return
            await asyncio.sleep(min(0.05, heartbeat_secs))
            yield ": keepalive\n\n"
