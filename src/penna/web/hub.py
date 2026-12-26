"""Bounded per-connection WebSocket broadcast hub with soft/hard backpressure."""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Protocol

from starlette.websockets import WebSocketDisconnect

__all__ = [
    "HARD_QUEUE_BYTES",
    "HARD_QUEUE_FRAMES",
    "SOFT_QUEUE_BYTES",
    "SOFT_QUEUE_FRAMES",
    "WsClient",
    "WsHub",
]

SOFT_QUEUE_FRAMES = 256
HARD_QUEUE_FRAMES = 1024
SOFT_QUEUE_BYTES = 1 * 1024 * 1024
HARD_QUEUE_BYTES = 16 * 1024 * 1024
WRITE_TIMEOUT_S = 30.0


class WebSocketLike(Protocol):
    """Minimal WebSocket interface satisfied by Starlette WebSocket and test doubles."""

    async def send_text(self, data: str) -> None: ...
    async def close(self, code: int = 1000, reason: str | None = None) -> None: ...


@dataclass(eq=False)
class WsClient:
    """Single WebSocket subscriber with a bounded outgoing queue and dedicated writer task."""

    client_id: str
    socket: WebSocketLike
    soft_frames: int = SOFT_QUEUE_FRAMES
    hard_frames: int = HARD_QUEUE_FRAMES
    soft_bytes: int = SOFT_QUEUE_BYTES
    hard_bytes: int = HARD_QUEUE_BYTES
    _queue: asyncio.Queue[tuple[str, int] | None] = field(init=False, repr=False)
    _queued_bytes: int = field(default=0, init=False)
    _closed: bool = field(default=False, init=False)
    _dropped_count: int = field(default=0, init=False)
    _writer_task: asyncio.Task[None] | None = field(default=None, init=False, repr=False)
    _loop: asyncio.AbstractEventLoop | None = field(default=None, init=False, repr=False)
    _loop_thread_id: int | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        self._queue = asyncio.Queue(maxsize=self.hard_frames + 8)

    @property
    def dropped_count(self) -> int:
        return self._dropped_count

    @property
    def closed(self) -> bool:
        return self._closed

    def start(self, on_disconnect: Callable[[WsClient], None]) -> None:
        """Start the dedicated background writer loop for this WebSocket client."""
        if self._writer_task is None:
            self._loop = asyncio.get_running_loop()
            self._loop_thread_id = threading.get_ident()
            self._writer_task = asyncio.create_task(self._write_loop(on_disconnect))

    def _enqueue_on_loop(self, serialized: str, frame_bytes: int, droppable: bool) -> bool:
        if self._closed:
            return False
        qsize = self._queue.qsize()
        if droppable and (qsize >= self.soft_frames or self._queued_bytes + frame_bytes >= self.soft_bytes):
            self._dropped_count += 1
            return False
        if qsize >= self.hard_frames or self._queued_bytes + frame_bytes >= self.hard_bytes:
            self.mark_slow_and_close()
            return False
        try:
            self._queue.put_nowait((serialized, frame_bytes))
        except asyncio.QueueFull:
            self.mark_slow_and_close()
            return False
        self._queued_bytes += frame_bytes
        return True

    def enqueue(self, serialized: str, *, droppable: bool) -> bool:
        """Queue a JSON text frame; drops droppable frames above soft cap and closes client above hard cap."""
        if self._closed:
            return False
        frame_bytes = len(serialized.encode("utf-8"))
        loop = self._loop
        if loop is not None and self._loop_thread_id is not None and threading.get_ident() != self._loop_thread_id:
            if loop.is_closed():
                return False
            loop.call_soon_threadsafe(self._enqueue_on_loop, serialized, frame_bytes, droppable)
            return True
        return self._enqueue_on_loop(serialized, frame_bytes, droppable)

    def mark_slow_and_close(self) -> None:
        """Close a stalled subscriber with policy-violation status 1008 without blocking broadcast."""
        if self._closed:
            return
        self._closed = True
        while not self._queue.empty():
            with contextlib.suppress(asyncio.QueueEmpty):
                self._queue.get_nowait()
        self._queued_bytes = 0
        with contextlib.suppress(asyncio.QueueFull):
            self._queue.put_nowait(None)
        asyncio.create_task(self._close_socket(1008, "too slow"))

    async def close(self, code: int = 1000, reason: str = "") -> None:
        """Gracefully stop the writer task and close the underlying WebSocket."""
        if not self._closed:
            self._closed = True
            with contextlib.suppress(asyncio.QueueFull):
                self._queue.put_nowait(None)
        task = self._writer_task
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await self._close_socket(code, reason)

    async def _close_socket(self, code: int, reason: str) -> None:
        with contextlib.suppress(OSError, RuntimeError, WebSocketDisconnect):
            await self.socket.close(code=code, reason=reason)

    async def _write_loop(self, on_disconnect: Callable[[WsClient], None]) -> None:
        try:
            while True:
                item = await self._queue.get()
                if item is None:
                    break
                payload, frame_bytes = item
                self._queued_bytes = max(0, self._queued_bytes - frame_bytes)
                async with asyncio.timeout(WRITE_TIMEOUT_S):
                    await self.socket.send_text(payload)
        except (asyncio.CancelledError, TimeoutError, OSError, RuntimeError, WebSocketDisconnect):
            pass
        finally:
            self._closed = True
            on_disconnect(self)


class WsHub:
    """Fan-out broadcast hub managing connected WebSocket clients."""

    def __init__(self) -> None:
        self._clients: dict[str, WsClient] = {}
        self._seq: int = 0

    @property
    def client_count(self) -> int:
        return len(self._clients)

    def register(self, client_id: str, socket: WebSocketLike) -> WsClient:
        """Register a connected client and start its isolated writer task."""
        client = WsClient(client_id=client_id, socket=socket)
        self._clients[client_id] = client
        client.start(self._remove)
        return client

    def unregister(self, client_id: str) -> None:
        """Remove a client from the active broadcast set."""
        self._clients.pop(client_id, None)

    def _remove(self, client: WsClient) -> None:
        existing = self._clients.get(client.client_id)
        if existing is client:
            self._clients.pop(client.client_id, None)

    def send_to(self, client: WsClient, event_type: str, payload: Mapping[str, object]) -> bool:
        """Send a single load-bearing frame directly to one client."""
        self._seq += 1
        frame = {"type": event_type, "seq": self._seq, **payload}
        serialized = json.dumps(frame, ensure_ascii=False, default=str)
        return client.enqueue(serialized, droppable=False)

    def broadcast(
        self,
        event_type: str,
        payload: Mapping[str, object],
        *,
        droppable: bool = False,
    ) -> int:
        """Broadcast an event to all connected clients without blocking on slow subscribers."""
        if not self._clients:
            return 0
        self._seq += 1
        frame = {"type": event_type, "seq": self._seq, **payload}
        serialized = json.dumps(frame, ensure_ascii=False, default=str)
        sent = 0
        for client in list(self._clients.values()):
            if client.enqueue(serialized, droppable=droppable):
                sent += 1
        return sent

    async def close_all(self) -> None:
        """Close every active WebSocket client cleanly during server shutdown."""
        clients = list(self._clients.values())
        self._clients.clear()
        for client in clients:
            await client.close(code=1001, reason="server shutting down")
