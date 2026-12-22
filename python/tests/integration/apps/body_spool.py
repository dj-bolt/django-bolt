"""App under test for BOLT_BODY_SPOOL_THRESHOLD on a real socket.

``/raw`` reports where the body was and what it held; ``/item`` decodes a
typed JSON body.
"""

from __future__ import annotations

import hashlib
import os

import msgspec

from django_bolt import BoltAPI, Request

api = BoltAPI()


@api.get("/health")
async def health():
    return {"status": "ok"}


@api.get("/spool")
async def spool():
    directory = os.environ["TMPDIR"]
    return {"files": sorted(os.listdir(directory))}


@api.post("/raw")
def raw(request: Request) -> dict:
    body = request.body
    return {
        "spooled": request.body_path is not None,
        "size": len(body),
        "sha256": hashlib.sha256(body).hexdigest(),
        "same": body == request["body"] == request.get("body"),
    }


class Item(msgspec.Struct):
    name: str
    tags: list[str]


@api.post("/item")
def item(request: Request, body: Item) -> dict:
    return {"spooled": request.body_path is not None, "name": body.name, "tags": body.tags}
