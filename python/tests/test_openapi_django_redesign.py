from __future__ import annotations

import re
from types import ModuleType

import pytest
from django.conf import settings
from django.core.asgi import get_asgi_application
from django.http import HttpResponse
from django.test import override_settings
from django.urls import include, path, re_path
from django.views import View
from django.views.decorators.http import require_http_methods

from django_bolt import BoltAPI
from django_bolt.openapi import OpenAPIConfig, schema_generator
from django_bolt.openapi.schema_generator import OpenAPIStrictError, SchemaGenerator
from django_bolt.testing import TestClient


async def mounted_app(scope, receive, send):
    pass


@require_http_methods(["GET", "POST"])
def article(request, **kwargs):
    return HttpResponse("ok")


@require_http_methods(["GET"])
def plain(request, **kwargs):
    return HttpResponse("ok")


class ArticleView(View):
    def get(self, request, **kwargs):
        return HttpResponse("ok")

    def patch(self, request, **kwargs):
        return HttpResponse("ok")


def schema(patterns, **config):
    api = BoltAPI(openapi_config=OpenAPIConfig(title="Test", version="1", **config))
    api.mount_django("/", app=mounted_app, clear_root_path=True, include_in_schema=True, urlconf=patterns)
    return api, SchemaGenerator(api, api._openapi_config).generate().to_schema()


def test_discovery_nested_names_and_converters():
    children = [
        path("<int:pk>/<slug:slug>/<uuid:uid>/<str:value>/", ArticleView.as_view(), name="detail"),
        path("plain/", plain),
    ]
    _, spec = schema([path("articles/", include((children, "articles"), namespace="news"))])
    item = spec["paths"]["/articles/{pk}/{slug}/{uid}/{value}/"]["get"]
    assert item["tags"] == ["news"]
    params = {p["name"]: p["schema"] for p in item["parameters"]}
    assert params["pk"]["type"] == "integer"
    assert params["uid"]["format"] == "uuid"
    assert params["slug"]["type"] == "string"
    assert "/articles/plain/" in spec["paths"]


@pytest.mark.parametrize(
    "expression, expected",
    [
        (r"^articles/(?P<slug>[\w-]+)/$", {"/articles/{slug}/"}),
        (r"^articles/(?P<slug>[\w-]+)/?$", {"/articles/{slug}/", "/articles/{slug}"}),
        (r"^articles/(?:page-(?P<n>\d+)/)?$", {"/articles/", "/articles/page-{n}/"}),
        (r"^digits/(?P<n>[\d]+)/$", {"/digits/{n}/"}),
        (r"^space/(?P<s>[\s]+)/$", {"/space/{s}/"}),
    ],
)
def test_regex_routes(expression, expected):
    _, spec = schema([re_path(expression, article)])
    assert set(spec["paths"]) == expected


@pytest.mark.parametrize(
    "expression",
    [
        r"^files/(?P<rest>.+)/$",
        r"^bad/(?P<value>[.-0]+)/$",
        r"^bad/(?P<value>(?=x)x)/$",
        r"^bad/(?P<value>\w*)/$",
    ],
)
def test_unsupported_regex_is_skipped(expression, caplog):
    with override_settings(DEBUG=True), caplog.at_level("DEBUG"):
        _, spec = schema([re_path(expression, article)], strict=True)
    assert not spec["paths"]
    assert "Unsupported Django URL pattern" in caplog.text


def test_methods_and_no_trace():
    _, spec = schema(
        [
            path("plain/", plain),
            path("decorated/", article),
            path("class/", ArticleView.as_view()),
        ]
    )
    assert set(spec["paths"]["/plain/"]) == {"get"}
    assert set(spec["paths"]["/decorated/"]) == {"get", "post"}
    assert set(spec["paths"]["/class/"]) == {"get", "patch", "head", "options"}


