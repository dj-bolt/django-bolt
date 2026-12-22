"""App under test for worker recycling with writes that carry an id.

``/write/{write_id}`` appends its id to the file in ``WRITE_LOG`` and answers
it. A short sleep keeps connections waiting while a worker is replaced.
"""

from __future__ import annotations

import os
import time

from django_bolt import BoltAPI

api = BoltAPI()


@api.get("/health")
async def health():
    return {"status": "ok"}


@api.post("/write/{write_id}")
def write(write_id: str):
    time.sleep(0.02)
    descriptor = os.open(os.environ["WRITE_LOG"], os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(descriptor, f"{write_id} {os.getpid()}\n".encode())
    finally:
        os.close(descriptor)
    return {"id": write_id, "pid": os.getpid()}
