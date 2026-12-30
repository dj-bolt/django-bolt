"""App under test for ``request.stream()``: one route for each way that a handler can run.

``/log`` gives what the last ``/stream`` handler saw, also after its client went away.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import AsyncIterable, Iterable
from typing import Annotated

from django.http import HttpResponse

from django_bolt import BoltAPI, Depends, Request, StreamingResponse
from django_bolt.exceptions import RequestBodyTooLarge
from django_bolt.views import APIView

api = BoltAPI()
common = BoltAPI(prefix="/common", django_middleware=["django.middleware.common.CommonMiddleware"])
csrf = BoltAPI(prefix="/csrf", django_middleware=["django.middleware.csrf.CsrfViewMiddleware"])


class BodyReader:
    """Third-party Django middleware that reads the whole body."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.GET.get("deny"):
            return HttpResponse("denied", status=403)
        size = len(request.body)
        response = self.get_response(request)
        response["x-body-size"] = str(size)
        return response


reader = BoltAPI(prefix="/reader", django_middleware=[f"{__name__}.BodyReader"])
log: list[dict] = []


async def hash_async(chunks: AsyncIterable[bytes]) -> dict:
    digest, size, count = hashlib.sha256(), 0, 0
    async for chunk in chunks:
        digest.update(chunk)
        size += len(chunk)
        count += 1
    return {"size": size, "sha256": digest.hexdigest(), "chunks": count}


def hash_sync(chunks: Iterable[bytes]) -> dict:
    digest, size, count = hashlib.sha256(), 0, 0
    for chunk in chunks:
        digest.update(chunk)
        size += len(chunk)
        count += 1
    return {"size": size, "sha256": digest.hexdigest(), "chunks": count}


@api.get("/health")
async def health():
    return {"status": "ok"}


@api.get("/log")
async def read_log():
    return {"log": log}


@api.post("/buffered")
async def buffered(request: Request):
    body = request.body
    return {"size": len(body), "sha256": hashlib.sha256(body).hexdigest(), "chunks": 1}


@api.post("/stream")
async def stream(request: Request, delay: float = 0.0):
    entry = {"outcome": "running", "size": 0}
    log.append(entry)
    digest, chunks = hashlib.sha256(), 0
    try:
        async for chunk in request.stream():
            digest.update(chunk)
            entry["size"] += len(chunk)
            chunks += 1
            if delay:
                await asyncio.sleep(delay)
        entry["outcome"] = "complete"
    except Exception as exc:
        entry["outcome"] = type(exc).__name__
        raise
    return {"size": entry["size"], "sha256": digest.hexdigest(), "chunks": chunks}


@api.post("/sync")
def sync_route(request: Request):
    return hash_sync(request.stream())


@api.post("/sync-args/{number}")
def sync_with_arguments(request: Request, number: int, factor: int = 1):
    return {**hash_sync(request.stream()), "product": number * factor}


@api.post("/thread")
async def in_a_thread(request: Request):
    return await asyncio.to_thread(hash_sync, request.stream())


@api.post("/for-on-loop")
async def sync_loop_in_async_handler(request: Request):
    return hash_sync(request.stream())


@common.post("/async")
async def common_async(request: Request):
    return await hash_async(request.stream())


@common.post("/sync")
def common_sync(request: Request):
    return hash_sync(request.stream())


@csrf.post("/async")
async def csrf_async(request: Request):
    return await hash_async(request.stream())


@csrf.post("/sync")
def csrf_sync(request: Request):
    return hash_sync(request.stream())


@reader.post("/async")
async def reader_async(request: Request):
    return await hash_async(request.stream())


@reader.post("/sync")
def reader_sync(request: Request):
    return hash_sync(request.stream())


async def body_digest(request: Request) -> dict:
    return await hash_async(request.stream())


@api.post("/dependency")
async def dependency(result: Annotated[dict, Depends(body_digest)]):
    return result


def sync_body_digest(request: Request) -> dict:
    return hash_sync(request.stream())


def nested_digest(result: Annotated[dict, Depends(sync_body_digest)]) -> dict:
    return result


async def no_value() -> None:
    return None


@api.post("/sync-dependency")
async def sync_dependency(result: Annotated[dict, Depends(sync_body_digest)]):
    return result


@api.post("/sync-dependency-nested")
async def sync_dependency_nested(result: Annotated[dict, Depends(nested_digest)]):
    return result


@api.post("/sync-dependency-mixed")
def sync_dependency_mixed(
    result: Annotated[dict, Depends(sync_body_digest)], other: Annotated[None, Depends(no_value)]
):
    return result


@api.view("/view", methods=["POST"])
class AsyncView(APIView):
    async def post(self, request: Request):
        return await hash_async(request.stream())


@api.view("/view-sync", methods=["POST"])
class SyncView(APIView):
    def post(self):
        return hash_sync(self.request.stream())


@api.post("/echo")
async def echo(request: Request):
    async def upper():
        async for chunk in request.stream():
            yield chunk.upper()

    return StreamingResponse(upper(), media_type="text/plain")


@api.post("/echo-sync")
def echo_sync(request: Request):
    def upper():
        for chunk in request.stream():
            yield chunk.upper()

    return StreamingResponse(upper(), media_type="text/plain")


@api.post("/early")
async def early(request: Request):
    """Return after the first chunk."""
    async for chunk in request.stream():
        return {"first": len(chunk)}


@api.post("/raise")
async def raise_mid_stream(request: Request):
    async for _chunk in request.stream():
        raise ValueError("handler failed mid-stream")


@api.post("/twice")
async def twice(request: Request):
    return [await hash_async(request.stream()), await hash_async(request.stream())]


@api.post("/again-after-413")
async def again_after_413(request: Request):
    """Each read after the limit gives the same exception. None of them waits."""
    raised = 0
    for _ in range(3):
        try:
            await hash_async(request.stream())
        except RequestBodyTooLarge:
            raised += 1
    return {"raised": raised}


api.mount("", common)
api.mount("", csrf)
api.mount("", reader)