def test_undecorated_post_view_is_omitted(caplog):
    def post_only(request):
        return HttpResponse(status=200 if request.method == "POST" else 405)

    with override_settings(DEBUG=True), caplog.at_level("DEBUG"):
        _, spec = schema([path("submit/", post_only)])
    assert "/submit/" not in spec["paths"]
    assert "without supported HTTP method metadata" in caplog.text


def test_mount_requires_its_own_opt_in():
    api = BoltAPI(include_in_schema=True, openapi_config=OpenAPIConfig(title="Test", version="1"))
    api.mount_django("/hidden", app=mounted_app, urlconf=[path("item/", article)])
    api.mount_django("/shown", app=mounted_app, include_in_schema=True, urlconf=[path("item/", article)])
    paths = SchemaGenerator(api, api._openapi_config).generate().to_schema()["paths"]
    assert "/hidden/item/" not in paths
    assert "get" in paths["/shown/item/"]


def test_strict_bolt_precedence_and_exclusions():
    api = BoltAPI(openapi_config=OpenAPIConfig(title="Test", version="1", strict=True, exclude_paths=["/omit/"]))

    @api.get("/same/")
    def bolt_view() -> dict:
        return {}

    api.mount_django(
        "/",
        app=mounted_app,
        clear_root_path=True,
        include_in_schema=True,
        urlconf=[path("same/", article), path("omit/", article)],
    )
    paths = SchemaGenerator(api, api._openapi_config).generate().to_schema()["paths"]
    assert "/same/" not in paths
    assert paths["/same"]["get"]["operationId"] == "get_bolt_view"
    assert "/omit/" not in paths


def test_discovery_diagnostics_do_not_change_schema(caplog):
    patterns = [
        re_path(r"^legacy/(?P<rest>.+)/$", article, name="legacy-detail"),
        re_path(r"^other/(?=x)", article, name="other"),
        path("plain/", plain),
    ]
    with override_settings(DEBUG=True), caplog.at_level("DEBUG"):
        _, development = schema(patterns)
    detailed = [record for record in caplog.records if "Unsupported Django URL pattern" in record.getMessage()]
    assert len(detailed) == 2
    assert all(record.levelname in {"DEBUG", "WARNING"} for record in detailed)
    assert any("legacy" in record.getMessage() and "OpenAPI path form" in record.getMessage() for record in detailed)

    caplog.clear()
    with override_settings(DEBUG=False), caplog.at_level("DEBUG"):
        _, production = schema(patterns)
    warnings = [record for record in caplog.records if "Django OpenAPI:" in record.getMessage()]
    assert len(warnings) == 1
    assert warnings[0].levelname == "WARNING"
    assert "2" in warnings[0].getMessage()
    assert "legacy" not in warnings[0].getMessage()
    assert "other/" not in warnings[0].getMessage()
    assert not any("Unsupported Django URL pattern" in record.getMessage() for record in caplog.records)
    assert development == production
    assert set(production["paths"]["/plain/"]) == {"get"}
    assert not any("skipped" in key for key in production if key.startswith("x-"))


@pytest.mark.parametrize("debug", [True, False])
def test_excluded_and_bolt_owned_routes_do_not_warn(debug, caplog):
    api = BoltAPI(openapi_config=OpenAPIConfig(title="Test", version="1", exclude_paths=["/omit/"]))

    @api.get("/same/")
    def bolt_view() -> dict:
        return {}

    api.mount_django(
        "/",
        app=mounted_app,
        clear_root_path=True,
        include_in_schema=True,
        urlconf=[path("same/", mounted_app), path("omit/", mounted_app), path("plain/", plain)],
    )
    with override_settings(DEBUG=debug), caplog.at_level("DEBUG"):
        spec = SchemaGenerator(api, api._openapi_config).generate().to_schema()
    assert "/plain/" in spec["paths"]
    assert "/omit/" not in spec["paths"]
    assert spec["paths"]["/same"]["get"]["operationId"] == "get_bolt_view"
    assert not any("Django OpenAPI:" in record.getMessage() for record in caplog.records)
    assert "Skipping Django view" not in caplog.text


