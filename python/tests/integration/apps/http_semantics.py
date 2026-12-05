"""App under test for requests that only a raw TCP client can send.

``/items`` reads the request body for each method. ``/plain`` reads nothing of
the request.
``/slow``, ``/stream`` and ``/ws/echo`` take more time than the short connection
timeouts of the timeout tests.
"""

from __future__ import annotations

import asyncio

from django_bolt import BoltAPI, Request, StreamingResponse, WebSocket

api = BoltAPI()


@api.get("/health")
async def health():
    return {"status": "ok"}


@api.get("/plain")
def plain():
    return {"ok": True}


@api.get("/items")
@api.post("/items")
async def items(request: Request):
    return {"body": len(request.body)}


@api.get("/slow")
async def slow():
    await asyncio.sleep(2.5)
    return {"slept": True}


@api.get("/stream")
async def stream():
    async def chunks():
        for index in range(3):
            if index:
                await asyncio.sleep(1.5)
            yield f"chunk{index}\n"

    return StreamingResponse(chunks(), media_type="text/plain")


@api.websocket("/ws/echo")
async def ws_echo(websocket: WebSocket):
    await websocket.accept()
    async for message in websocket.iter_text():
        await websocket.send_text(message)
