import asyncio, hashlib, threading, time
from django_bolt import BoltAPI, Request, StreamingResponse
from django_bolt.exceptions import RequestBodyTooLarge
api = BoltAPI()
mw = BoltAPI(prefix="/mw", django_middleware=["django.middleware.common.CommonMiddleware"])
def force(a, *paths):
    """Set the plan bit that registration refuses, to probe the shape."""
    for m, route, hid, _ in a._routes:
        if route in paths:
            a._handler_middleware[hid].update(streams_body=True, needs_body=False, can_sync_dispatch=False)
def hash_sync(request):
    d, n, c = hashlib.sha256(), 0, 0
    for chunk in request.stream():
        d.update(chunk); n += len(chunk); c += 1
    return {"size": n, "chunks": c, "sha": d.hexdigest()[:8], "thread": threading.current_thread().name}
@api.get("/health")
async def health(): return {"ok": 1}
@api.post("/catch413")
async def catch413(request: Request):
    n = 0
    try:
        async for c in request.stream(): n += len(c)
    except RequestBodyTooLarge: return {"caught": True, "n": n}
    return {"n": n}
@api.post("/echo")
async def echo(request: Request):
    async def gen():
        try:
            async for c in request.stream(): yield str(len(c)).encode() + b"\n"
        except Exception as e: yield repr(e).encode()
    return StreamingResponse(gen(), media_type="text/plain")
@api.post("/sync-inline")
def sync_inline(request: Request): return hash_sync(request)
@api.post("/sync-pool")
def sync_pool(request: Request):
    time.sleep(0)  # makes the handler "blocking" for the analysis
    return hash_sync(request)
@api.post("/sync-worker")
async def sync_worker(request: Request): return await asyncio.to_thread(hash_sync, request)
@mw.post("/sync-lane")
def sync_lane(request: Request): return hash_sync(request)
@mw.post("/async")
async def mw_async(request: Request):
    n = c = 0
    async for chunk in request.stream(): n += len(chunk); c += 1
    return {"size": n, "chunks": c}
force(api, "/sync-inline", "/sync-pool", "/sync-worker", "/echo")
print("lane:", [ (r, mw._handler_middleware[h]["can_lane_dispatch"]) for _, r, h, _ in mw._routes])
force(mw, "/mw/sync-lane", "/mw/async")
api.mount("", mw)