@pytest.mark.parametrize("visible", [True, False])
def test_bolt_template_precedence_ignores_parameter_names(visible):
    api = BoltAPI(openapi_config=OpenAPIConfig(title="Test", version="1", strict=True))

    @api.get("/articles/{id}/", include_in_schema=visible)
    def bolt_view(id: int) -> dict:
        return {"owner": "bolt"}

    api.mount_django(
        "/",
        app=mounted_app,
        clear_root_path=True,
        include_in_schema=True,
        urlconf=[path("articles/<int:pk>/", plain)],
    )
    spec = SchemaGenerator(api, api._openapi_config).generate().to_schema()
    assert "/articles/{pk}/" not in spec["paths"]
    assert ("/articles/{id}" in spec["paths"]) is visible
    with TestClient(api) as client:
        assert client.get("/articles/12").json() == {"owner": "bolt"}


def test_concrete_bolt_path_overlaps_django_template():
    urlconf = ModuleType("overlap_template_urls")
    urlconf.urlpatterns = [path("items/<int:pk>", plain)]
    with override_settings(ROOT_URLCONF=urlconf, MIDDLEWARE=[]):
        api = BoltAPI(openapi_config=OpenAPIConfig(title="Test", version="1", strict=True))

        @api.get("/items/12")
        def bolt_view() -> dict:
            return {"owner": "bolt"}

        api.mount_django("/", app=get_asgi_application(), clear_root_path=True, include_in_schema=True, urlconf=urlconf)
        paths = SchemaGenerator(api, api._openapi_config).generate().to_schema()["paths"]
        assert "/items/12" in paths
        assert "/items/{pk}" in paths
        with TestClient(api) as client:
            assert client.get("/items/12").json() == {"owner": "bolt"}
            assert client.get("/items/13").text == "ok"


@pytest.mark.xfail(strict=True, reason="Discovery does not match concrete Django paths against Bolt templates")
def test_bolt_template_owns_concrete_django_path():
    urlconf = ModuleType("overlap_concrete_urls")
    urlconf.urlpatterns = [path("items/12", plain)]
    with override_settings(ROOT_URLCONF=urlconf, MIDDLEWARE=[]):
        api = BoltAPI(openapi_config=OpenAPIConfig(title="Test", version="1", strict=True))

        @api.get("/items/{id}")
        def bolt_view(id: str) -> dict:
            return {"owner": "bolt"}

        api.mount_django("/", app=get_asgi_application(), clear_root_path=True, include_in_schema=True, urlconf=urlconf)
        paths = SchemaGenerator(api, api._openapi_config).generate().to_schema()["paths"]
        with TestClient(api) as client:
            assert client.get("/items/12").json() == {"owner": "bolt"}
        assert "/items/12" not in paths


def test_unrelated_django_paths_remain_documented_with_bolt_templates():
    urlconf = ModuleType("unrelated_overlap_urls")
    urlconf.urlpatterns = [path("other/12", plain), path("items/12/details", plain)]
    with override_settings(ROOT_URLCONF=urlconf, MIDDLEWARE=[]):
        api = BoltAPI(openapi_config=OpenAPIConfig(title="Test", version="1", strict=True))

        @api.get("/items/{id}")
        def bolt_view(id: str) -> dict:
            return {"owner": "bolt"}

        api.mount_django("/", app=get_asgi_application(), clear_root_path=True, include_in_schema=True, urlconf=urlconf)
        paths = SchemaGenerator(api, api._openapi_config).generate().to_schema()["paths"]
        assert "/other/12" in paths
        assert "/items/12/details" in paths
        with TestClient(api) as client:
            assert client.get("/items/12").json() == {"owner": "bolt"}
            assert client.get("/other/12").text == "ok"
            assert client.get("/items/12/details").text == "ok"


