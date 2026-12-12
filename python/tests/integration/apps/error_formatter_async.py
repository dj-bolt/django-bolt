"""Async error formatter app: the formatter suspends for errors from Rust and from Python."""

from __future__ import annotations

import asyncio

from django_bolt import BoltAPI
from django_bolt.auth import IsAuthenticated
from django_bolt.error_handlers import BoltError
from django_bolt.exceptions import HTTPException
from django_bolt.responses import JSON


async def formatter(error: BoltError, request) -> JSON:
    await asyncio.sleep(0.001)
    return JSON({"kind": error.kind, "path": request.path}, status_code=error.status)


api = BoltAPI(error_formatter=formatter)


@api.get("/health")
async def health():
    return {"status": "ok"}


@api.get("/private", guards=[IsAuthenticated()])
async def private() -> dict:
    return {}


@api.get("/conflict")
def conflict() -> dict:
    raise HTTPException(409, "Already exists")


@api.get("/conflict-async")
async def conflict_async() -> dict:
    await asyncio.sleep(0)
    raise HTTPException(409, "Already exists")
