import asyncio, msgspec
from django_bolt import BoltAPI
api = BoltAPI()
class Item(msgspec.Struct): name: str
@api.get("/health")
async def health(): return {"ok": 1}
@api.post("/json")
async def j(item: Item): return {"name": item.name}
@api.post("/json-await")
async def ja(item: Item):
    await asyncio.sleep(0)
    return {"name": item.name}