@pytest.mark.parametrize("clear_root_path", [True, False])
def test_unsupported_patterns_under_excluded_subtree_are_silent(clear_root_path, caplog):
    prefix = "/" if clear_root_path else "/mounted"
    excluded = "/internal" if clear_root_path else "/mounted/internal"
    api = BoltAPI(openapi_config=OpenAPIConfig(title="Test", version="1", exclude_paths=[excluded]))
    api.mount_django(
        prefix,
        app=mounted_app,
        clear_root_path=clear_root_path,
        include_in_schema=True,
        urlconf=[
            path("internal/", include([re_path(r"^broken/(?P<rest>.+)/$", article)])),
            path("plain/", plain),
        ],
    )
    with override_settings(DEBUG=True), caplog.at_level("DEBUG"):
        spec = SchemaGenerator(api, api._openapi_config).generate().to_schema()
    assert ("/plain/" if clear_root_path else "/mounted/plain/") in spec["paths"]
    assert not any("Django OpenAPI:" in record.getMessage() for record in caplog.records)


def test_django_resolver_order_and_bolt_precedence_at_runtime():
    @require_http_methods(["POST"])
    def first(request):
        return HttpResponse("first")

    urlconf = ModuleType("ordered_mount_test_urls")
    urlconf.urlpatterns = [
        path("nested/", include([path("item/", first)])),
        path("nested/item/", article),
        path("same/", article),
    ]
    with override_settings(ROOT_URLCONF=urlconf, MIDDLEWARE=[]):
        api = BoltAPI(openapi_config=OpenAPIConfig(title="Test", version="1", strict=True))

        @api.get("/same")
        def bolt_view() -> dict:
            return {}

        api.mount_django("/", app=get_asgi_application(), clear_root_path=True, include_in_schema=True, urlconf=urlconf)
        paths = SchemaGenerator(api, api._openapi_config).generate().to_schema()["paths"]
        assert set(paths["/nested/item/"]) == {"post"}
        assert set(paths["/same"]) == {"get"}
        assert "/same/" not in paths
        with TestClient(api) as client:
            assert client.get("/nested/item/").status_code == 405
            assert client.post("/nested/item/").status_code == 200
            assert client.get("/same").status_code == 200
            assert client.post("/same").status_code == 405


def test_conflicting_templates_raise_in_strict_mode():
    api = BoltAPI(openapi_config=OpenAPIConfig(title="Test", version="1", strict=True))
    api.mount_django(
        "/",
        app=mounted_app,
        clear_root_path=True,
        include_in_schema=True,
        urlconf=[path("items/<int:pk>", article), path("items/<slug:slug>", article)],
    )
    with pytest.raises(OpenAPIStrictError, match="Conflicting"):
        SchemaGenerator(api, api._openapi_config).generate()


def test_no_discovery_or_settings_mutation_without_opt_in(monkeypatch, tmp_path):
    entries = iter([str(tmp_path)])
    with override_settings(STATICFILES_DIRS=entries):

        def fail(**kwargs):
            pytest.fail("Discovery ran without an opted-in mount")

        monkeypatch.setattr(schema_generator, "_discover_django_operations", fail)
        api = BoltAPI(include_in_schema=True, openapi_config=OpenAPIConfig(title="Test", version="1"))
        api.mount_django("/", app=mounted_app)
        SchemaGenerator(api, api._openapi_config).generate()
        assert settings.STATICFILES_DIRS is entries
        assert next(entries) == str(tmp_path)


def test_opted_in_discovery_does_not_consume_static_settings(tmp_path):
    entries = iter([str(tmp_path)])
    with override_settings(STATICFILES_DIRS=entries):
        _, spec = schema([path("plain/", plain)])
        assert "/plain/" in spec["paths"]
        assert settings.STATICFILES_DIRS is entries
        assert next(entries) == str(tmp_path)


def test_viewset_action_metadata_without_drf():
    class Articles:
        def list(self, request):
            return HttpResponse("ok")

        def retrieve(self, request, pk):
            return HttpResponse("ok")

    def callback(request, **kwargs):
        return HttpResponse("ok")

    callback.cls = Articles
    callback.actions = {"get": "list"}

    def detail(request, **kwargs):
        return HttpResponse("ok")

    detail.cls = Articles
    detail.actions = {"get": "retrieve", "post": "missing"}
    _, spec = schema([path("articles/", callback), path("articles/<int:pk>/", detail)])
    assert set(spec["paths"]["/articles/"]) == {"get"}
    assert "/articles/{pk}/" not in spec["paths"]


