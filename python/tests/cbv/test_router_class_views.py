import pytest

from django_bolt import APIView, BoltAPI, Router, ViewSet, action
from django_bolt.auth import APIKeyAuthentication, IsAuthenticated
from django_bolt.middleware import Middleware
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


def test_api_viewset_request_dependent_serializer_inference_does_not_fail_registration():
    api = BoltAPI()

    @api.viewset("/things")
    class ThingViewSet(ViewSet):
        async def list(self, request):
            return []

        def get_serializer_class(self, action=None):
            return self.request.serializer_class

    assert ThingViewSet.__name__ == "ThingViewSet"


def _routes(api):
    return sorted(f"{method} {path}" for method, path, _id, _fn in api._routes if not path.startswith("/docs"))


def test_router_view_rejects_custom_action_when_the_api_includes_the_router():
    router = Router()

    @router.view("/things")
    class ThingView(APIView):
        async def get(self, request):
            return {}

        @action(methods=["GET"], detail=False)
        async def extra(self, request):
            return {}

    with pytest.raises(ValueError, match=r"router\.view\(\) instead of router\.viewset\(\)"):
        BoltAPI().include_router(router)


def test_router_view_rejects_empty_methods_when_the_api_includes_the_router():
    router = Router()

    @router.view("/things", methods=[])
    class ThingView(APIView):
        async def get(self, request):
            return {}

    with pytest.raises(ValueError, match=r"methods of @router\.view\(\) is empty"):
        BoltAPI().include_router(router)


def test_router_view_ignores_a_private_action_as_api_view_does():
    def define(reg):
        @reg.view("/things")
        class ThingView(APIView):
            async def get(self, request):
                return {}

            @action(methods=["GET"], detail=False)
            async def _extra(self, request):
                return {}

    direct = BoltAPI()
    define(direct)
    router = Router()
    define(router)
    api = BoltAPI()
    api.include_router(router)
    assert _routes(api) == _routes(direct) == ["GET /things"]


def test_router_viewset_keeps_the_trailing_slash_of_the_full_path():
    """The slash mode comes from the full path, so `/` below a prefix has a slash."""

    def define(reg, path):
        @reg.viewset(path)
        class WidgetViewSet(ViewSet):
            async def list(self, request):
                return []

            async def retrieve(self, request, pk: int):
                return {"id": pk}

            @action(methods=["GET"], detail=True)
            async def inspect(self, request, pk: int):
                return {"id": pk}

    direct = BoltAPI(trailing_slash="keep")
    define(direct, "/v1/widgets/")
    expected = ["GET /v1/widgets/", "GET /v1/widgets/{pk}/", "GET /v1/widgets/{pk}/inspect/"]
    assert _routes(direct) == expected

    for prefix, path in (("/v1", "/widgets/"), ("/v1/widgets", "/")):
        router = Router(prefix=prefix)
        define(router, path)
        api = BoltAPI(trailing_slash="keep")
        api.include_router(router)
        assert _routes(api) == expected


def test_router_auth_guards_and_tags_are_defaults_below_the_class_and_the_action():
    key = APIKeyAuthentication(api_keys={"k"})
    parent = Router(prefix="/p", auth=[key], guards=[IsAuthenticated()], tags=["parent"])
    child = Router(prefix="/c")
    parent.include_router(child)

    @child.viewset("/w")
    class WidgetViewSet(ViewSet):
        async def list(self, request):
            return [1]

        @action(methods=["GET"], detail=False, auth=[], guards=[], tags=["open"])
        async def open(self, request):
            return {"open": 1}

        @action(methods=["GET"], detail=False, deprecated=True)
        def closed(self, request):
            return {"closed": 1}

    @child.view("/public")
    class PublicView(APIView):
        auth = []
        guards = []

        async def get(self, request):
            return {"public": 1}

    api = BoltAPI()
    api.include_router(parent)
    with TestClient(api) as client:
        paths = ("/p/c/w", "/p/c/w/open", "/p/c/w/closed", "/p/c/public")
        assert {path: client.get(path).status_code for path in paths} == {
            "/p/c/w": 401,
            "/p/c/w/open": 200,
            "/p/c/w/closed": 401,
            "/p/c/public": 200,
        }
        assert client.get("/p/c/w/closed", headers={"x-api-key": "k"}).json() == {"closed": 1}
        operations = {path: item["get"] for path, item in client.get("/docs/openapi.json").json()["paths"].items()}
    assert operations["/p/c/w"]["tags"] == ["parent"]
    assert operations["/p/c/w/open"]["tags"] == ["open"]
    assert operations["/p/c/w/closed"]["tags"] == ["parent"]
    assert operations["/p/c/w/closed"]["deprecated"] is True
    assert "deprecated" not in operations["/p/c/w"]


