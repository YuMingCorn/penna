"""Bounded per-connection WebSocket broadcast hub with soft/hard backpressure."""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
from collections import deque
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
_FRAME_ENCODE = json.JSONEncoder(ensure_ascii=False, default=str).encode


class WebSocketLike(Protocol):
    """Minimal WebSocket interface satisfied by Starlette WebSocket and test doubles."""

    async def send_text(self, data: str) -> None: ...
    async def close(self, code: int = 1000, reason: str | None = None) -> None: ...


def _utf8_len(text: str) -> int:
    return len(text) if text.isascii() else len(text.encode("utf-8"))


@dataclass(slots=True, eq=False)
class WsClient:
    """Single WebSocket subscriber with a bounded outgoing queue and dedicated writer task."""

    client_id: str
    socket: WebSocketLike
    soft_frames: int = SOFT_QUEUE_FRAMES
    hard_frames: int = HARD_QUEUE_FRAMES
    soft_bytes: int = SOFT_QUEUE_BYTES
    hard_bytes: int = HARD_QUEUE_BYTES
    _frames: deque[str] = field(init=False, repr=False)
    _frame_sizes: deque[int] = field(init=False, repr=False)
    _waiter: asyncio.Future[None] | None = field(default=None, init=False, repr=False)
    _queued_bytes: int = field(default=0, init=False)
    _closed: bool = field(default=False, init=False)
    _dropped_count: int = field(default=0, init=False)
    _writer_task: asyncio.Task[None] | None = field(default=None, init=False, repr=False)
    _loop: asyncio.AbstractEventLoop | None = field(default=None, init=False, repr=False)
    _loop_thread_id: int | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        self._frames = deque()
        self._frame_sizes = deque()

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

    def _wake_writer(self) -> None:
        waiter = self._waiter
        if waiter is not None and not waiter.done():
            waiter.set_result(None)

    def _clear_pending(self) -> None:
        self._frames.clear()
        self._frame_sizes.clear()
        self._queued_bytes = 0

    def _enqueue_on_loop(self, serialized: str, frame_bytes: int, droppable: bool) -> bool:
        if self._closed:
            return False
        qsize = len(self._frames)
        if droppable and (qsize >= self.soft_frames or self._queued_bytes + frame_bytes >= self.soft_bytes):
            self._dropped_count += 1
            return False
        if qsize >= self.hard_frames or self._queued_bytes + frame_bytes >= self.hard_bytes:
            self.mark_slow_and_close()
            return False
        self._frames.append(serialized)
        self._frame_sizes.append(frame_bytes)
        self._queued_bytes += frame_bytes
        self._wake_writer()
        return True

    def _enqueue_sized(self, serialized: str, frame_bytes: int, *, droppable: bool) -> bool:
        if self._closed:
            return False
        loop = self._loop
        if loop is not None and self._loop_thread_id is not None and threading.get_ident() != self._loop_thread_id:
            if loop.is_closed():
                return False
            loop.call_soon_threadsafe(self._enqueue_on_loop, serialized, frame_bytes, droppable)
            return True
        return self._enqueue_on_loop(serialized, frame_bytes, droppable)

    def enqueue(self, serialized: str, *, droppable: bool) -> bool:
        """Queue a JSON text frame; drops droppable frames above soft cap and closes client above hard cap."""
        if self._closed:
            return False
        return self._enqueue_sized(serialized, _utf8_len(serialized), droppable=droppable)

    def mark_slow_and_close(self) -> None:
        """Close a stalled subscriber with policy-violation status 1008 without blocking broadcast."""
        if self._closed:
            return
        self._closed = True
        self._clear_pending()
        self._wake_writer()
        asyncio.create_task(self._close_socket(1008, "too slow"))

    async def close(self, code: int = 1000, reason: str = "") -> None:
        """Gracefully stop the writer task and close the underlying WebSocket."""
        if not self._closed:
            self._closed = True
            self._clear_pending()
            self._wake_writer()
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
        loop = asyncio.get_running_loop()
        loop_time = loop.time
        writer_task = asyncio.current_task()
        send_in_flight = False
        send_deadline = 0.0
        watchdog: asyncio.TimerHandle | None = None

        def _on_watchdog() -> None:
            nonlocal watchdog
            watchdog = None
            if not send_in_flight:
                return
            if send_deadline - loop_time() <= 0.0:
                if writer_task is not None and not writer_task.done():
                    writer_task.cancel()
                return
            watchdog = loop.call_at(send_deadline, _on_watchdog)

        try:
            while True:
                while not self._frames:
                    if self._closed:
                        return
                    waiter = loop.create_future()
                    self._waiter = waiter
                    try:
                        await waiter
                    finally:
                        if self._waiter is waiter:
                            self._waiter = None
                payload = self._frames.popleft()
                frame_bytes = self._frame_sizes.popleft()
                rem_bytes = self._queued_bytes - frame_bytes
                self._queued_bytes = rem_bytes if rem_bytes > 0 else 0
                send_deadline = loop_time() + WRITE_TIMEOUT_S
                send_in_flight = True
                if watchdog is None:
                    watchdog = loop.call_at(send_deadline, _on_watchdog)
                elif send_deadline < watchdog.when():
                    watchdog.cancel()
                    watchdog = loop.call_at(send_deadline, _on_watchdog)
                try:
                    await self.socket.send_text(payload)
                finally:
                    send_in_flight = False
        except (asyncio.CancelledError, TimeoutError, OSError, RuntimeError, WebSocketDisconnect):
            pass
        finally:
            if watchdog is not None:
                watchdog.cancel()
                watchdog = None
            self._closed = True
            self._clear_pending()
            self._wake_writer()
            on_disconnect(self)