def test_drf_methods_match_mounted_application():
    api_view = pytest.importorskip("rest_framework.decorators").api_view
    Response = pytest.importorskip("rest_framework.response").Response
    APIView = pytest.importorskip("rest_framework.views").APIView
    ViewSet = pytest.importorskip("rest_framework.viewsets").ViewSet

    class Articles(ViewSet):
        def list(self, request):
            return Response([])

        def create(self, request):
            return Response({})

        def retrieve(self, request, pk=None):
            return Response({})

        def update(self, request, pk=None):
            return Response({})

        def partial_update(self, request, pk=None):
            return Response({})

        def destroy(self, request, pk=None):
            return Response({})

    class Status(APIView):
        def get(self, request):
            return Response({})

    @api_view(["POST"])
    def submit(request):
        return Response({})

    urlconf = ModuleType("drf_mount_test_urls")
    urlconf.urlpatterns = [
        path("list/", Articles.as_view({"get": "list", "post": "create"})),
        path(
            "detail/<int:pk>/",
            Articles.as_view({"get": "retrieve", "put": "update", "patch": "partial_update", "delete": "destroy"}),
        ),
        path("status/", Status.as_view()),
        path("submit/", submit),
        path("unknown/", Articles.as_view({"unrecognized": "list"})),
        path("missing/", Articles.as_view({"get": "missing_action"})),
    ]
    with override_settings(ROOT_URLCONF=urlconf):
        api = BoltAPI(openapi_config=OpenAPIConfig(title="DRF", version="1"))
        api.mount_django("/", app=get_asgi_application(), clear_root_path=True, include_in_schema=True, urlconf=urlconf)
        paths = SchemaGenerator(api, api._openapi_config).generate().to_schema()["paths"]
        expected = {
            "/list/": {"get", "post"},
            "/detail/{pk}/": {"get", "put", "patch", "delete"},
            "/status/": {"get", "head", "options"},
            "/submit/": {"post", "options"},
        }
        assert {key: set(value) for key, value in paths.items()} == expected
        with TestClient(api) as client:
            for template, advertised in expected.items():
                url = template.replace("{pk}", "1")
                for method in ("get", "post", "put", "patch", "delete", "head", "options"):
                    response = client.request(method.upper(), url)
                    if method in advertised:
                        assert response.status_code == 200, (url, method, response.status_code)
                    elif method in {"head", "options"}:
                        # Django and DRF can supply these automatically.
                        assert response.status_code in {200, 204, 405}
                    else:
                        assert response.status_code == 405, (url, method, response.status_code)
            assert client.get("/unknown/").status_code == 405
            assert client.get("/missing/").status_code == 500


def test_regex_flags_are_not_silently_ignored(caplog):
    with override_settings(DEBUG=True), caplog.at_level("DEBUG"):
        _, spec = schema([re_path(re.compile(r"^articles/$", re.IGNORECASE), article)])
    assert not spec["paths"]
    assert "no OpenAPI path form" in caplog.text


def test_decoded_path_literals_are_encoded():
    _, spec = schema([path("café/a%2Fb/", article)])
    assert "/caf%C3%A9/a%252Fb/" in spec["paths"]


def test_mount_prefix_is_preserved_in_wire_path():
    api = BoltAPI(openapi_config=OpenAPIConfig(title="Test", version="1"))
    api.mount_django(
        "/caf%C3%A9",
        app=mounted_app,
        clear_root_path=True,
        include_in_schema=True,
        urlconf=[path("caf%C3%A9/status/", article)],
    )
    paths = SchemaGenerator(api, api._openapi_config).generate().to_schema()["paths"]
    assert "/caf%C3%A9/status/" in paths
