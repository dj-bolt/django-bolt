"""App under test for a mounted app that calls ``sys.exit()``.

The mounts share one event loop. ``/works`` awaits, so it needs that loop.
"""

from __future__ import annotations

import asyncio
import sys

from django_bolt import BoltAPI

api = BoltAPI()


@api.get("/health")
async def health():
    return {"status": "ok"}


async def exits(scope, receive, send):
    sys.exit("exit-reason")


async def works(scope, receive, send):
    await asyncio.sleep(0)
    await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
    await send({"type": "http.response.body", "body": b"ok"})


api.mount_asgi("/exits", exits)
api.mount_asgi("/works", works)
