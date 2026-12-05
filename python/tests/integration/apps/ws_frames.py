"""App under test for WebSocket frames: fragments, protocol errors and close codes.

``/ws/echo?conn=...`` sends each message back in a frame of the same type. When
the client leaves, the handler keeps its close code, and ``/closes/{conn}`` returns it.
``/ws/slow`` replies after a time longer than the close grace time of the server.
``/ws/stream`` sends text frames with no end after the first message.
``/ws/push`` sends text frames and never reads. ``/ws/cleanup`` reads to the
disconnect, then works for a time longer than the close grace time.
"""

from __future__ import annotations

import asyncio

from django_bolt import BoltAPI, WebSocket
from django_bolt.exceptions import HTTPException
from django_bolt.websocket import WebSocketDisconnect

api = BoltAPI()

# The close code that each handler got, by connection id.
closes: dict[str, int] = {}


@api.get("/health")
async def health():
    return {"status": "ok"}


@api.get("/closes/{connection_id}")
async def close_code(connection_id: str):
    if connection_id not in closes:
        raise HTTPException(status_code=404, detail="not closed")
    return {"code": closes[connection_id]}


@api.websocket("/ws/echo")
async def echo(websocket: WebSocket, conn: str):
    await websocket.accept()
    try:
        while True:
            message = await websocket.receive()
            if message.get("text") is not None:
                await websocket.send_text(message["text"])
            else:
                await websocket.send_bytes(message["bytes"])
    except WebSocketDisconnect as exc:
        closes[conn] = exc.code


@api.websocket("/ws/slow")
async def slow(websocket: WebSocket):
    await websocket.accept()
    message = await websocket.receive_text()
    await asyncio.sleep(3)
    await websocket.send_text(message)


@api.websocket("/ws/stream")
async def stream(websocket: WebSocket):
    await websocket.accept()
    await websocket.receive_text()
    while True:
        await websocket.send_text("tick")
        await asyncio.sleep(0.01)


@api.websocket("/ws/push")
async def push(websocket: WebSocket):
    await websocket.accept()
    while True:
        await websocket.send_text("tick")
        await asyncio.sleep(0.01)


@api.websocket("/ws/cleanup")
async def cleanup(websocket: WebSocket):
    await websocket.accept()
    try:
        while True:
            await websocket.send_text(await websocket.receive_text())
    except WebSocketDisconnect:
        await asyncio.sleep(3)
