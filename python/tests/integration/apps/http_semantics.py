"""App under test for requests that only a raw TCP client can send.

TestClient cannot send HTTP/1.0, the target ``*``, a method that Bolt does
not route, or a request with no Host or two. ``/items`` reads the request body
for each method. ``/plain`` reads nothing of the request. ``/ws`` is a
WebSocket route. The app at ``/mounted`` reads the body and sends back the method.
"""

from __future__ import annotations

from django_bolt import BoltAPI, Request, WebSocket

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


@api.websocket("/ws")
async def ws(websocket: WebSocket):
    await websocket.accept()
    await websocket.send_text("hi")
    await websocket.close()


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
