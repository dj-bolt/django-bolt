"""Layered router defaults for ``include_in_schema`` and ``validate_response``.

The chain is BoltAPI < parent router < child router < view class < handler.
``None`` inherits. The most specific non-``None`` value wins.
"""

from __future__ import annotations

import msgspec

from django_bolt import BoltAPI, Router, action
from django_bolt.openapi import OpenAPIConfig
from django_bolt.openapi.schema_generator import SchemaGenerator
from django_bolt.testing import TestClient
from django_bolt.views import APIView, ViewSet


class Item(msgspec.Struct):
    name: str
    price: float


def _paths(api: BoltAPI) -> set[str]:
    config = OpenAPIConfig(title="t", version="1")
    return set(SchemaGenerator(api, config).generate().to_schema()["paths"])


def _meta(api: BoltAPI, path: str, method: str = "GET"):
    for route_method, route_path, handler_id, _handler in api._routes:
        if route_method == method and route_path == path:
            return api._handler_meta[handler_id]
    raise AssertionError(f"Route not found: {method} {path}")


def test_router_include_in_schema_chain():
    api = BoltAPI(include_in_schema=False)
    parent = Router(prefix="/p", include_in_schema=True)
    child = Router(prefix="/c")
    parent.include_router(child)

    @child.get("/plain")
    async def plain():
        return {}

    @child.view("/hidden-class")
    class HiddenClassView(APIView):
        include_in_schema = False

        async def get(self, request):
            return {}

    @child.view("/shown-kwarg", include_in_schema=True)
    class ShownKwargView(APIView):
        include_in_schema = False

        async def get(self, request):
            return {}

    @child.view("/hidden-method")
    class HiddenMethodView(APIView):
        async def get(self, request):
            return {}

        get.include_in_schema = False

    @child.viewset("/vs")
    class WidgetViewSet(ViewSet):
        async def list(self, request):
            return []

        @action(detail=False, methods=["GET"], path="hidden", include_in_schema=False)
        async def hidden(self, request):
            return {}

    @child.viewset("/vs-kwarg", include_in_schema=True)
    class KwargViewSet(ViewSet):
        include_in_schema = False

        async def list(self, request):
            return []

    api.include_router(parent)

    assert _paths(api) == {
        "/p/c/plain",
        "/p/c/shown-kwarg",
        "/p/c/vs",
        "/p/c/vs-kwarg",
    }


def test_child_router_include_in_schema_overrides_parent():
    api = BoltAPI()
    parent = Router(prefix="/p", include_in_schema=True)
    child = Router(prefix="/c", include_in_schema=False)
    parent.include_router(child)

    @child.get("/hidden")
    async def hidden():
        return {}

    @child.view("/shown-class")
    class ShownClassView(APIView):
        include_in_schema = True

        async def get(self, request):
            return {}

    api.include_router(parent)

    assert _paths(api) == {"/p/c/shown-class"}


def test_router_include_in_schema_inherits_api_default_when_all_none():
    api = BoltAPI(include_in_schema=False)
    router = Router(prefix="/r")

    @router.get("/hidden")
    async def hidden():
        return {}

    api.include_router(router)

    assert _paths(api) == set()


def test_router_validate_response_chain():
    api = BoltAPI(validate_response=False)
    parent = Router(prefix="/p", validate_response=True)
    child = Router(prefix="/c")
    parent.include_router(child)

    @child.get("/inherit")
    async def inherit() -> list[Item]:
        return [{"name": "missing-price"}]

    @child.view("/class-off")
    class ClassOffView(APIView):
        validate_response = False

        async def get(self, request) -> list[Item]:
            return [{"name": "missing-price"}]

    @child.view("/kwarg-off", validate_response=False)
    class KwargOffView(APIView):
        validate_response = True

        async def get(self, request) -> list[Item]:
            return [{"name": "missing-price"}]

    @child.view("/method-off")
    class MethodOffView(APIView):
        async def get(self, request) -> list[Item]:
            return [{"name": "missing-price"}]

        get.validate_response = False

    @child.viewset("/vs")
    class WidgetViewSet(ViewSet):
        async def list(self, request) -> list[Item]:
            return [{"name": "missing-price"}]

        @action(methods=["GET"], detail=False, path="loose", validate_response=False)
        async def loose(self, request) -> list[Item]:
            return [{"name": "missing-price"}]

    @child.viewset("/vs-kwarg", validate_response=False)
    class KwargViewSet(ViewSet):
        validate_response = True

        async def list(self, request) -> list[Item]:
            return [{"name": "missing-price"}]

        @action(methods=["GET"], detail=False, path="loose")
        async def loose_action(self, request) -> list[Item]:
            return [{"name": "missing-price"}]

    api.include_router(parent)

    assert _meta(api, "/p/c/inherit")["_has_response_validation"] is True
    assert _meta(api, "/p/c/class-off")["_has_response_validation"] is False
    assert _meta(api, "/p/c/kwarg-off")["_has_response_validation"] is False
    assert _meta(api, "/p/c/method-off")["_has_response_validation"] is False
    assert _meta(api, "/p/c/vs")["_has_response_validation"] is True
    assert _meta(api, "/p/c/vs/loose")["_has_response_validation"] is False
    assert _meta(api, "/p/c/vs-kwarg")["_has_response_validation"] is False
    assert _meta(api, "/p/c/vs-kwarg/loose")["_has_response_validation"] is False

    with TestClient(api, raise_server_exceptions=False) as client:
        assert client.get("/p/c/inherit").status_code == 500
        assert client.get("/p/c/class-off").json() == [{"name": "missing-price"}]
        assert client.get("/p/c/vs").status_code == 500
        assert client.get("/p/c/vs/loose").json() == [{"name": "missing-price"}]
        assert client.get("/p/c/vs-kwarg").json() == [{"name": "missing-price"}]
        assert client.get("/p/c/vs-kwarg/loose").json() == [{"name": "missing-price"}]


def test_child_router_validate_response_overrides_parent():
    api = BoltAPI(validate_response=True)
    parent = Router(prefix="/p", validate_response=True)
    child = Router(prefix="/c", validate_response=False)
    parent.include_router(child)

    @child.get("/loose")
    async def loose() -> list[Item]:
        return [{"name": "missing-price"}]

    api.include_router(parent)

    assert _meta(api, "/p/c/loose")["_has_response_validation"] is False
    with TestClient(api) as client:
        assert client.get("/p/c/loose").json() == [{"name": "missing-price"}]


def test_router_validate_response_inherits_api_default_when_all_none():
    api = BoltAPI(validate_response=False)
    router = Router(prefix="/r")

    @router.get("/loose")
    async def loose() -> list[Item]:
        return [{"name": "missing-price"}]

    api.include_router(router)

    assert _meta(api, "/r/loose")["_has_response_validation"] is False
