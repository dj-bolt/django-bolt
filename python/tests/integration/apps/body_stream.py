"""SPIKE app for ``request.stream()`` on a real socket.

Each upload gives a ``log`` entry, so a test can read what a handler saw after
its client went away.
"""

from __future__ import annotations

import asyncio
import hashlib
import resource
import time

import msgspec

from django_bolt import BoltAPI, Request

api = BoltAPI()
log: list[dict] = []


class Item(msgspec.Struct):
    name: str


@api.get("/health")
async def health():
    return {"status": "ok"}


@api.get("/log")
async def read_log():
    return {"log": log, "peak_mib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024}


@api.post("/json")
async def small_json(item: Item):
    return {"name": item.name}


@api.post("/json-sync")
def small_json_sync(item: Item):
    return {"name": item.name}


@api.post("/buffered")
async def buffered(request: Request):
    body = request.body
    return {"size": len(body), "sha256": hashlib.sha256(body).hexdigest(), "chunks": 1}


@api.post("/stream")
async def stream(request: Request, delay: float = 0.0):
    digest = hashlib.sha256()
    size = chunks = largest = 0
    entry = {"route": "stream", "outcome": "running"}
    log.append(entry)
    try:
        async for chunk in request.stream():
            digest.update(chunk)
            size += len(chunk)
            chunks += 1
            largest = max(largest, len(chunk))
            if delay:
                await asyncio.sleep(delay)
        entry["outcome"] = "complete"
    except Exception as exc:
        entry["outcome"] = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        entry.update(size=size, chunks=chunks, at=time.monotonic())
    return {"size": size, "sha256": digest.hexdigest(), "chunks": chunks, "largest": largest}


@api.post("/early")
async def early(request: Request):
    """Return after the first chunk."""
    async for chunk in request.stream():
        return {"first": len(chunk)}


@api.post("/raise")
async def raise_mid_stream(request: Request):
    async for _chunk in request.stream():
        raise ValueError("handler failed mid-stream")


@api.post("/typed")
async def typed(request: Request, item: Item):
    """A typed body puts the body in memory. ``stream()`` then gives one chunk."""
    chunks = [chunk async for chunk in request.stream()]
    return {"name": item.name, "chunks": len(chunks), "size": sum(map(len, chunks))}


@api.post("/body-and-stream")
async def body_and_stream(request: Request):
    chunks = [chunk async for chunk in request.stream()]
    return {"body": len(request.body), "chunks": len(chunks)}


@api.post("/sync")
def sync_handler(request: Request):
    """A sync handler gets the body from memory, as one chunk."""
    return {"sizes": [len(chunk) for chunk in request.stream()]}