def test_router_viewset_registration_options_apply_to_custom_actions():
    router = Router()

    @router.viewset("/things", auth=[APIKeyAuthentication(api_keys={"k"})], guards=[IsAuthenticated()], status_code=202)
    class ThingViewSet(ViewSet):
        @action(methods=["GET"], detail=False)
        async def ping(self):
            return {"ok": True}

        @action(methods=["POST"], detail=False, guards=[], auth=[], status_code=207)
        async def override(self):
            return {"ok": True}

    api = BoltAPI()
    api.include_router(router)
    with TestClient(api) as client:
        assert client.get("/things/ping").status_code == 401
        assert client.get("/things/ping", headers={"x-api-key": "k"}).status_code == 202
        assert client.post("/things/override").status_code == 207


def test_router_viewset_custom_action_returns_the_pagination_envelope():
    class OneItemPagination(PageNumberPagination):
        page_size = 1

    router = Router()

    @router.viewset("/things")
    class ThingViewSet(ViewSet):
        @action(methods=["GET"], detail=False, response_model=list[dict], validate_response=True)
        @paginate(OneItemPagination)
        async def paged(self, request) -> list[dict]:
            return [{"id": 1}, {"id": 2}]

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

    api = BoltAPI()
    api.include_router(router)
    assert TestClient(api).get("/things").json() == []


def test_one_router_in_two_apis_and_one_class_with_two_registrations():
    router = Router(prefix="/r")

    class ThingViewSet(ViewSet):
        async def retrieve(self, request):
            return {"lookup": self.lookup_field, "params": dict(request.params)}

    router.viewset("/a")(ThingViewSet)
    router.viewset("/b", lookup_field="slug")(ThingViewSet)
    for _ in range(2):
        api = BoltAPI()
        api.include_router(router)
        with TestClient(api) as client:
            assert client.get("/r/a/1").json() == {"lookup": "pk", "params": {"pk": "1"}}
            assert client.get("/r/b/x").json() == {"lookup": "slug", "params": {"slug": "x"}}


def test_router_middleware_runs_for_each_route_of_a_class_view():
    class ParentMiddleware(Middleware):
        async def process_request(self, request):
            response = await self.get_response(request)
            response.headers["x-order"] = "parent"
            return response

    class ChildMiddleware(Middleware):
        async def process_request(self, request):
            response = await self.get_response(request)
            response.headers["x-child"] = "yes"
            return response

    parent = Router(prefix="/p", middleware=[ParentMiddleware])
    child = Router(prefix="/c", middleware=[ChildMiddleware])
    parent.include_router(child)

    @child.view("/hello")
    class HelloView(APIView):
        def get(self, request):
            return {"hello": 1}

    @child.viewset("/things")
    class ThingViewSet(ViewSet):
        async def list(self, request):
            return []

        @action(methods=["GET"], detail=False)
        def ping(self, request):
            return {"ping": 1}

    api = BoltAPI()
    api.include_router(parent)

    @api.get("/plain")
    async def plain():
        return {}

    with TestClient(api) as client:
        for path in ("/p/c/hello", "/p/c/things", "/p/c/things/ping"):
            response = client.get(path)
            assert response.status_code == 200
            assert (response.headers.get("x-order"), response.headers.get("x-child")) == ("parent", "yes")
        assert "x-order" not in client.get("/plain").headers
