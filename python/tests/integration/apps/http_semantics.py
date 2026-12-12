"""App under test for requests that only a raw TCP client can send.

TestClient cannot send HTTP/1.0, the target ``*``, a method that Bolt does
not route, or a request with no Host or two. ``/items`` reads the request body
for each method. ``/upload`` reads a multipart body. ``/plain`` reads nothing of the request. ``/ws`` is a
WebSocket route. The app at ``/mounted`` reads the body and sends back the method.
``/slow``, ``/stream`` and ``/ws/echo`` take more time than the short connection
timeouts of the timeout tests.
"""

from __future__ import annotations

import asyncio
from typing import Annotated

from django_bolt import BoltAPI, Request, StreamingResponse, WebSocket
from django_bolt.param_functions import File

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


@api.post("/upload")
async def upload(files: Annotated[list[dict], File(alias="file")]):
    return {"sizes": [file["size"] for file in files]}


@api.websocket("/ws")
async def ws(websocket: WebSocket):
    await websocket.accept()
    await websocket.send_text("hi")
    await websocket.close()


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


async def method_app(scope, receive, send):
    if scope["type"] != "http":
        return
    while (await receive()).get("more_body"):
        pass
    body = scope["method"].encode()
    headers = [(b"content-type", b"text/plain"), (b"content-length", str(len(body)).encode())]
    await send({"type": "http.response.start", "status": 200, "headers": headers})
    await send({"type": "http.response.body", "body": body})


api.mount_asgi("/mounted", method_app)
