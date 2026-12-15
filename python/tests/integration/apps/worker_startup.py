"""Delay the second worker so a pool of persistent connections can miss it."""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path

from django_bolt import BoltAPI


@asynccontextmanager
async def lifespan(app: BoltAPI):
    if os.environ["DJANGO_BOLT_PROCESS_ID"] == "0":
        Path("first-started").touch()
    else:
        while not Path("first-started").exists():
            await asyncio.sleep(0.01)
        if os.environ.get("HOLD_SECOND"):
            while not Path("release").exists():
                await asyncio.sleep(0.01)
        else:
            await asyncio.sleep(0.4)
        Path("second-started").touch()
    yield


api = BoltAPI(lifespan=lifespan)


@api.get("/health")
async def health():
    return {"status": "ok"}


@api.get("/pid")
async def pid():
    return {"pid": os.getpid(), "both_started": Path("second-started").exists()}
