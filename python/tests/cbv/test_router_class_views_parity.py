"""A class view on a Router is the same as the class view on the API.

Each case registers the same classes one time on a BoltAPI and one time on a
Router that an API includes. The test compares the routes, the route metadata,
the OpenAPI schema and the HTTP answers.
"""

from __future__ import annotations

import json
import re
from typing import Annotated

import msgspec
import pytest

from django_bolt import APIView, BoltAPI, Router, ViewSet, action
from django_bolt.auth import APIKeyAuthentication, IsAuthenticated
from django_bolt.middleware import rate_limit
from django_bolt.pagination import PageNumberPagination, paginate
from django_bolt.params import Header, Query
from django_bolt.testing import TestClient

_ADDR = re.compile(r" at 0x[0-9a-f]+")
_SKIP_META = {"injector", "_sync_executor", "binder", "handler_id"}


class Item(msgspec.Struct):
    id: int
    name: str


class ItemIn(msgspec.Struct):
    name: str


ItemList = list[Item]


def _norm(value, depth=0):
    if isinstance(value, dict):
        return {str(k): _norm(v, depth + 1) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_norm(v, depth + 1) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if callable(value) and hasattr(value, "__qualname__"):
        return f"<callable {value.__qualname__}>"
    return _ADDR.sub("", repr(value))


def _define(reg, base: str):
    """Register the same classes on `reg` (a BoltAPI or a Router) below `base`."""
    auth = [APIKeyAuthentication(api_keys={"k1"})]

    @reg.view(f"{base}/hello/{{hid}}", tags=["hello"], name="hello")
    class HelloView(APIView):
        """Hello view."""

        status_code = 200

        async def get(self, request, hid: int, q: Annotated[str, Query()] = "x") -> dict:
            """Get hello."""
            return {"hid": hid, "q": q, "path": self.request.path}

        def post(self, request, hid: int, data: ItemIn) -> Item:
            return Item(id=hid, name=data.name)

        def delete(self, hid: int):
            return {"deleted": hid, "path": self.request.path}

    @reg.view(f"{base}/secure")
    class SecureView(APIView):
        auth = [APIKeyAuthentication(api_keys={"k1"})]
        guards = [IsAuthenticated()]

        async def get(self, request) -> dict:
            return {"secure": True}

        @rate_limit(rps=1000, burst=2000)
        def put(self, request) -> dict:
            return {"put": True}

    @reg.viewset(f"{base}/widgets", tags=["widgets"])
    class WidgetViewSet(ViewSet):
        pagination_class = PageNumberPagination

        async def list(self, request) -> list[Item]:
            return [Item(id=i, name=f"w{i}") for i in range(3)]

        def create(self, request, data: ItemIn) -> Item:
            return Item(id=9, name=data.name)

        async def retrieve(self, request, pk: int) -> Item:
            return Item(id=pk, name="one")

        def update(self, request, pk: int, data: ItemIn) -> Item:
            return Item(id=pk, name=data.name)

        async def partial_update(self, request, pk: int, data: ItemIn) -> Item:
            return Item(id=pk, name=data.name)

        def destroy(self, request, pk: int):
            return None

        @action(methods=["GET"], detail=False)
        def sync_ping(self, request) -> dict:
            return {"ping": self.action}

        @action(methods=["GET", "POST"], detail=True, path="act", name="acted", summary="Act", tags=["acts"])
        async def activate(self, request, pk: int, x_h: Annotated[str, Header(alias="x-h")] = "none") -> dict:
            """Activate it."""
            return {"pk": pk, "h": x_h, "action": self.action, "method": self.request.method}

        @action(methods=["GET"], detail=False, status_code=202, deprecated=True, response_model=ItemList)
        @paginate(PageNumberPagination)
        async def paged(self, request):
            return [Item(id=i, name="p") for i in range(5)]

        @action(methods=["GET"], detail=False)
        def noreq(self) -> dict:
            return {"noreq": self.request.path}

    @reg.viewset(
        f"{base}/locked/",
        name="locked",
        auth=auth,
        guards=[IsAuthenticated()],
        lookup_field="slug",
        status_code=200,
        validate_response=False,
        deprecated=True,
        include_in_schema=True,
    )
    class LockedViewSet(ViewSet):
        async def list(self, request):
            return [{"a": 1}]

        async def retrieve(self, request, slug: str):
            return {"slug": slug, "lookup": self.lookup_field}

        @action(methods=["POST"], detail=True, auth=[], guards=[])
        async def open(self, request, slug: str):
            return {"open": slug, "lookup": self.lookup_field}

        @action(methods=["GET"], detail=False)
        def closed(self, request):
            return {"closed": True}

    @reg.viewset(f"{base}/hidden", include_in_schema=False)
    class HiddenViewSet(ViewSet):
        def list(self, request) -> ItemList:
            return []

        @action(methods=["GET"], detail=False)
        def extra(self, request) -> dict:
            return {"extra": 1}


REQUESTS = [
    ("GET", "/hello/5?q=z", None, {}),
    ("GET", "/hello/abc", None, {}),
    ("POST", "/hello/5", {"name": "n"}, {}),
    ("POST", "/hello/5", {"bad": "n"}, {}),
    ("DELETE", "/hello/5", None, {}),
    ("PATCH", "/hello/5", None, {}),
    ("GET", "/secure", None, {}),
    ("GET", "/secure", None, {"x-api-key": "k1"}),
    ("PUT", "/secure", None, {"x-api-key": "k1"}),
    ("GET", "/widgets", None, {}),
    ("GET", "/widgets?page=2&page_size=2", None, {}),
    ("POST", "/widgets", {"name": "n"}, {}),
    ("GET", "/widgets/3", None, {}),
    ("GET", "/widgets/x", None, {}),
    ("PUT", "/widgets/3", {"name": "u"}, {}),
    ("PATCH", "/widgets/3", {"name": "p"}, {}),
    ("DELETE", "/widgets/3", None, {}),
    ("GET", "/widgets/sync_ping", None, {}),
    ("GET", "/widgets/3/act", None, {"x-h": "hv"}),
    ("POST", "/widgets/3/act", None, {}),
    ("GET", "/widgets/paged?page_size=2", None, {}),
    ("GET", "/widgets/noreq", None, {}),
    ("GET", "/locked/", None, {}),
    ("GET", "/locked/", None, {"x-api-key": "k1"}),
    ("GET", "/locked/abc/", None, {"x-api-key": "k1"}),
    ("POST", "/locked/abc/open/", None, {}),
    ("GET", "/locked/closed/", None, {}),
    ("GET", "/locked/closed/", None, {"x-api-key": "k1"}),
    ("GET", "/hidden", None, {}),
    ("GET", "/hidden/extra", None, {}),
]


def _snapshot(api: BoltAPI, base: str) -> dict:
    routes = []
    for method, path, handler_id, fn in api._routes:
        if not path.startswith(base + "/"):
            continue
        meta = {k: _norm(v) for k, v in api._handler_meta[handler_id].items() if k not in _SKIP_META}
        meta["injector_kind"] = type(api._handler_meta[handler_id]["injector"]).__name__
        meta["has_sync_executor"] = "_sync_executor" in api._handler_meta[handler_id]
        routes.append(
            {
                "route": f"{method} {path}",
                "fn": fn.__name__,
                "meta": meta,
                "middleware": _norm(api._handler_middleware.get(handler_id)),
            }
        )
    routes.sort(key=lambda r: r["route"])
    answers = []
    with TestClient(api) as client:
        schema = client.get("/docs/openapi.json").json()
        for method, path, body, headers in REQUESTS:
            kwargs = {"headers": headers}
            if body is not None:
                kwargs["json"] = body
            response = client.request(method, base + path, **kwargs)
            answers.append(
                {
                    "request": f"{method} {path} {sorted(headers)}",
                    "status": response.status_code,
                    "content_type": response.headers.get("content-type"),
                    "body": response.text,
                }
            )
    return {"routes": routes, "openapi": schema, "answers": answers}


def _diff(left, right, path=""):
    out = []
    if isinstance(left, dict) and isinstance(right, dict):
        for key in sorted(set(left) | set(right)):
            if key not in left:
                out.append(f"{path}/{key}: only router = {json.dumps(right[key])[:200]}")
            elif key not in right:
                out.append(f"{path}/{key}: only api = {json.dumps(left[key])[:200]}")
            else:
                out.extend(_diff(left[key], right[key], f"{path}/{key}"))
    elif isinstance(left, list) and isinstance(right, list) and len(left) == len(right):
        for index, (a, b) in enumerate(zip(left, right, strict=True)):
            label = a.get("route") or a.get("request") if isinstance(a, dict) else None
            out.extend(_diff(a, b, f"{path}[{label or index}]"))
    elif left != right:
        out.append(f"{path}: api={json.dumps(left)[:300]} router={json.dumps(right)[:300]}")
    return out


LANE = {"django_middleware": ["django.middleware.common.CommonMiddleware"]}


def _api_snapshot(base: str, options: dict) -> dict:
    api = BoltAPI(**options)
    _define(api, base)
    return _snapshot(api, base)


def _router_snapshot(base: str, shape: str, options: dict) -> dict:
    api = BoltAPI(**options)
    if shape == "flat":
        router = Router()
        _define(router, base)
        api.include_router(router)
    elif shape == "prefix":
        router = Router(prefix=base)
        _define(router, "")
        api.include_router(router)
    elif shape == "nested":
        head, _, tail = base.rpartition("/")
        parent = Router(prefix=head)
        child = Router(prefix="/" + tail)
        _define(child, "")
        parent.include_router(child)
        api.include_router(parent)
    else:
        head, _, tail = base.rpartition("/")
        router = Router(prefix="/" + tail)
        _define(router, "")
        api.include_router(router, prefix=head)
    return _snapshot(api, base)


@pytest.mark.parametrize("shape", ["flat", "prefix", "nested", "include_prefix"])
@pytest.mark.parametrize("options", [{}, LANE], ids=["plain", "django_middleware"])
def test_router_class_views_equal_api_class_views(shape, options):
    base = "/v1/shop"
    left = _api_snapshot(base, options)
    right = _router_snapshot(base, shape, options)
    dispatch = {
        route["route"]: (route["middleware"]["can_sync_dispatch"], route["middleware"]["can_lane_dispatch"])
        for route in right["routes"]
    }
    # A sync method keeps sync dispatch, or lane dispatch behind Django middleware.
    assert dispatch["POST /v1/shop/hello/{hid}"] == ((False, True) if options else (True, False))
    assert dispatch["GET /v1/shop/widgets/sync_ping"] == ((False, True) if options else (True, False))
    assert dispatch["GET /v1/shop/widgets"] == (False, False)
    assert len(left["routes"]) == 22
    differences = _diff(left, right)
    assert not differences, "\n".join(differences)
