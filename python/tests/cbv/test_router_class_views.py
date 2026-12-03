import pytest

from django_bolt import APIView, BoltAPI, Router, ViewSet, action
from django_bolt.pagination import PageNumberPagination, paginate
from django_bolt.testing import TestClient


def test_router_view_registers_api_view_under_router():
    router = Router(prefix="/things")

    @router.view("/hello")
    class HelloView(APIView):
        async def get(self, request):
            return {"hello": "world"}

        async def post(self, request):
            return {"ok": True}

    api = BoltAPI()
    api.include_router(router)
    client = TestClient(api)

    assert client.get("/things/hello").json() == {"hello": "world"}
    assert client.post("/things/hello").json() == {"ok": True}


def test_router_viewset_registers_crud_and_action_under_router():
    router = Router(prefix="/items")

    @router.viewset("/widgets")
    class WidgetViewSet(ViewSet):
        async def list(self, request):
            return [{"id": 1}]

        async def retrieve(self, request, pk: int):
            return {"id": pk}

        @action(methods=["POST"], detail=True)
        async def activate(self, request, pk: int):
            return {"id": pk, "active": True}

    api = BoltAPI()
    api.include_router(router)
    client = TestClient(api)

    assert client.get("/items/widgets").json() == [{"id": 1}]
    assert client.get("/items/widgets/1").json() == {"id": 1}
    assert client.post("/items/widgets/1/activate").json() == {"id": 1, "active": True}


def test_router_viewset_nested_router_prefixes_apply_once():
    parent = Router(prefix="/v1")
    child = Router(prefix="/users")
    parent.include_router(child)

    @child.view("/me")
    class MeView(APIView):
        async def get(self, request):
            return {"ok": True}

    @child.viewset("/widgets")
    class WidgetViewSet(ViewSet):
        async def list(self, request):
            return []

        @action(methods=["GET"], detail=False)
        async def active(self, request):
            return []

    api = BoltAPI(prefix="/api")
    api.include_router(parent, prefix="/extra")
    client = TestClient(api)

    assert client.get("/api/extra/v1/users/me").json() == {"ok": True}
    assert client.get("/api/extra/v1/users/widgets").json() == []
    assert client.get("/api/extra/v1/users/widgets/active").json() == []


def test_router_view_is_not_boltapi_inheritance():
    assert not issubclass(APIView, BoltAPI)
    assert issubclass(ViewSet, APIView)
    assert not issubclass(ViewSet, BoltAPI)


def test_router_view_rejects_custom_action():
    router = Router()

    with pytest.raises(ValueError, match="router.view"):

        @router.view("/things")
        class ThingView(APIView):
            async def get(self, request):
                return {}

            @action(methods=["GET"], detail=False)
            async def extra(self, request):
                return {}


def test_router_view_rejects_empty_methods_without_registering_routes():
    router = Router()
    before = list(router._routes)
    with pytest.raises(ValueError, match="methods.*empty"):

        @router.view("/things", methods=[])
        class ThingView(APIView):
            async def get(self, request):
                return {}

    assert router._routes == before


def test_router_view_rejects_custom_action_before_registering_routes():
    router = Router()
    before = list(router._routes)
    with pytest.raises(ValueError, match="router.view"):

        @router.view("/things")
        class ThingView(APIView):
            async def get(self, request):
                return {}

            @action(methods=["GET"], detail=False)
            async def extra(self, request):
                return {}

    assert router._routes == before


def test_router_view_and_viewset_normalize_paths_without_leading_slash():
    router = Router(prefix="/v1")

    @router.view("health")
    class HealthView(APIView):
        async def get(self, request):
            return {"ok": True}

    @router.viewset("widgets")
    class WidgetViewSet(ViewSet):
        async def list(self, request):
            return [{"id": 1}]

    api = BoltAPI()
    api.include_router(router)
    client = TestClient(api)
    assert client.get("/v1/health").json() == {"ok": True}
    assert client.get("/v1/widgets").json() == [{"id": 1}]


def test_router_viewset_joins_trailing_slash_paths_once():
    router = Router(prefix="/v1")

    @router.viewset("/widgets/")
    class WidgetViewSet(ViewSet):
        async def list(self, request):
            return []

        async def retrieve(self, request, pk: int):
            return {"id": pk}

        @action(methods=["GET"], detail=True)
        async def inspect(self, request, pk: int):
            return {"id": pk}

    paths = [entry[1] for entry in router._routes]
    assert "/widgets/" in paths
    assert "/widgets/{pk}/" in paths
    assert "/widgets/{pk}/inspect/" in paths
    assert all("//" not in path for path in paths)


