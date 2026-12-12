"""App under test for TestClient and runbolt reading the same settings.

``tests.integration.parity_cases`` sends the same requests to this app in
process and over a real server, and expects the same answers.
"""

from __future__ import annotations

from typing import Annotated

from django_bolt import BoltAPI, Request, WebSocket
from django_bolt.exceptions import HTTPException
from django_bolt.param_functions import Cookie, Header
from django_bolt.responses import JSON
from django_bolt.websocket import WebSocketDisconnect

api = BoltAPI()

# The close code that the handler of ``/ws/echo`` got, by connection id.
ws_closes: dict[str, int] = {}


@api.get("/health")
async def health():
    return {"status": "ok"}


@api.post("/echo-len")
async def echo_len(request: Request):
    return {"len": len(request.body)}


@api.get("/headers")
async def headers(request: Request):
    return {"count": len(request.headers)}


@api.get("/plain")
async def plain():
    return {"ok": True}


@api.get("/remote")
async def remote(request: Request):
    return {"remote": request.META["REMOTE_ADDR"]}


@api.get("/utf8-header")
async def utf8_header():
    return JSON({"ok": True}, headers={"X-Name": "日本"})


@api.websocket("/ws")
async def ws(websocket: WebSocket):
    await websocket.accept()
    await websocket.close()


@api.websocket("/ws/declared")
async def ws_declared(
    websocket: WebSocket,
    x_tag: Annotated[str, Header()] = "none",
    session: Annotated[str, Cookie()] = "none",
):
    await websocket.accept()
    await websocket.close()


@api.websocket("/ws/echo")
async def ws_echo(websocket: WebSocket, conn: str):
    await websocket.accept()
    try:
        while True:
            message = await websocket.receive()
            if message.get("text") is not None:
                await websocket.send_text(message["text"])
            else:
                await websocket.send_bytes(message["bytes"])
    except WebSocketDisconnect as exc:
        ws_closes[conn] = exc.code


@api.get("/ws/closes/{conn}")
async def ws_close_code(conn: str):
    if conn not in ws_closes:
        raise HTTPException(status_code=404, detail="not closed")
    return {"code": ws_closes[conn]}
