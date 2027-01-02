"""Each worker reports its GC state when it starts to listen, even if it receives no requests."""

from __future__ import annotations

import asyncio
import gc
import json
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from django_bolt import BoltAPI, _core


async def report_worker() -> None:
    # The server freezes objects after lifespan startup and before it binds the listener.
    while not _core.server_listening():
        await asyncio.sleep(0.01)

    pid = os.getpid()
    report = {"slot": int(os.environ["DJANGO_BOLT_PROCESS_ID"]), "pid": pid, "frozen": gc.get_freeze_count()}
    # Both workers share the temporary project directory. Publish only complete reports.
    path = Path(f"gc-worker-{pid}.tmp")
    path.write_text(json.dumps(report))
    path.replace(path.with_suffix(".json"))


@asynccontextmanager
async def lifespan(app: BoltAPI) -> AsyncIterator[None]:
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(report_worker())
        yield


api = BoltAPI(lifespan=lifespan)


@api.get("/health")
async def health():
    return {"status": "ok", "pid": os.getpid()}


@api.get("/workers")
async def workers():
    return [json.loads(path.read_text()) for path in Path.cwd().glob("gc-worker-*.json")]
