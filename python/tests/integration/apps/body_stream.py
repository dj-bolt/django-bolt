"""App under test for ``request.stream()``: one route for each way that a handler can run.

``/log`` gives what the last ``/stream`` handler saw, also after its client went away.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import AsyncIterable, Iterable
from typing import Annotated

from django.http import HttpResponse
from django.utils.deprecation import MiddlewareMixin

from django_bolt import BoltAPI, Depends, Request, StreamingResponse
from django_bolt.exceptions import RequestBodyTimeout, RequestBodyTooLarge
from django_bolt.middleware import DjangoMiddleware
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


class Deny(MiddlewareMixin):
    """Django middleware that rejects a request with the query ``deny=1``."""

    def process_request(self, request):
        return HttpResponse("denied", status=403) if request.GET.get("deny") else None


class PassThrough:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)


CSRF = "django.middleware.csrf.CsrfViewMiddleware"
csrf_after_hook = BoltAPI(prefix="/csrf-after-hook", django_middleware=[f"{__name__}.Deny", CSRF])
csrf_after_call = BoltAPI(prefix="/csrf-after-call", django_middleware=[f"{__name__}.PassThrough", CSRF])
csrf_wrapped = BoltAPI(prefix="/csrf-wrapped", middleware=[DjangoMiddleware(CSRF)])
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


@csrf_after_hook.post("/async")
@csrf_after_call.post("/async")
@csrf_wrapped.post("/async")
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


@api.post("/echo-until-timeout")
async def echo_until_timeout(request: Request):
    """The generator handles the error of the upload, so its response is complete."""

    async def upper():
        try:
            async for chunk in request.stream():
                yield chunk.upper()
        except RequestBodyTimeout:
            yield b"TIMEOUT"

    return StreamingResponse(upper(), media_type="text/plain")


@api.view("/view-echo", methods=["POST"])
class EchoView(APIView):
    async def post(self):
        async def upper():
            async for chunk in self.request.stream():
                yield chunk.upper()

        return StreamingResponse(upper(), media_type="text/plain")


@api.view("/view-echo-sync", methods=["POST"])
class SyncEchoView(APIView):
    def post(self):
        def upper():
            for chunk in self.request.stream():
                yield chunk.upper()

        return StreamingResponse(upper(), media_type="text/plain")


@api.view("/view-generator", methods=["POST"])
class GeneratorView(APIView):
    async def post(self) -> AsyncIterable[dict]:
        async for chunk in self.request.stream():
            yield {"size": len(chunk)}


def next_chunk(request: Request) -> bytes:
    return next(request.stream())


def first_chunk(request: Request) -> bytes:
    """The analysis does not see the read, because a helper does it."""
    return next_chunk(request)


def nested_first_chunk(first: Annotated[bytes, Depends(first_chunk)]) -> bytes:
    return first


@api.post("/helper-dependency")
async def helper_dependency(request: Request, first: Annotated[bytes, Depends(first_chunk)]):
    return {"first": len(first), "rest": (await hash_async(request.stream()))["size"]}


@api.post("/helper-dependency-nested")
async def helper_dependency_nested(request: Request, first: Annotated[bytes, Depends(nested_first_chunk)]):
    return {"first": len(first), "rest": (await hash_async(request.stream()))["size"]}


@api.post("/early")
async def early(request: Request):
    """Return after the first chunk."""
    async for chunk in request.stream():
        return {"first": len(chunk)}


@api.post("/cancelled-reads")
async def cancelled_reads(request: Request):
    """Cancel many reads before they end. No byte goes away."""
    stream, body, cancelled = request.stream(), b"", 0
    while True:
        try:
            body += await asyncio.wait_for(anext(stream), timeout=0 if cancelled % 2 else 0.0005)
        except TimeoutError:
            cancelled += 1
            await asyncio.sleep(0)
        except StopAsyncIteration:
            return {"size": len(body), "sha256": hashlib.sha256(body).hexdigest(), "cancelled": cancelled}


@api.post("/cancelled-default")
async def cancelled_default(request: Request):
    """``anext`` with a default sends the cancellation to the awaitable of the stream."""
    try:
        await asyncio.wait_for(anext(request.stream(), b""), timeout=0.05)
    except TimeoutError:
        return {"timed_out": True, **await hash_async(request.stream())}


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
api.mount("", csrf_after_hook)
api.mount("", csrf_after_call)
api.mount("", csrf_wrapped)
api.mount("", reader)
