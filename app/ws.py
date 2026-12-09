"""WebSocket connection manager and SQLite-backed JSON event emitter."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from typing import Any

from fastapi import WebSocket

from app.db import ReliefDatabase
from app.models import AuctionEvent


class WebSocketManager:
    """Manages active WebSocket subscribers (global and per-job) and broadcasts JSON events."""

    def __init__(self) -> None:
        self._global_connections: set[WebSocket] = set()
        self._job_connections: dict[str, set[WebSocket]] = defaultdict(set)
        self._lock = asyncio.Lock()

    async def connect(self, websocket: WebSocket, job_id: str | None = None) -> None:
        await websocket.accept()
        async with self._lock:
            if job_id:
                self._job_connections[job_id].add(websocket)
            else:
                self._global_connections.add(websocket)

    async def disconnect(self, websocket: WebSocket, job_id: str | None = None) -> None:
        async with self._lock:
            if job_id:
                self._job_connections[job_id].discard(websocket)
                if not self._job_connections[job_id]:
                    self._job_connections.pop(job_id, None)
            else:
                self._global_connections.discard(websocket)

    async def broadcast(self, event: AuctionEvent) -> None:
        payload = event.model_dump(mode="json")
        async with self._lock:
            targets = list(self._global_connections) + list(
                self._job_connections.get(event.job_id, set())
            )

        stale: list[WebSocket] = []
        for ws in targets:
            try:
                await ws.send_json(payload)
            except Exception:
                stale.append(ws)

        if stale:
            async with self._lock:
                for ws in stale:
                    self._global_connections.discard(ws)
                    if event.job_id in self._job_connections:
                        self._job_connections[event.job_id].discard(ws)


class EventEmitter:
    """Sequenced event emitter that persists every step to SQLite and streams via WebSocket."""

    def __init__(self, db: ReliefDatabase, ws_manager: WebSocketManager) -> None:
        self.db = db
        self.ws_manager = ws_manager
        self._sequences: dict[str, int] = {}
        self._lock = asyncio.Lock()

    def reset_sequences(self) -> None:
        self._sequences.clear()

    async def emit(
        self,
        *,
        job_id: str,
        event_type: str,
        agent: str,
        payload: dict[str, Any],
    ) -> AuctionEvent:
        async with self._lock:
            if job_id not in self._sequences:
                self._sequences[job_id] = await self.db.get_max_event_sequence(job_id)
            self._sequences[job_id] += 1
            seq = self._sequences[job_id]

        event = AuctionEvent(
            job_id=job_id,
            sequence=seq,
            event_type=event_type,
            agent=agent,
            payload=payload,
        )
        await self.db.save_event(event)
        await self.ws_manager.broadcast(event)
        return event