class WsHub:
    """Fan-out broadcast hub managing connected WebSocket clients."""

    def __init__(self) -> None:
        self._clients: dict[str, WsClient] = {}
        self._clients_snapshot: tuple[WsClient, ...] = ()
        self._seq: int = 0

    @property
    def client_count(self) -> int:
        return len(self._clients)

    def register(self, client_id: str, socket: WebSocketLike) -> WsClient:
        """Register a connected client and start its isolated writer task."""
        client = WsClient(client_id=client_id, socket=socket)
        self._clients[client_id] = client
        self._clients_snapshot = tuple(self._clients.values())
        client.start(self._remove)
        return client

    def unregister(self, client_id: str) -> None:
        """Remove a client from the active broadcast set."""
        if self._clients.pop(client_id, None) is not None:
            self._clients_snapshot = tuple(self._clients.values())

    def _remove(self, client: WsClient) -> None:
        existing = self._clients.get(client.client_id)
        if existing is client:
            self._clients.pop(client.client_id, None)
            self._clients_snapshot = tuple(self._clients.values())

    def send_to(self, client: WsClient, event_type: str, payload: Mapping[str, object]) -> bool:
        """Send a single load-bearing frame directly to one client."""
        self._seq += 1
        frame = {"type": event_type, "seq": self._seq, **payload}
        serialized = _FRAME_ENCODE(frame)
        return client._enqueue_sized(serialized, _utf8_len(serialized), droppable=False)

    def broadcast(
        self,
        event_type: str,
        payload: Mapping[str, object],
        *,
        droppable: bool = False,
    ) -> int:
        """Broadcast an event to all connected clients without blocking on slow subscribers."""
        clients = self._clients
        if not clients:
            return 0
        snapshot = self._clients_snapshot
        if len(snapshot) != len(clients):
            snapshot = tuple(clients.values())
            self._clients_snapshot = snapshot
        self._seq += 1
        frame = {"type": event_type, "seq": self._seq, **payload}
        serialized = _FRAME_ENCODE(frame)
        frame_bytes = _utf8_len(serialized)
        cur_tid = threading.get_ident()
        sent = 0
        for client in snapshot:
            if client._closed:
                continue
            loop = client._loop
            tid = client._loop_thread_id
            if loop is not None and tid is not None and cur_tid != tid:
                if loop.is_closed():
                    continue
                loop.call_soon_threadsafe(client._enqueue_on_loop, serialized, frame_bytes, droppable)
                sent += 1
            elif client._enqueue_on_loop(serialized, frame_bytes, droppable):
                sent += 1
        return sent

    async def close_all(self) -> None:
        """Close every active WebSocket client cleanly during server shutdown."""
        clients = self._clients_snapshot if len(self._clients_snapshot) == len(self._clients) else tuple(self._clients.values())
        self._clients.clear()
        self._clients_snapshot = ()
        for client in clients:
            await client.close(code=1001, reason="server shutting down")