def test_router_viewset_supports_sync_actions_and_lookup_field():
    router = Router()

    @router.viewset("/things", lookup_field="slug")
    class ThingViewSet(ViewSet):
        def retrieve(self, request, slug: str):
            return {"slug": slug, "lookup_field": self.lookup_field}

    api = BoltAPI()
    api.include_router(router)
    response = TestClient(api).get("/things/example")
    assert response.json() == {"slug": "example", "lookup_field": "slug"}


def test_router_viewset_supports_custom_action_without_request_parameter():
    router = Router()

    @router.viewset("/things")
    class ThingViewSet(ViewSet):
        @action(methods=["GET"], detail=False)
        async def ping(self):
            return {"ok": self.request is not None}

    api = BoltAPI()
    api.include_router(router)
    assert TestClient(api).get("/things/ping").json() == {"ok": True}


def test_router_viewset_applies_registration_defaults_to_custom_actions():
    marker_guard = object()
    marker_auth = object()
    router = Router()

    @router.viewset("/things", guards=[marker_guard], auth=[marker_auth], tags=["router"], status_code=202)
    class ThingViewSet(ViewSet):
        @action(methods=["GET"], detail=False)
        async def ping(self):
            return {"ok": True}

        @action(methods=["POST"], detail=False, guards=[], auth=[], tags=[], status_code=207)
        async def override(self):
            return {"ok": True}

    routes = {route[1]: route[3] for route in router._routes}
    defaults = routes["/things/ping"]
    assert defaults["guards"] == [marker_guard]
    assert defaults["auth"] == [marker_auth]
    assert defaults["tags"] == ["router"]
    assert defaults["status_code"] == 202
    overrides = routes["/things/override"]
    assert overrides["guards"] == []
    assert overrides["auth"] == []
    assert overrides["tags"] == []
    assert overrides["status_code"] == 207


def test_router_viewset_deprecated_and_parent_tags_are_preserved():
    parent = Router(tags=["parent"])
    child = Router(parent=parent)

    @child.viewset("/things", deprecated=True)
    class ThingViewSet(ViewSet):
        async def list(self, request):
            return []

        @action(methods=["GET"], detail=False, deprecated=True)
        async def ping(self, request):
            return {"ok": True}

    routes = {route[1]: route[3] for route in parent.get_all_routes()}
    assert routes["/things"]["deprecated"] is True
    assert routes["/things/ping"]["deprecated"] is True
    assert routes["/things"]["tags"] == ["parent"]
    assert routes["/things/ping"]["tags"] == ["parent"]

    api = BoltAPI()
    api.include_router(parent)
    assert TestClient(api).get("/things/ping").json() == {"ok": True}


def test_router_viewset_custom_action_preserves_pagination_metadata():
    class OneItemPagination(PageNumberPagination):
        page_size = 1

    router = Router()

    @router.viewset("/things")
    class ThingViewSet(ViewSet):
        @action(methods=["GET"], detail=False, response_model=list[dict], validate_response=True)
        @paginate(OneItemPagination)
        async def paged(self, request) -> list[dict]:
            return [{"id": 1}, {"id": 2}]

    route = next(route for route in router._routes if route[1] == "/things/paged")
    handler = route[2]
    assert handler.__paginated__ is True
    assert handler.__pagination_class__ is OneItemPagination
    assert handler.__original_handler__ is not None

    api = BoltAPI()
    api.include_router(router)
    response = TestClient(api).get("/things/paged")
    assert response.status_code == 200
    assert response.json()["items"] == [{"id": 1}]
    assert response.json()["total"] == 2


def test_router_viewset_request_dependent_serializer_inference_does_not_fail_registration():
    router = Router()

    @router.viewset("/things")
    class ThingViewSet(ViewSet):
        async def list(self, request):
            return []

        def get_serializer_class(self, action=None):
            return self.request.serializer_class

    assert any(route[1] == "/things" for route in router._routes)


def test_api_viewset_request_dependent_serializer_inference_does_not_fail_registration():
    api = BoltAPI()

    @api.viewset("/things")
    class ThingViewSet(ViewSet):
        async def list(self, request):
            return []

        def get_serializer_class(self, action=None):
            return self.request.serializer_class

    assert ThingViewSet.__name__ == "ThingViewSet"


def test_router_view_rejects_private_custom_action_without_invoking_private_descriptors():
    class ExplodingDescriptor:
        def __get__(self, instance, owner):
            raise RuntimeError("private descriptor must not be evaluated")

    router = Router()
    before = list(router._routes)

    with pytest.raises(ValueError, match="router.view"):

        @router.view("/things")
        class ThingView(APIView):
            _exploding = ExplodingDescriptor()

            async def get(self, request):
                return {}

            @action(methods=["POST"], detail=False)
            async def _sync(self, request):
                return {"ok": True}

    assert router._routes == before
