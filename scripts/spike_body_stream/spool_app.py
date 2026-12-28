"""The same hash on PR 1037: read the spooled file in 64 KiB blocks, in an async handler."""
import hashlib
from django_bolt import BoltAPI, Request
api = BoltAPI()
@api.get("/health")
async def health(): return {"ok": 1}
@api.post("/spool")
async def spool(request: Request):
    d, n = hashlib.sha256(), 0
    with open(request.body_path, "rb") as f:
        while b := f.read(65536): d.update(b); n += len(b)
    return {"size": n, "sha256": d.hexdigest()}
