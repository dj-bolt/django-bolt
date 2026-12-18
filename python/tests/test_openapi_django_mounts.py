"""OpenAPI discovery for Django ASGI mounts."""

from __future__ import annotations

import re
import sys
import threading
import time
import types
from functools import wraps

import pytest
from django.conf import settings
from django.conf.urls.i18n import i18n_patterns
from django.http import HttpResponse, JsonResponse
from django.test import override_settings
from django.urls import URLResolver, converters, get_resolver, include, path, re_path
from django.urls.base import set_urlconf
from django.urls.converters import PathConverter
from django.urls.resolvers import _route_to_regex
from django.utils import translation
from django.utils.translation import gettext_lazy
from django.views import View
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from openapi_spec_validator import validate

from django_bolt import BoltAPI
from django_bolt._urlconf import ReverseOnlyURLConf
from django_bolt.management.commands.runbolt import Command
from django_bolt.openapi import OpenAPIConfig
from django_bolt.openapi import django_urls as django_urls_module
from django_bolt.openapi import routes as routes_module
from django_bolt.openapi import schema_generator as schema_generator_module
from django_bolt.openapi.django_urls import _iter_routes
from django_bolt.openapi.schema_generator import OpenAPIStrictError, SchemaGenerator
from django_bolt.testing import TestClient


async def asgi_app(scope, receive, send):
    """Minimal ASGI app used only for mount registration."""


def manifest(request):
    """Return the web manifest."""
    return JsonResponse({})


@require_POST
def create_thing(request):
    """Create a thing."""
    return HttpResponse("ok")


def custom_decorator(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        return view(request, *args, **kwargs)

    return wrapper


@custom_decorator
@require_POST
def wrapped_create(request):
    """Create a wrapped thing."""
    return HttpResponse("ok")


def undocumented(request):
    return HttpResponse("ok")


class ThingView(View):
    """Read or delete one thing."""

    def get(self, request, thing_id):
        return HttpResponse("ok")

    def delete(self, request, thing_id):
        return HttpResponse("ok")


app_name = "mount_fixture"

plugin_patterns = [
    path("manifest.json", manifest, name="manifest"),
    path("actions/create/", create_thing, name="create-thing"),
    path("actions/wrapped/", wrapped_create, name="wrapped-create"),
    path("undocumented/", undocumented, name="undocumented-view"),
    path("things/<int:thing_id>/", ThingView.as_view(), name="thing-detail"),
    re_path(r"^regex/(?P<code>\d+)/$", manifest, name="regex-detail"),
]

urlpatterns = [
    path("plugins/", include((plugin_patterns, app_name), namespace="plugins")),
]


@require_GET
def read_only(request):
    """Read only."""
    return HttpResponse("ok")


def year_detail(request, year):
    return HttpResponse("ok")


def either(request, code):
    return HttpResponse("ok")


extra_patterns = [
    path("read-only/", read_only, name="read-only"),
    path("files/<path:resource>", manifest, name="file"),
    re_path(r"^years/(?P<year>\d{4}(?:-\d{2})?)/$", year_detail, name="year-detail"),
    re_path(r"^greedy/(?P<resource>.+)/$", either, name="greedy"),
    re_path(r"^range/(?P<resource>[.-0]+)/$", either, name="range"),
    re_path(r"^hex/(?P<resource>\x2f)/$", either, name="hex"),
    re_path(r"^octal/(?P<resource>\057)/$", either, name="octal"),
    re_path(r"^named/(?P<resource>\N{SOLIDUS})/$", either, name="named"),
    re_path(r"^broad/(?P<resource>[\x00-\uffff])/$", either, name="broad"),
    re_path(r"^unanchored/(?P<name>[^/]+)", manifest, name="unanchored"),
    re_path(r"^anchored/(?P<name>[^/]+)$", manifest, name="anchored"),
    re_path(r"^either/(?P<code>\d+)|other/[0-9]+/$", either, name="either"),
]


def tenant_view(request, tenant):
    return HttpResponse("ok")


nested_tenant_patterns = [
    path("<int:tenant>/", include([path("<slug:tenant>/", tenant_view, name="tenant")])),
]
identical_tenant_patterns = [
    path("<int:tenant>/", include([path("<int:tenant>/", tenant_view, name="tenant")])),
]


def _schema(api):
    return SchemaGenerator(api, api._openapi_config).generate().to_schema()


def _new_api(**kwargs):
    return BoltAPI(openapi_config=OpenAPIConfig(title="Django mounts", version="1"), **kwargs)


def test_django_mount_is_not_documented_by_default():
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django("/plugins", app=asgi_app, clear_root_path=True)

        spec = _schema(api)

    assert "/plugins/manifest.json" not in spec["paths"]


def test_django_mount_discovers_conservative_operations():
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django("/plugins", app=asgi_app, clear_root_path=True, include_in_schema=True)

        spec = _schema(api)

    operation = spec["paths"]["/plugins/manifest.json"]["get"]
    assert operation["summary"] == "Return the web manifest."
    assert operation["operationId"] == "plugins_get_manifest"
    assert operation["tags"] == ["plugins"]
    # The view decides the status, so no 200 is claimed.
    assert set(operation["responses"]) == {"default"}


def test_django_path_converters_and_methods_are_documented():
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django("/plugins", app=asgi_app, clear_root_path=True, include_in_schema=True)

        spec = _schema(api)

    detail = spec["paths"]["/plugins/things/{thing_id}/"]
    # Django adds HEAD as the fallback of GET, and View.options handles OPTIONS.
    assert set(detail) == {"get", "delete", "head", "options"}
    assert detail["get"]["summary"] == "Read or delete one thing."
    parameter = detail["get"]["parameters"][0]
    assert parameter["name"] == "thing_id"
    assert parameter["in"] == "path"
    assert parameter["required"] is True
    assert parameter["schema"] == {"type": "integer", "minimum": 0}

    create = spec["paths"]["/plugins/actions/create/"]
    assert set(create) == {"post"}
    assert create["post"]["summary"] == "Create a thing."


def test_bolt_route_overrides_django_operation():
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()

        @api.get("/plugins/manifest.json")
        async def bolt_manifest():
            """Bolt manifest."""
            return {"source": "bolt"}

        api.mount_django("/plugins", app=asgi_app, clear_root_path=True, include_in_schema=True)

        spec = _schema(api)

    operation = spec["paths"]["/plugins/manifest.json"]["get"]
    assert operation["summary"] == "Bolt manifest."
    assert operation["operationId"] == "get_bolt_manifest"
    # Django discovery still runs for the paths that Bolt does not own.
    assert "/plugins/actions/create/" in spec["paths"]


def test_bolt_route_takes_the_whole_path_from_django():
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()

        @api.post("/plugins/manifest.json")
        async def replace_manifest():
            """Replace the web manifest."""
            return {"source": "bolt"}

        api.mount_django("/plugins", app=asgi_app, clear_root_path=True, include_in_schema=True)

        spec = _schema(api)

    path_item = spec["paths"]["/plugins/manifest.json"]
    # Bolt owns the path: GET gets a 405 before the Django mount is checked.
    assert "get" not in path_item
    assert path_item["post"]["operationId"] == "post_replace_manifest"
    assert "/plugins/actions/create/" in spec["paths"]


def test_exclude_paths_applies_to_django_mount_operations():
    with override_settings(ROOT_URLCONF=__name__):
        api = BoltAPI(
            openapi_config=OpenAPIConfig(
                title="Django mounts",
                version="1",
                exclude_paths=["/plugins/actions"],
            )
        )
        api.mount_django("/plugins", app=asgi_app, clear_root_path=True, include_in_schema=True)

        spec = _schema(api)

    assert "/plugins/actions/create/" not in spec["paths"]
    assert "/plugins/manifest.json" in spec["paths"]


def test_explicit_django_mount_wins_over_api_include_in_schema():
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api(include_in_schema=False)
        api.mount_django("/plugins", app=asgi_app, clear_root_path=True, include_in_schema=True)

        spec = _schema(api)

    assert "/plugins/manifest.json" in spec["paths"]


def test_clear_root_path_false_prefixes_root_patterns(monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", plugin_patterns, raising=False)

    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django("/plugins", app=asgi_app, clear_root_path=False, include_in_schema=True)

        spec = _schema(api)

    assert "/plugins/manifest.json" in spec["paths"]


@pytest.mark.parametrize("include_in_schema", [True, False])
def test_mount_django_accepts_boolean_include_in_schema(include_in_schema):
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django(
            "/plugins",
            app=asgi_app,
            clear_root_path=True,
            include_in_schema=include_in_schema,
        )

        assert api._asgi_mount_openapi["/plugins"]["include_in_schema"] is include_in_schema


def test_regex_named_group_becomes_string_path_parameter():
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django("/plugins", app=asgi_app, clear_root_path=True, include_in_schema=True)

        spec = _schema(api)

    operation = spec["paths"]["/plugins/regex/{code}/"]["get"]
    assert operation["parameters"][0]["name"] == "code"
    assert operation["parameters"][0]["schema"] == {"type": "string"}


def test_mounted_api_copies_django_mount_documentation(monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", plugin_patterns, raising=False)

    with override_settings(ROOT_URLCONF=__name__):
        child = _new_api()
        child.mount_django("/plugins", app=asgi_app, clear_root_path=False, include_in_schema=True)

        parent = _new_api()
        parent.mount("/child", child)

        spec = _schema(parent)

    assert "/child/plugins/manifest.json" in spec["paths"]


def test_strict_reports_shadowed_django_operation():
    with override_settings(ROOT_URLCONF=__name__):
        api = BoltAPI(
            openapi_config=OpenAPIConfig(title="Django mounts", version="1", strict=True),
        )

        @api.get("/plugins/manifest.json")
        async def bolt_manifest() -> str:
            """Bolt manifest."""
            return "ok"

        api.mount_django("/plugins", app=asgi_app, clear_root_path=True, include_in_schema=True)

        with pytest.raises(OpenAPIStrictError) as error:
            _schema(api)

    assert "mounted Django operation shadowed by a Bolt route" in str(error.value)


def test_generated_django_operations_form_valid_openapi():
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django("/plugins", app=asgi_app, clear_root_path=True, include_in_schema=True)

        spec = _schema(api)

    # Validate the generated Django operation, not an empty paths map.
    assert spec["paths"]["/plugins/actions/create/"]["post"]
    validate(spec)


def test_discovered_operation_marks_unknown_inputs():
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django("/plugins", app=asgi_app, clear_root_path=True, include_in_schema=True)

        spec = _schema(api)

    operation = spec["paths"]["/plugins/manifest.json"]["get"]
    assert operation["x-django-openapi-unknown-inputs"] is True
    assert "not described by the Django URLconf" in operation["description"]


def test_discovered_post_operation_marks_unknown_request_body():
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django("/plugins", app=asgi_app, clear_root_path=True, include_in_schema=True)

        spec = _schema(api)

    operation = spec["paths"]["/plugins/actions/create/"]["post"]
    assert operation["requestBody"]["content"] == {}
    assert "not described by the Django URLconf" in operation["requestBody"]["description"]


def test_missing_docstring_uses_url_name_for_summary():
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django("/plugins", app=asgi_app, clear_root_path=True, include_in_schema=True)

        spec = _schema(api)

    operation = spec["paths"]["/plugins/undocumented/"]["get"]
    assert operation["summary"] == "Undocumented View"
    assert operation["operationId"] == "plugins_get_undocumented_view"


def test_wrapped_require_http_methods_view_keeps_post_method():
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django("/plugins", app=asgi_app, clear_root_path=True, include_in_schema=True)

        spec = _schema(api)

    assert set(spec["paths"]["/plugins/actions/wrapped/"]) == {"post"}


def test_unreadable_urlconf_reports_strict_diagnostic():
    api = BoltAPI(openapi_config=OpenAPIConfig(title="Django mounts", version="1", strict=True))
    api.mount_django("/plugins", app=asgi_app, clear_root_path=True, include_in_schema=True)

    with (
        override_settings(ROOT_URLCONF="missing_urlconf_for_django_mount_openapi"),
        pytest.raises(OpenAPIStrictError) as error,
    ):
        _schema(api)

    assert "could not inspect Django URL patterns" in str(error.value)


def test_mount_django_rejects_non_bool_include_in_schema():
    api = _new_api()

    with pytest.raises(TypeError, match="include_in_schema must be a bool or None"):
        api.mount_django("/plugins", app=asgi_app, include_in_schema="yes")


def test_mount_django_accepts_no_include_in_schema():
    api = _new_api()
    api.mount_django("/plugins", app=asgi_app, include_in_schema=None)

    assert api._asgi_mount_openapi["/plugins"]["include_in_schema"] is None


def test_the_api_include_in_schema_documents_a_mount_default():
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api(include_in_schema=True)
        api.mount_django("/plugins", app=asgi_app, clear_root_path=True)

        spec = _schema(api)

    assert "/plugins/manifest.json" in spec["paths"]


def _extra_spec(monkeypatch):
    """Build the schema of ``extra_patterns`` mounted at the root."""
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", extra_patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django("/", app=asgi_app, clear_root_path=True, include_in_schema=True)
        return _schema(api)


def test_unrestricted_function_view_documents_every_method():
    """Django calls a plain function view for any method, so all are documented."""
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django("/plugins", app=asgi_app, clear_root_path=True, include_in_schema=True)
        spec = _schema(api)

    assert set(spec["paths"]["/plugins/manifest.json"]) == {
        "get",
        "post",
        "put",
        "patch",
        "delete",
        "head",
        "options",
        "trace",
    }


def test_require_get_function_view_documents_get_only(monkeypatch):
    spec = _extra_spec(monkeypatch)
    assert set(spec["paths"]["/read-only/"]) == {"get"}


def test_regex_named_group_with_a_nested_group(monkeypatch):
    """The closing parenthesis of the inner group does not end the parameter."""
    spec = _extra_spec(monkeypatch)
    operation = spec["paths"]["/years/{year}/"]["get"]
    assert operation["parameters"][0]["name"] == "year"


def test_unsupported_regex_is_skipped(monkeypatch):
    spec = _extra_spec(monkeypatch)
    assert not any("either" in path for path in spec["paths"])


def test_multi_segment_parameters_are_skipped(monkeypatch):
    """<path:...> and .+ span segments, which an OpenAPI path parameter cannot express."""
    spec = _extra_spec(monkeypatch)
    assert not any(path.startswith(("/files/", "/greedy/")) for path in spec["paths"])


def test_character_range_or_escape_that_matches_a_slash_is_skipped(monkeypatch):
    """[.-0] contains /, \\x2f, \\057 and \\N{SOLIDUS} are /: none is a single-segment parameter."""
    spec = _extra_spec(monkeypatch)
    assert not any(path.startswith(("/range/", "/hex/", "/octal/", "/named/", "/broad/")) for path in spec["paths"])


def test_unanchored_regex_is_skipped(monkeypatch):
    """Without $, Django matches a prefix, so the path is not exact."""
    spec = _extra_spec(monkeypatch)
    assert not any(path.startswith("/unanchored/") for path in spec["paths"])
    assert "/anchored/{name}" in spec["paths"]


@pytest.mark.parametrize("patterns", [nested_tenant_patterns, identical_tenant_patterns])
def test_nested_parameters_with_the_same_name_are_skipped(monkeypatch, patterns):
    """The inner resolver wins in Django, and one parameter cannot fill both segments."""
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django("/", app=asgi_app, clear_root_path=True, include_in_schema=True)
        spec = _schema(api)

    assert not any("tenant" in path for path in spec["paths"])


def test_nested_parameters_with_the_same_name_do_not_fail_strict(monkeypatch, caplog):
    """An unrepresentable path is a skip, not a contradiction."""
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", nested_tenant_patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__):
        api = BoltAPI(openapi_config=OpenAPIConfig(title="Django mounts", version="1", strict=True))
        api.mount_django("/", app=asgi_app, clear_root_path=True, include_in_schema=True)
        with caplog.at_level("DEBUG", logger="django_bolt.openapi.schema_generator"):
            spec = _schema(api)

    assert not any("tenant" in path for path in spec["paths"])
    assert "repeats a parameter name" in caplog.text


def test_unsupported_pattern_outside_the_mount_does_not_fail_strict(monkeypatch):
    """A strict diagnostic belongs to the mount, not to another route of the URLconf."""
    patterns = [
        path("plugins/", include((plugin_patterns, app_name), namespace="plugins")),
        re_path(r"^unrelated/(?P<resource>.+)/$", either, name="unrelated"),
    ]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__):
        api = BoltAPI(openapi_config=OpenAPIConfig(title="Django mounts", version="1", strict=True))
        api.mount_django("/plugins", app=asgi_app, clear_root_path=True, include_in_schema=True)
        spec = _schema(api)

    assert "/plugins/manifest.json" in spec["paths"]


def test_i18n_prefix_is_documented_as_a_locale_parameter(monkeypatch):
    """LocalePrefixPattern is the language segment, so its routes are documented."""
    patterns = i18n_patterns(path("about/", manifest, name="about"))
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django("/", app=asgi_app, clear_root_path=True, include_in_schema=True)
        spec = _schema(api)

    operation = spec["paths"]["/{locale}/about/"]["get"]
    assert operation["x-django-openapi-unverified"] is True
    (parameter,) = operation["parameters"]
    assert parameter["name"] == "locale"
    assert parameter["in"] == "path"
    assert parameter["required"] is True
    assert parameter["schema"]["type"] == "string"
    assert parameter["schema"]["enum"] == [code for code, _name in settings.LANGUAGES]


def test_i18n_prefix_is_documented_in_strict_mode(monkeypatch, caplog):
    patterns = i18n_patterns(path("about/", manifest, name="about"))
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__):
        api = BoltAPI(openapi_config=OpenAPIConfig(title="Django mounts", version="1", strict=True))
        api.mount_django("/", app=asgi_app, clear_root_path=True, include_in_schema=True)
        with caplog.at_level("DEBUG", logger="django_bolt.openapi.schema_generator"):
            spec = _schema(api)
    assert "/{locale}/about/" in spec["paths"]
    assert "no OpenAPI path form" not in caplog.text


def test_unsupported_regex_is_logged_in_strict_mode(monkeypatch, caplog):
    """One unsupported regex, so the diagnostic names that pattern."""
    patterns = [re_path(r"^either/(?P<code>\d+)|other/[0-9]+/$", either, name="either")]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__):
        api = BoltAPI(openapi_config=OpenAPIConfig(title="Django mounts", version="1", strict=True))
        api.mount_django("/", app=asgi_app, clear_root_path=True, include_in_schema=True)
        with caplog.at_level("DEBUG", logger="django_bolt.openapi.schema_generator"):
            spec = _schema(api)
    assert not any("either" in path for path in spec["paths"])
    assert repr(r"^either/(?P<code>\d+)|other/[0-9]+/$") in caplog.text


def test_exclude_paths_matches_whole_segments_of_django_mounts(monkeypatch):
    patterns = [
        path("administrators/users/", manifest, name="administrators-users"),
        path("admin/users/", manifest, name="admin-users"),
        path("documentation/page/", manifest, name="documentation-page"),
    ]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__):
        api = BoltAPI(
            openapi_config=OpenAPIConfig(title="Django mounts", version="1", path="/docs", exclude_paths=["/admin"])
        )
        api.mount_django("/", app=asgi_app, clear_root_path=True, include_in_schema=True)
        spec = _schema(api)

    assert "/administrators/users/" in spec["paths"]
    assert "/admin/users/" not in spec["paths"]
    # The docs path is a whole prefix too: /documentation is not under /docs.
    assert "/documentation/page/" in spec["paths"]


def test_duplicate_django_operation_ids_are_unique(monkeypatch):
    patterns = [
        path("one/", manifest, name="same-name"),
        path("two/", manifest, name="same-name"),
    ]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django("/", app=asgi_app, clear_root_path=True, include_in_schema=True)
        spec = _schema(api)

    ids = {
        spec["paths"]["/one/"]["get"]["operationId"],
        spec["paths"]["/two/"]["get"]["operationId"],
    }
    assert ids == {"get_same_name", "get_same_name_2"}


def test_django_operation_id_does_not_collide_with_a_bolt_one(monkeypatch):
    patterns = [path("manifest.json", manifest, name="bolt_manifest")]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()

        @api.get("/bolt")
        async def bolt_manifest():
            return {}

        api.mount_django("/django", app=asgi_app, include_in_schema=True)
        spec = _schema(api)

    assert spec["paths"]["/bolt"]["get"]["operationId"] == "get_bolt_manifest"
    assert spec["paths"]["/django/manifest.json"]["get"]["operationId"] == "get_bolt_manifest_2"


def test_routes_keep_django_forward_order(monkeypatch):
    """Django serves the first matching callback, and the schema keeps it."""
    patterns = [
        path("same/", manifest, name="first"),
        path("same/", undocumented, name="second"),
    ]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django("/", app=asgi_app, clear_root_path=True, include_in_schema=True)
        spec = _schema(api)

    assert spec["paths"]["/same/"]["get"]["summary"] == "Return the web manifest."


def test_resolver_fragments_concatenate_without_a_slash(monkeypatch):
    """path("pre", include([path("fix/", ...)])) serves /prefix/, not /pre/fix/."""
    patterns = [path("pre", include([path("fix/", manifest, name="prefix-route")]))]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django("/", app=asgi_app, clear_root_path=True, include_in_schema=True)
        spec = _schema(api)

    assert "/prefix/" in spec["paths"]
    assert not any(name.startswith("/pre/") for name in spec["paths"])


def test_a_logging_decorator_does_not_hide_methods(monkeypatch):
    """Only the request_method_list closure of require_http_methods() restricts."""

    def logging_decorator(view):
        methods = ["POST"]

        @wraps(view)
        def wrapper(request, *args, **kwargs):
            if not methods:  # Keep the collection in the closure.
                return None
            return view(request, *args, **kwargs)

        return wrapper

    patterns = [path("logged/", logging_decorator(manifest), name="logged")]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django("/", app=asgi_app, clear_root_path=True, include_in_schema=True)
        spec = _schema(api)

    assert set(spec["paths"]["/logged/"]) == {"get", "post", "put", "patch", "delete", "head", "options", "trace"}


def test_as_view_http_method_names_override_is_read(monkeypatch):
    class BothView(View):
        def get(self, request):
            return HttpResponse("g")

        def post(self, request):
            return HttpResponse("p")

    patterns = [path("both/", BothView.as_view(http_method_names=["post"]), name="both")]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django("/", app=asgi_app, clear_root_path=True, include_in_schema=True)
        spec = _schema(api)

    assert set(spec["paths"]["/both/"]) == {"post"}


def test_force_script_name_keeps_the_urlconf_path(monkeypatch):
    """Django uses FORCE_SCRIPT_NAME instead of root_path, so the prefix is not added twice."""
    patterns = [
        path("legacy/page", manifest, name="page"),
        path("other", manifest, name="other"),
    ]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__, FORCE_SCRIPT_NAME="/site"):
        api = _new_api()
        api.mount_django("/legacy", app=asgi_app, include_in_schema=True)
        spec = _schema(api)

    assert "/legacy/page" in spec["paths"]
    assert not any(name.startswith("/legacy/legacy/") for name in spec["paths"])
    # The URLconf pattern without the mount path does not match at runtime.
    assert "/legacy/other" not in spec["paths"]


def test_excluded_subtree_reports_no_diagnostic(monkeypatch):
    """An unsupported pattern under exclude_paths cannot fail strict generation."""
    patterns = [
        path("internal/", include([re_path(r"^broken/(?P<value>.+)/$", either, name="broken")])),
        path("public/", manifest, name="public"),
    ]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__):
        api = BoltAPI(
            openapi_config=OpenAPIConfig(title="Django mounts", version="1", strict=True, exclude_paths=["/internal"])
        )
        api.mount_django("/", app=asgi_app, clear_root_path=True, include_in_schema=True)
        spec = _schema(api)

    assert "/public/" in spec["paths"]


def test_template_shape_collision_keeps_one_path(monkeypatch):
    """OpenAPI forbids /items/{id}/ and /items/{slug}/ together."""
    patterns = [
        path("items/<int:id>/", manifest, name="item-id"),
        path("items/<slug:slug>/", manifest, name="item-slug"),
    ]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django("/", app=asgi_app, clear_root_path=True, include_in_schema=True)
        spec = _schema(api)

    assert [name for name in spec["paths"] if name.startswith("/items/")] == ["/items/{id}/"]


def test_trailing_slash_paths_stay_distinct(monkeypatch):
    """Django serves "items" and "items/" as two URLs, so both are documented."""
    patterns = [
        path("items", manifest, name="items"),
        path("items/", manifest, name="items-slash"),
    ]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django("/", app=asgi_app, clear_root_path=True, include_in_schema=True)
        spec = _schema(api)

    assert "/items" in spec["paths"]
    assert "/items/" in spec["paths"]


def test_unreadable_urlconf_warns_without_strict(caplog):
    api = _new_api()
    api.mount_django("/plugins", app=asgi_app, clear_root_path=True, include_in_schema=True)
    with override_settings(ROOT_URLCONF="missing_urlconf_for_django_mount_openapi"):
        spec = _schema(api)

    assert not any(name.startswith("/plugins") for name in spec["paths"])
    assert any("Could not inspect Django URL patterns" in record.getMessage() for record in caplog.records)


def test_merge_keeps_django_mount_openapi_metadata():
    first = _new_api()

    @first.get("/x")
    async def x():
        return {}

    first.mount_django(
        "/plugins", app=asgi_app, include_in_schema=True, clear_root_path=True, urlconf="urlconf_for_merge"
    )
    second = _new_api()

    @second.get("/y")
    async def y():
        return {}

    merged = Command().merge_apis([("first.api", first), ("second.api", second)])

    metadata = merged._asgi_mount_openapi["/plugins"]
    assert metadata["include_in_schema"] is True
    assert metadata["clear_root_path"] is True
    assert metadata["urlconf"] == "urlconf_for_merge"


def test_a_nested_mount_keeps_its_openapi_metadata():
    parent = _new_api()
    child = _new_api()
    child.mount_django(
        "/plugins", app=asgi_app, include_in_schema=True, clear_root_path=True, urlconf="urlconf_for_nested"
    )
    parent.mount("/child", child)

    metadata = parent._asgi_mount_openapi["/child/plugins"]
    assert metadata["include_in_schema"] is True
    assert metadata["clear_root_path"] is True
    assert metadata["urlconf"] == "urlconf_for_nested"


def _spec_for(monkeypatch, patterns, *, config=None, mount="/", clear_root_path=True, **settings):
    """Build the schema of arbitrary root URLconf patterns."""
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__, **settings):
        api = BoltAPI(openapi_config=config or OpenAPIConfig(title="Django mounts", version="1"))
        api.mount_django(mount, app=asgi_app, clear_root_path=clear_root_path, include_in_schema=True)
        return _schema(api)


def test_control_escape_in_a_class_is_decoded(monkeypatch):
    """[\\t-~] spans /, so it is not a single-segment parameter."""
    patterns = [re_path(r"^files/(?P<name>[\t-~]+)/$", manifest, name="control-range")]
    spec = _spec_for(monkeypatch, patterns)
    assert not any(name.startswith("/files/") for name in spec["paths"])


@pytest.mark.parametrize(
    "patterns",
    [
        [re_path(r"^catalog/\{item\}/$", manifest, name="literal-braces")],
        [path("catalog/{item}/", manifest, name="literal-braces")],
    ],
    ids=["regex", "path"],
)
def test_literal_braces_are_skipped(monkeypatch, patterns):
    """A literal brace would read as a parameter in OpenAPI."""
    spec = _spec_for(monkeypatch, patterns)
    assert not any("catalog" in name for name in spec["paths"])


def test_anchored_include_is_skipped(monkeypatch):
    """A parent regex that ends the path cannot have children."""
    patterns = [re_path(r"^pre/$", include([path("child/", manifest, name="child")]))]
    spec = _spec_for(monkeypatch, patterns)
    assert not any("child" in name for name in spec["paths"])


def test_unanchored_end_include_is_documented(monkeypatch):
    patterns = [re_path(r"^pre/", include([path("child/", manifest, name="child")]))]
    spec = _spec_for(monkeypatch, patterns)
    assert "/pre/child/" in spec["paths"]


def test_mount_filter_does_not_prune_mid_segment(monkeypatch):
    """path("pre", include([path("fix/", ...)])) completes to /prefix/."""
    patterns = [path("pre", include([path("fix/", manifest, name="prefix-route")]))]
    spec = _spec_for(monkeypatch, patterns, mount="/prefix")
    assert "/prefix/" in spec["paths"]


def test_exclude_paths_applies_to_public_paths(monkeypatch):
    """admin/status is public at /legacy/admin/status, not under /admin."""
    patterns = [path("admin/status", manifest, name="status")]
    spec = _spec_for(monkeypatch, patterns, mount="/legacy", clear_root_path=False)
    assert "/legacy/admin/status" in spec["paths"]


def test_exclude_paths_of_the_public_mount_suppress_diagnostics(monkeypatch):
    patterns = [path("internal/", include([re_path(r"^broken/(?P<value>.+)/$", either, name="broken")]))]
    config = OpenAPIConfig(title="Django mounts", version="1", strict=True, exclude_paths=["/legacy/internal"])
    # The unsupported regex is under the excluded public subtree: no strict error.
    _spec_for(monkeypatch, patterns, mount="/legacy", clear_root_path=False, config=config)


def test_method_restrictions_intersect(monkeypatch):
    patterns = [path("both/", require_http_methods(["GET", "POST"])(require_POST(manifest)), name="both")]
    spec = _spec_for(monkeypatch, patterns)
    assert set(spec["paths"]["/both/"]) == {"post"}


def test_method_restriction_intersects_the_class(monkeypatch):
    class GetOnly(View):
        def get(self, request):
            return HttpResponse("g")

    patterns = [path("class/", require_POST(GetOnly.as_view()), name="class")]
    spec = _spec_for(monkeypatch, patterns)
    assert "/class/" not in spec["paths"]


def test_hidden_bolt_route_owns_the_path(monkeypatch):
    """A route that is not in the schema still handles the request."""
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()

        @api.get("/plugins/manifest.json", include_in_schema=False)
        async def hidden():
            return {}

        api.mount_django("/plugins", app=asgi_app, clear_root_path=True, include_in_schema=True)
        spec = _schema(api)

    # The routable Django methods get Bolt's 405, but TRACE is forwarded to the
    # mount. The hidden Bolt route is not in the schema.
    assert set(spec["paths"]["/plugins/manifest.json"]) == {"trace"}
    # The discovery pass still documents the paths that the route does not own.
    assert "/plugins/actions/create/" in spec["paths"]


def test_bolt_template_route_owns_concrete_django_paths(monkeypatch):
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()

        @api.get("/plugins/{name}")
        async def plugin(name: str):
            return {}

        api.mount_django("/plugins", app=asgi_app, clear_root_path=True, include_in_schema=True)
        spec = _schema(api)

    assert set(spec["paths"]["/plugins/manifest.json"]) == {"trace"}
    # A template with more segments is not owned by a one-segment route.
    assert "/plugins/things/{thing_id}/" in spec["paths"]
    assert "/plugins/actions/create/" in spec["paths"]


def test_a_more_specific_asgi_mount_owns_the_path(monkeypatch):
    patterns = [
        path("plugins/manifest.json", manifest, name="manifest"),
        path("plugins/internal/ping", manifest, name="ping"),
    ]
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_asgi("/plugins/internal", asgi_app)
        api.mount_django("/plugins", app=asgi_app, clear_root_path=True, include_in_schema=True)
        monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
        spec = _schema(api)

    assert "/plugins/manifest.json" in spec["paths"]
    assert "/plugins/internal/ping" not in spec["paths"]


def test_first_callback_of_a_path_wins(monkeypatch):
    """Django serves the first pattern for every method of the path."""
    patterns = [
        path("same/", read_only, name="first"),
        path("same/", manifest, name="second"),
    ]
    spec = _spec_for(monkeypatch, patterns)
    assert set(spec["paths"]["/same/"]) == {"get"}


# ── Regressions of the second review round ─────────────────────────────────


def test_lazy_route_values_are_converted(monkeypatch):
    """path(gettext_lazy(...)) keeps a lazy value in _route."""
    patterns = [
        path(gettext_lazy("about/"), manifest, name="about"),
        path(gettext_lazy("pre/"), include([path("child/", manifest, name="child")])),
        path(gettext_lazy("files/<path:rest>"), manifest, name="lazy-catch-all"),
    ]
    spec = _spec_for(monkeypatch, patterns)
    assert "/about/" in spec["paths"]
    assert "/pre/child/" in spec["paths"]
    assert not any(name.startswith("/files/") for name in spec["paths"])


def test_mixed_regex_alternatives_document_the_mounted_one(monkeypatch):
    """Each alternative is a path; only the one under the mount survives."""
    patterns = [re_path(r"^outside/|plugins/legacy/$", either, name="either")]
    config = OpenAPIConfig(title="Django mounts", version="1", strict=True)
    spec = _spec_for(monkeypatch, patterns, mount="/plugins", config=config)
    assert "/plugins/legacy/" in spec["paths"]
    assert "/outside/" not in spec["paths"]


def test_regex_alternatives_all_outside_the_mount_do_not_fail_strict(monkeypatch):
    patterns = [re_path(r"^outside/|other/$", either, name="either")]
    config = OpenAPIConfig(title="Django mounts", version="1", strict=True)
    spec = _spec_for(monkeypatch, patterns, mount="/plugins", config=config)
    assert not any(name.startswith(("/outside", "/other")) for name in spec["paths"])


def test_repeated_parameter_outside_the_mount_does_not_fail_strict(monkeypatch):
    """outside/<int:id>/<slug:id>/ is not under the clearing /plugins mount."""
    patterns = [path("outside/<int:id>/", include([path("<slug:id>/", tenant_view, name="tenant")]))]
    config = OpenAPIConfig(title="Django mounts", version="1", strict=True)
    spec = _spec_for(monkeypatch, patterns, mount="/plugins", config=config)
    assert not any("outside" in name for name in spec["paths"])


def test_an_excluded_regex_alternative_does_not_report(monkeypatch):
    """The alternative under the mount is excluded, so nothing is reported."""
    patterns = [re_path(r"^outside/|plugins/legacy/$", either, name="either")]
    config = OpenAPIConfig(title="Django mounts", version="1", strict=True, exclude_paths=["/plugins/legacy"])
    _spec_for(monkeypatch, patterns, mount="/plugins", config=config)


def test_repeated_parameter_under_an_excluded_subtree_does_not_fail_strict(monkeypatch):
    patterns = [path("plugins/hidden/<int:id>/", include([path("<slug:id>/", tenant_view, name="tenant")]))]
    config = OpenAPIConfig(title="Django mounts", version="1", strict=True, exclude_paths=["/plugins/hidden"])
    _spec_for(monkeypatch, patterns, mount="/plugins", config=config)


def test_repeated_parameter_under_the_mount_is_logged_in_strict_mode(monkeypatch, caplog):
    patterns = [path("plugins/inside/<int:id>/", include([path("<slug:id>/", tenant_view, name="tenant")]))]
    config = OpenAPIConfig(title="Django mounts", version="1", strict=True)
    with caplog.at_level("DEBUG", logger="django_bolt.openapi.schema_generator"):
        spec = _spec_for(monkeypatch, patterns, mount="/plugins", config=config)
    assert not any("tenant" in name for name in spec["paths"])
    assert "repeats a parameter name" in caplog.text


def test_empty_method_restriction_documents_nothing(monkeypatch):
    patterns = [path("empty/", require_http_methods([])(manifest), name="empty")]
    spec = _spec_for(monkeypatch, patterns)
    assert "/empty/" not in spec["paths"]


def test_unsupported_methods_are_intersected_with_the_supported_set(monkeypatch):
    patterns = [path("mixed/", require_http_methods(["GET", "PROPFIND"])(manifest), name="mixed")]
    spec = _spec_for(monkeypatch, patterns)
    assert set(spec["paths"]["/mixed/"]) == {"get"}


def test_lowercase_method_token_allows_nothing(monkeypatch):
    """Django compares the method token exactly, so "get" rejects GET."""
    patterns = [path("lower/", require_http_methods(["get"])(manifest), name="lower")]
    spec = _spec_for(monkeypatch, patterns)
    assert "/lower/" not in spec["paths"]


def test_a_catch_all_registered_first_hides_a_later_static_route(monkeypatch):
    patterns = [
        path("files/<path:rest>", require_POST(manifest), name="catch-all"),
        path("files/status", read_only, name="status"),
    ]
    spec = _spec_for(monkeypatch, patterns)
    assert "/files/status" not in spec["paths"]


def test_a_static_route_registered_first_keeps_its_get(monkeypatch):
    patterns = [
        path("files/status", read_only, name="status"),
        path("files/<str:name>", require_POST(manifest), name="catch-all"),
    ]
    spec = _spec_for(monkeypatch, patterns)
    assert "get" in spec["paths"]["/files/status"]


def test_a_shadowed_later_route_reports_a_strict_diagnostic(monkeypatch):
    patterns = [
        path("files/<path:rest>", require_POST(manifest), name="catch-all"),
        path("files/status", read_only, name="status"),
    ]
    config = OpenAPIConfig(title="Django mounts", version="1", strict=True)
    with pytest.raises(OpenAPIStrictError) as error:
        _spec_for(monkeypatch, patterns, config=config)
    assert "unreachable mounted Django operation: /files/status" in str(error.value)


def test_mcp_mount_owns_its_path(monkeypatch):
    patterns = [
        path("rpc", manifest, name="rpc"),
        path("rpc/", manifest, name="rpc-slash"),
        path("rpc/extra", manifest, name="rpc-extra"),
        path("status", manifest, name="status"),
    ]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api._mcp_mounts.append({"path": "/plugins/rpc"})
        api.mount_django("/plugins", app=asgi_app, clear_root_path=False, include_in_schema=True)
        spec = _schema(api)

    # The runtime matches the exact path or one trailing slash, not a subtree.
    assert "/plugins/rpc" not in spec["paths"]
    assert "/plugins/rpc/" not in spec["paths"]
    assert "/plugins/rpc/extra" in spec["paths"]
    assert "/plugins/status" in spec["paths"]


def test_bolt_route_keeps_the_django_trace_operation(monkeypatch):
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()

        @api.get("/plugins/manifest.json")
        async def bolt_manifest():
            return {}

        api.mount_django("/plugins", app=asgi_app, clear_root_path=True, include_in_schema=True)
        spec = _schema(api)

    item = spec["paths"]["/plugins/manifest.json"]
    assert item["get"]["operationId"] == "get_bolt_manifest"
    # A routable method gets Bolt's 405 before the mount; TRACE is forwarded.
    assert not {"post", "put", "patch", "delete", "head", "options"} & set(item)
    assert "trace" in item


@pytest.mark.parametrize(
    ("bolt_path", "django_path"),
    [
        ("/plugins/%70ing", "ping"),
        ("/plugins/%7Euser", "~user"),
    ],
)
def test_an_escaped_bolt_route_shadows_the_normalized_django_path(monkeypatch, bolt_path, django_path):
    """The router compares normalized escapes: %70 is p and %7E is ~."""
    patterns = [path(django_path, manifest, name="target")]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()

        @api.get(bolt_path)
        async def ping():
            return {}

        api.mount_django("/plugins", app=asgi_app, clear_root_path=False, include_in_schema=True)
        spec = _schema(api)

    assert "get" in spec["paths"][bolt_path]
    # The routable Django methods are blocked by Bolt; TRACE is forwarded.
    assert set(spec["paths"][f"/plugins/{django_path}"]) == {"trace"}


def test_a_percent_in_a_django_literal_is_another_wire_escape(monkeypatch):
    """A Django literal %2F is matched from %252F, so Bolt's %2F route is elsewhere."""
    patterns = [path("a%2Fb", manifest, name="literal")]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()

        @api.get("/plugins/a%2fb")
        async def escaped():
            return {}

        api.mount_django("/plugins", app=asgi_app, clear_root_path=False, include_in_schema=True)
        spec = _schema(api)

    assert "get" in spec["paths"]["/plugins/a%2fb"]
    # The URLconf literal needs %252F on the wire, which Bolt's route does not
    # own, and the published key is that callable spelling.
    assert "post" in spec["paths"]["/plugins/a%252Fb"]


def test_the_asgi_mount_decodes_an_escaped_slash():
    """The Django side sees /, so a literal %2F is a different URL."""
    captured = []

    async def capture(scope, receive, send):
        await receive()
        captured.append(scope["path"])
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    api = _new_api()
    api.mount_django("/plugins", app=capture)

    with TestClient(api) as client:
        assert client.get("/plugins/a%2Fb").status_code == 204

    # The Django mount keeps the prefix in path (it is also the root_path).
    assert captured == ["/plugins/a/b"]


def test_django_get_does_not_replace_a_websocket_operation(monkeypatch):
    patterns = [path("ws", manifest, name="ws-http")]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()

        @api.websocket("/plugins/ws")
        async def socket(websocket):
            return None

        api.mount_django("/plugins", app=asgi_app, clear_root_path=False, include_in_schema=True)
        spec = _schema(api)

    item = spec["paths"]["/plugins/ws"]
    assert item.get("x-websocket") is True
    assert "101" in item["get"]["responses"]
    assert any(parameter["name"] == "Upgrade" for parameter in item["get"]["parameters"])
    # The WebSocket is an Actix resource at this exact path: Actix answers 405
    # to every other method there, so the Django POST never reaches the mount.
    assert set(item) == {"get", "x-websocket"}


def test_generate_starts_with_fresh_django_diagnostics():
    """A corrected URLconf must not raise with a diagnostic of an earlier call."""
    api = BoltAPI(openapi_config=OpenAPIConfig(title="Django mounts", version="1", strict=True))
    api.mount_django("/plugins", app=asgi_app, clear_root_path=True, include_in_schema=True)
    generator = SchemaGenerator(api, api._openapi_config)

    with (
        override_settings(ROOT_URLCONF="missing_urlconf_for_django_mount_openapi"),
        pytest.raises(OpenAPIStrictError),
    ):
        generator.generate()

    with override_settings(ROOT_URLCONF=__name__):
        spec = generator.generate().to_schema()

    assert "/plugins/manifest.json" in spec["paths"]


# ── Regressions of the final audit ─────────────────────────────────────────


class _ExplodingConverter:
    regex = "[^/]+"

    def to_python(self, value):
        raise RuntimeError("converter exploded")

    def to_url(self, value):
        return str(value)


def test_an_optional_atom_is_not_a_mandatory_prefix(monkeypatch, caplog):
    """x? can be absent, so ^x?plugins/ does not prove /plugins/."""
    patterns = [re_path(r"^x?plugins/legacy/$", either, name="either")]
    config = OpenAPIConfig(title="Django mounts", version="1", strict=True)
    with caplog.at_level("DEBUG", logger="django_bolt.openapi.schema_generator"):
        spec = _spec_for(monkeypatch, patterns, mount="/plugins", config=config)
    assert not any("plugins" in name for name in spec["paths"])
    assert "no OpenAPI path form" in caplog.text


def test_an_optional_atom_after_an_outside_prefix_stays_outside(monkeypatch):
    patterns = [re_path(r"^outside/x?/$", either, name="either")]
    config = OpenAPIConfig(title="Django mounts", version="1", strict=True)
    _spec_for(monkeypatch, patterns, mount="/plugins", config=config)


def test_an_optional_slash_does_not_hide_an_excluded_diagnostic(monkeypatch, caplog):
    """^internal/?ized/$ also matches /internalized/, which is not excluded."""
    patterns = [re_path(r"^internal/?ized/$", either, name="either")]
    config = OpenAPIConfig(title="Django mounts", version="1", strict=True, exclude_paths=["/internal"])
    with caplog.at_level("DEBUG", logger="django_bolt.openapi.schema_generator"):
        spec = _spec_for(monkeypatch, patterns, config=config)
    assert not any("internal" in name for name in spec["paths"])
    assert "no OpenAPI path form" in caplog.text


def test_ownership_uses_the_walked_urlconf_not_a_thread_override(monkeypatch):
    patterns = [path("status/", read_only, name="status")]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    override = types.ModuleType("override_urlconf_for_openapi")
    override.urlpatterns = [path("status/", manifest, name="other")]
    monkeypatch.setitem(sys.modules, "override_urlconf_for_openapi", override)

    with override_settings(ROOT_URLCONF=__name__):
        # A settings change clears an earlier override, so install it after.
        set_urlconf("override_urlconf_for_openapi")
        try:
            api = _new_api()
            api.mount_django("/", app=asgi_app, clear_root_path=True, include_in_schema=True)
            spec = _schema(api)
        finally:
            set_urlconf(None)

    # The override maps /status/ to another callback; the walked URLconf wins.
    assert "get" in spec["paths"]["/status/"]


@pytest.mark.parametrize("strict", [True, False])
def test_a_custom_converter_of_an_earlier_pattern_is_not_called(monkeypatch, caplog, strict):
    """Resolving /status/ would try the earlier pattern first: keep it unverified."""
    converters.REGISTERED_CONVERTERS["exploding"] = _ExplodingConverter()
    converters.get_converters.cache_clear()
    try:
        patterns = [
            path("<exploding:value>/", manifest, name="early"),
            path("status/", read_only, name="status"),
        ]
        monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
        api = BoltAPI(openapi_config=OpenAPIConfig(title="Django mounts", version="1", strict=strict))
        api.mount_django("/", app=asgi_app, clear_root_path=True, include_in_schema=True)
        with override_settings(ROOT_URLCONF=__name__):
            spec = _schema(api)
    finally:
        del converters.REGISTERED_CONVERTERS["exploding"]
        converters.get_converters.cache_clear()

    assert not any("converter exploded" in record.getMessage() for record in caplog.records)
    operation = spec["paths"]["/status/"]["get"]
    assert operation["x-django-openapi-unverified"] is True


@pytest.mark.parametrize("strict", [True, False])
def test_a_resolver_error_keeps_the_route(monkeypatch, strict):
    """An exception from application code is not a contradiction: log it and keep the route."""
    patterns = [path("<str:early>/", manifest, name="early"), path("status/", read_only, name="status")]

    def raising_resolve(self, path):
        raise RuntimeError("converter exploded")

    monkeypatch.setattr(URLResolver, "resolve", raising_resolve)
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    api = BoltAPI(openapi_config=OpenAPIConfig(title="Django mounts", version="1", strict=strict))
    api.mount_django("/", app=asgi_app, clear_root_path=True, include_in_schema=True)
    with override_settings(ROOT_URLCONF=__name__):
        spec = _schema(api)

    assert "get" in spec["paths"]["/status/"]
    # The probe raised, so ownership is unproven: the operation says so.
    assert spec["paths"]["/status/"]["get"]["x-django-openapi-unverified"] is True


def test_a_parameterized_route_is_not_hidden_by_partial_samples(monkeypatch):
    """files/x/ and files/test/ shadow some values, but files/ready/ still works."""
    # The static routes share one callback; the regex route must be another,
    # or an identity check would call a shadowed sample a reach.
    patterns = [
        path("files/x/", read_only, name="x"),
        path("files/test/", read_only, name="test"),
        re_path(r"^files/(?P<name>[a-z]+)/$", manifest, name="name"),
    ]
    spec = _spec_for(monkeypatch, patterns)
    assert "/files/{name}/" in spec["paths"]


def test_a_parameterized_route_behind_a_catch_all_is_skipped(monkeypatch):
    patterns = [
        path("<path:rest>", require_POST(manifest), name="catch-all"),
        path("files/<str:name>/", manifest, name="files"),
    ]
    spec = _spec_for(monkeypatch, patterns)
    assert not any(name.startswith("/files/") for name in spec["paths"])


def test_a_regex_catch_all_still_hides_a_parameterized_route(monkeypatch):
    patterns = [
        re_path(r"^files/(?P<rest>.+)$", require_POST(manifest), name="catch-all"),
        path("files/<str:name>/", manifest, name="files"),
    ]
    spec = _spec_for(monkeypatch, patterns)
    assert not any(name.startswith("/files/") for name in spec["paths"])


def test_a_mount_segment_fixes_a_whole_placeholder(monkeypatch):
    """The /plugins mount fixes <slug:tenant>, so Django serves /plugins/status/."""
    patterns = [path("<slug:tenant>/status/", manifest, name="tenant-status")]
    spec = _spec_for(monkeypatch, patterns, mount="/plugins")
    operation = spec["paths"]["/plugins/status/"]["get"]
    assert "parameters" not in operation


def test_a_mount_segment_must_satisfy_the_converter(monkeypatch):
    patterns = [path("<int:tenant>/status/", manifest, name="tenant-status")]
    spec = _spec_for(monkeypatch, patterns, mount="/plugins")
    assert "/plugins/status/" not in spec["paths"]


def test_an_active_media_scope_hides_its_paths(monkeypatch, tmp_path):
    patterns = [
        path("media/status", manifest, name="media-status"),
        path("mediax/status", manifest, name="mediax-status"),
    ]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__, MEDIA_URL="/media/", MEDIA_ROOT=str(tmp_path)):
        api = _new_api()
        api.mount_django("/", app=asgi_app, clear_root_path=True, include_in_schema=True)
        spec = _schema(api)

    assert "/media/status" not in spec["paths"]
    assert "/mediax/status" in spec["paths"]


def test_an_inactive_media_scope_leaves_the_django_path(monkeypatch):
    patterns = [path("media/status", manifest, name="media-status")]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__, MEDIA_URL="/media/", MEDIA_ROOT=""):
        api = _new_api()
        api.mount_django("/", app=asgi_app, clear_root_path=True, include_in_schema=True)
        spec = _schema(api)

    assert "/media/status" in spec["paths"]


def test_an_active_static_scope_hides_its_paths(monkeypatch, tmp_path):
    patterns = [path("assets/status", manifest, name="static-status")]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(
        ROOT_URLCONF=__name__,
        DEBUG=False,
        STATIC_URL="/assets/",
        STATIC_ROOT=str(tmp_path),
        STATICFILES_DIRS=[],
    ):
        api = _new_api()
        api.mount_django("/", app=asgi_app, clear_root_path=True, include_in_schema=True)
        spec = _schema(api)

    assert "/assets/status" not in spec["paths"]


def test_an_inactive_static_scope_leaves_the_django_path(monkeypatch, tmp_path):
    patterns = [path("assets/status", manifest, name="static-status")]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(
        ROOT_URLCONF=__name__,
        DEBUG=False,
        STATIC_URL="/assets/",
        STATIC_ROOT=str(tmp_path / "missing"),
        STATICFILES_DIRS=[],
    ):
        api = _new_api()
        api.mount_django("/", app=asgi_app, clear_root_path=True, include_in_schema=True)
        spec = _schema(api)

    assert "/assets/status" in spec["paths"]


def test_a_schema_without_django_mounts_builds_no_collision_indexes(monkeypatch):
    def fail(*_args):
        raise AssertionError("an opted-in mount is required")

    monkeypatch.setattr(schema_generator_module, "_bolt_route_matchers", fail)
    monkeypatch.setattr(schema_generator_module, "installed_file_scope_prefixes", fail)
    api = _new_api()

    @api.get("/ping")
    async def ping():
        return {}

    spec = _schema(api)
    assert "/ping" in spec["paths"]


def test_a_mount_segment_fixes_only_the_placeholders_it_consumes(monkeypatch):
    patterns = [path("<slug:tenant>/<slug:item>/", manifest, name="item")]
    spec = _spec_for(monkeypatch, patterns, mount="/plugins")
    operation = spec["paths"]["/plugins/{item}/"]["get"]
    assert [parameter["name"] for parameter in operation["parameters"]] == ["item"]


# ── Fourth review round ────────────────────────────────────────────────────


class _RejectingConverter:
    regex = "[^/]+"

    def to_python(self, value):
        raise ValueError("rejected")

    def to_url(self, value):
        return str(value)


class _DigitsPath(PathConverter):
    regex = "[0-9]+"


def test_an_unanchored_include_does_not_prove_the_subtree_is_outside(monkeypatch, caplog):
    """Django searches legacy/, so it can match /plugins/legacy/status/."""
    patterns = [re_path(r"legacy/", include([path("status/", manifest, name="status")]))]
    config = OpenAPIConfig(title="Django mounts", version="1", strict=True)
    with caplog.at_level("DEBUG", logger="django_bolt.openapi.schema_generator"):
        spec = _spec_for(monkeypatch, patterns, mount="/plugins", config=config)
    assert not any("legacy" in name for name in spec["paths"])
    assert "no OpenAPI path form" in caplog.text


def test_an_anchored_include_outside_the_mount_is_pruned(monkeypatch):
    patterns = [re_path(r"^legacy/", include([path("status/", manifest, name="status")]))]
    config = OpenAPIConfig(title="Django mounts", version="1", strict=True)
    spec = _spec_for(monkeypatch, patterns, mount="/plugins", config=config)
    assert not any(name.startswith("/legacy") for name in spec["paths"])


def test_a_fixed_url_uses_the_converter_regex_without_running_to_python(monkeypatch):
    """to_python() is application code: the mount segment is matched by regex."""
    converters.REGISTERED_CONVERTERS["rejecting"] = _RejectingConverter()
    converters.get_converters.cache_clear()
    try:
        patterns = [path("<rejecting:tenant>/status/", manifest, name="tenant-status")]
        spec = _spec_for(monkeypatch, patterns, mount="/plugins")
    finally:
        del converters.REGISTERED_CONVERTERS["rejecting"]
        converters.get_converters.cache_clear()

    assert "/plugins/status/" in spec["paths"]


def test_a_path_converter_subclass_is_not_a_catch_all(monkeypatch):
    converters.REGISTERED_CONVERTERS["digits"] = _DigitsPath()
    converters.get_converters.cache_clear()
    try:
        patterns = [
            path("files/<digits:rest>", require_POST(manifest), name="digits"),
            path("files/item-<int:id>", manifest, name="item"),
        ]
        spec = _spec_for(monkeypatch, patterns)
    finally:
        del converters.REGISTERED_CONVERTERS["digits"]
        converters.get_converters.cache_clear()

    assert "/files/item-{id}" in spec["paths"]


def test_a_cross_segment_backreference_is_matched_in_context(monkeypatch):
    patterns = [re_path(r"^(?P<team>[a-z]+)/(?P<mirror>(?P=team))/status/$", manifest, name="mirror")]
    spec = _spec_for(monkeypatch, patterns, mount="/acme/acme")
    assert "/acme/acme/status/" in spec["paths"]


def test_an_excluded_path_is_checked_after_the_mount_fix(monkeypatch):
    patterns = [
        path("<slug:tenant>/status/", manifest, name="one"),
        path("<slug:tenant>/status/", manifest, name="two"),
    ]
    config = OpenAPIConfig(title="Django mounts", version="1", strict=True, exclude_paths=["/plugins/status"])
    spec = _spec_for(monkeypatch, patterns, mount="/plugins", config=config)
    assert "/plugins/status/" not in spec["paths"]


def test_a_mount_fixed_candidate_wins_over_a_later_literal_path(monkeypatch):
    """Django serves the first pattern: the later duplicate of the fixed path is dropped."""
    converters.REGISTERED_CONVERTERS["rejecting"] = _RejectingConverter()
    converters.get_converters.cache_clear()
    try:
        patterns = [
            path("<rejecting:tenant>/status/", manifest, name="rejected"),
            path("plugins/status/", read_only, name="literal"),
        ]
        spec = _spec_for(monkeypatch, patterns, mount="/plugins")
    finally:
        del converters.REGISTERED_CONVERTERS["rejecting"]
        converters.get_converters.cache_clear()

    item = spec["paths"]["/plugins/status/"]
    # The first pattern wins at this URL, and its tenant is fixed by the mount.
    assert item["get"]["summary"] == "Return the web manifest."
    assert set(item) == {"get", "post", "put", "patch", "delete", "head", "options", "trace"}


def test_a_double_slash_pattern_is_not_published(monkeypatch):
    """The server merges // before routing, so the pattern never gets it."""
    with override_settings(ROOT_URLCONF=__name__):
        api = BoltAPI(
            trailing_slash="keep",
            openapi_config=OpenAPIConfig(title="Django mounts", version="1", strict=True),
        )

        @api.get("/items/")
        async def bolt_items():
            return {}

        api.mount_django("/", app=asgi_app, clear_root_path=True, include_in_schema=True)
        monkeypatch.setattr(
            sys.modules[__name__], "urlpatterns", [path("items//", manifest, name="double")], raising=False
        )
        with pytest.raises(OpenAPIStrictError) as error:
            _schema(api)

    assert "server normalizes" in str(error.value)


def test_a_slash_alternate_is_bolt_owned(monkeypatch):
    """GET /items redirects (308) to the registered Bolt GET /items/."""
    with override_settings(ROOT_URLCONF=__name__):
        api = BoltAPI(trailing_slash="keep", openapi_config=OpenAPIConfig(title="Django mounts", version="1"))

        @api.get("/items/")
        async def bolt_items():
            return {}

        api.mount_django("/", app=asgi_app, clear_root_path=True, include_in_schema=True)
        monkeypatch.setattr(
            sys.modules[__name__], "urlpatterns", [path("items", manifest, name="items")], raising=False
        )
        spec = _schema(api)

    # The alternate form of /items is the Bolt route, so Django GET is dropped.
    assert "get" not in spec["paths"]["/items"]
    assert "trace" in spec["paths"]["/items"]


def test_a_script_name_stays_in_the_ownership_path(monkeypatch):
    patterns = [path("legacy/page", manifest, name="page")]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__, FORCE_SCRIPT_NAME="/legacy"):
        api = _new_api()

        @api.get("/page")
        async def page():
            return {}

        api.mount_django("/legacy", app=asgi_app, include_in_schema=True)
        spec = _schema(api)

    # Not only TRACE: the Django GET must survive the Bolt route /page.
    assert "get" in spec["paths"]["/legacy/page"]


def test_a_unicode_django_path_is_published_encoded(monkeypatch):
    patterns = [path("café", manifest, name="cafe")]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()

        @api.get("/plugins/café")
        async def cafe():
            return {}

        api.mount_django("/plugins", app=asgi_app, clear_root_path=False, include_in_schema=True)
        spec = _schema(api)

    # Bolt's key is as registered; the Django key is the wire spelling.
    assert "get" in spec["paths"]["/plugins/café"]
    assert set(spec["paths"]["/plugins/caf%C3%A9"]) == {"trace"}


# ── Fifth review round ─────────────────────────────────────────────────────


def test_a_fixed_converter_value_is_matched_by_its_regex(monkeypatch):
    """The tenant regex accepts "plugins"; to_python() is not run."""
    converters.REGISTERED_CONVERTERS["rejecting"] = _RejectingConverter()
    converters.get_converters.cache_clear()
    try:
        patterns = [path("<rejecting:tenant>/<slug:item>/", manifest, name="item")]
        spec = _spec_for(monkeypatch, patterns, mount="/plugins")
    finally:
        del converters.REGISTERED_CONVERTERS["rejecting"]
        converters.get_converters.cache_clear()

    assert "/plugins/{item}/" in spec["paths"]


@pytest.mark.parametrize(("names", "documented"), [(["get"], True), (["GET"], False)])
def test_http_method_names_membership_is_exact(monkeypatch, names, documented):
    """Django checks the lower-case token against the list as supplied."""

    class GetView(View):
        def get(self, request):
            return HttpResponse("g")

    patterns = [path("class/", GetView.as_view(http_method_names=names), name="class")]
    spec = _spec_for(monkeypatch, patterns)
    assert ("/class/" in spec["paths"]) is documented


def test_the_installed_file_scopes_win_over_a_later_filesystem_check(monkeypatch, tmp_path):
    """MEDIA_ROOT vanished after startup: the server still has its /media scope."""
    patterns = [path("media/status", manifest, name="media-status")]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__, MEDIA_URL="/media/", MEDIA_ROOT=str(tmp_path / "missing")):
        api = _new_api()
        api._installed_file_scope_prefixes = ("/media",)
        api.mount_django("/", app=asgi_app, clear_root_path=True, include_in_schema=True)
        spec = _schema(api)

    assert "/media/status" not in spec["paths"]


def test_an_empty_installed_snapshot_hides_no_media_path(monkeypatch, tmp_path):
    """MEDIA_ROOT appeared after startup: the server installed no /media scope."""
    patterns = [path("media/status", manifest, name="media-status")]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__, MEDIA_URL="/media/", MEDIA_ROOT=str(tmp_path)):
        api = _new_api()
        api._installed_file_scope_prefixes = ()
        api.mount_django("/", app=asgi_app, clear_root_path=True, include_in_schema=True)
        spec = _schema(api)

    assert "/media/status" in spec["paths"]


def test_a_mount_prefix_escape_is_not_encoded_twice(monkeypatch):
    """The registered /%70lugins prefix is wire form; only status/ is decoded."""
    patterns = [path("status/", manifest, name="status")]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django("/%70lugins", app=asgi_app, clear_root_path=False, include_in_schema=True)
        spec = _schema(api)

    assert "/%70lugins/status/" in spec["paths"]
    assert "/%2570lugins/status/" not in spec["paths"]


# --- Audit fixes ------------------------------------------------------------


@pytest.mark.parametrize(
    ("mount", "pattern"),
    [
        ("/%70lugins", "%70lugins/status/"),
        ("/caf%C3%A9", "caf%C3%A9/status/"),
    ],
)
def test_a_urlconf_path_starts_with_the_configured_mount_prefix(monkeypatch, mount, pattern):
    """Django gets the mount prefix as configured, so the URLconf repeats it."""
    patterns = [path(pattern, manifest, name="status")]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django(mount, app=asgi_app, clear_root_path=True, include_in_schema=True)
        spec = _schema(api)

    assert mount.rstrip("/") + "/status/" in spec["paths"]


def test_a_decoded_urlconf_does_not_match_an_escaped_mount_prefix(monkeypatch):
    """Django never sees the decoded prefix, so /plugins/status/ is not served."""
    patterns = [path("plugins/status/", manifest, name="status")]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django("/%70lugins", app=asgi_app, clear_root_path=True, include_in_schema=True)
        spec = _schema(api)

    assert "/plugins/status/" not in spec["paths"]


def test_a_backslash_z_anchored_regex_is_documented(monkeypatch):
    patterns = [re_path(r"^about/\Z", manifest, name="about")]
    spec = _spec_for(monkeypatch, patterns)

    assert "/about/" in spec["paths"]


@pytest.mark.parametrize(("expression", "documented"), [(r"about/\Z", "/about/"), (r"\Z", "/")])
def test_a_suffix_anchored_regex_without_a_start_anchor_is_skipped(monkeypatch, expression, documented):
    """Django searches a \\Z expression, so it matches any path with that suffix."""
    patterns = [re_path(expression, manifest, name="suffix")]
    spec = _spec_for(monkeypatch, patterns)

    assert documented not in spec["paths"]


def test_a_dollar_anchored_regex_needs_no_start_anchor(monkeypatch):
    """Django full-matches a "$" endpoint, so only the remaining path must match."""
    patterns = [re_path(r"foo$", manifest, name="foo")]
    spec = _spec_for(monkeypatch, patterns)

    assert "/foo" in spec["paths"]


def test_an_explicit_false_mount_wins_over_the_api_true():
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api(include_in_schema=True)
        api.mount_django("/plugins", app=asgi_app, clear_root_path=True, include_in_schema=False)

        spec = _schema(api)

    assert "/plugins/manifest.json" not in spec["paths"]


# -- Hardening pass ----------------------------------------------------------


def test_mount_django_discovers_an_explicit_urlconf(monkeypatch):
    other = types.ModuleType("other_urlconf_for_openapi")
    other.urlpatterns = [path("elsewhere/", manifest, name="elsewhere")]
    monkeypatch.setitem(sys.modules, "other_urlconf_for_openapi", other)
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", [path("root/", manifest, name="root")], raising=False)
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django(
            "/plugins",
            app=asgi_app,
            include_in_schema=True,
            urlconf="other_urlconf_for_openapi",
        )
        spec = _schema(api)

    assert "/plugins/elsewhere/" in spec["paths"]
    assert "/plugins/root/" not in spec["paths"]


def test_schema_generation_does_not_call_to_python(monkeypatch):
    calls = []

    class RecordingConverter:
        regex = "[^/]+"

        def to_python(self, value):
            calls.append(value)
            return value

        def to_url(self, value):
            return str(value)

    converters.REGISTERED_CONVERTERS["recording"] = RecordingConverter()
    converters.get_converters.cache_clear()
    try:
        patterns = [path("<recording:tenant>/status/", manifest, name="tenant-status")]
        spec = _spec_for(monkeypatch, patterns, mount="/plugins")
    finally:
        del converters.REGISTERED_CONVERTERS["recording"]
        converters.get_converters.cache_clear()

    assert "/plugins/status/" in spec["paths"]
    assert calls == []


def test_a_recursive_include_is_reported_not_recursed(monkeypatch):
    module = types.ModuleType("recursive_urlconf_for_openapi")
    monkeypatch.setitem(sys.modules, "recursive_urlconf_for_openapi", module)
    module.urlpatterns = [path("x/", include("recursive_urlconf_for_openapi"))]
    patterns = [path("loop/", include("recursive_urlconf_for_openapi"))]
    config = OpenAPIConfig(title="Django mounts", version="1", strict=True)
    with pytest.raises(OpenAPIStrictError) as error:
        _spec_for(monkeypatch, patterns, config=config)
    assert "includes itself" in str(error.value)


def test_the_walk_stops_at_a_pattern_limit(monkeypatch, caplog):
    """A duplicated include grows exponentially; the cap reports instead of stalling."""
    monkeypatch.setattr(django_urls_module, "_MAX_WALKED_PATTERNS", 64)
    current = [path("leaf/", manifest, name="leaf")]
    for _level in range(6):
        current = [path("a/", include(current)), path("b/", include(current))]
    spec = _spec_for(monkeypatch, current)
    assert spec["paths"] == {}
    assert "the URLconf expands" in caplog.text


def test_every_documented_path_resolves_to_its_view(monkeypatch):
    """Soundness invariant: the document never names a URL that Django serves differently."""
    patterns = [
        path("status/", read_only, name="status"),
        path("items/<int:item_id>/", manifest, name="item"),
        path("slugs/<slug:slug>/", manifest, name="slug"),
        path("nested/", include([path("deep/<uuid:pk>/", manifest, name="deep")])),
        re_path(r"^re/(?P<code>[-a-z]+)/$", manifest, name="re"),
        path("multi/", include(([path("child/", manifest, name="child")], "multi"), namespace="multi")),
    ]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__):
        resolver = get_resolver(__name__)
        routes = list(_iter_routes(resolver, set(), prefix="/", mount=None))
        api = _new_api()
        api.mount_django("/", app=asgi_app, clear_root_path=True, include_in_schema=True)
        spec = _schema(api)

    by_path = {}
    for route in routes:
        by_path.setdefault(route.path, route)

    samples = ["x", "1", "abc-123", "2024-01-01", "123e4567-e89b-12d3-a456-426614174000"]
    for documented_path in spec["paths"]:
        route = by_path[documented_path]
        concrete = documented_path
        for name, pattern in route.parameter_patterns:
            value = next(sample for sample in samples if re.fullmatch(pattern, sample))
            concrete = concrete.replace("{" + name + "}", value)
        match = resolver.resolve(concrete)
        assert match.func is route.callback, documented_path


# -- Regex groups and alternation -------------------------------------------


def test_a_non_capturing_group_documents_each_alternative(monkeypatch):
    patterns = [re_path(r"^items/(?:list|all)/$", manifest, name="items")]
    spec = _spec_for(monkeypatch, patterns)
    assert "/items/list/" in spec["paths"]
    assert "/items/all/" in spec["paths"]


def test_a_plain_group_is_a_path_and_not_a_parameter(monkeypatch):
    patterns = [re_path(r"^files/(alpha|beta)/$", manifest, name="files")]
    spec = _spec_for(monkeypatch, patterns)
    assert "/files/alpha/" in spec["paths"]
    assert "/files/beta/" in spec["paths"]


def test_top_level_alternatives_each_become_a_path(monkeypatch):
    patterns = [re_path(r"^foo/$|^bar/$", manifest, name="either")]
    spec = _spec_for(monkeypatch, patterns)
    assert "/foo/" in spec["paths"]
    assert "/bar/" in spec["paths"]


def test_a_named_group_inside_a_group_stays_a_parameter(monkeypatch):
    patterns = [re_path(r"^files/(?:(?P<year>[0-9]{4})/)$", manifest, name="year")]
    spec = _spec_for(monkeypatch, patterns)
    operation = spec["paths"]["/files/{year}/"]["get"]
    assert [parameter["name"] for parameter in operation["parameters"]] == ["year"]


def test_too_many_alternatives_are_skipped(monkeypatch):
    """Seven binary groups have 128 forms: the cap keeps the schema bounded."""
    pattern = "^" + "(?:a|b)" * 7 + "/$"
    patterns = [re_path(pattern, manifest, name="many")]
    spec = _spec_for(monkeypatch, patterns)
    assert not any("a" in path or "b" in path for path in spec["paths"])


def test_identical_alternatives_are_one_path(monkeypatch):
    patterns = [re_path(r"^foo$|foo$", manifest, name="foo")]
    config = OpenAPIConfig(title="Django mounts", version="1", strict=True)
    spec = _spec_for(monkeypatch, patterns, config=config)
    assert "/foo" in spec["paths"]


def test_a_named_group_inside_a_named_group_is_skipped(monkeypatch):
    """Django passes both names, but one OpenAPI parameter cannot state them."""
    patterns = [re_path(r"^files/(?P<outer>(?P<inner>[0-9]+))/$", manifest, name="nested")]
    spec = _spec_for(monkeypatch, patterns)
    assert not any("files" in path for path in spec["paths"])


def test_i18n_without_a_default_prefix_documents_both_forms(monkeypatch):
    patterns = i18n_patterns(path("about/", manifest, name="about"), prefix_default_language=False)
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django("/", app=asgi_app, clear_root_path=True, include_in_schema=True)
        spec = _schema(api)

    assert "/about/" in spec["paths"]
    (parameter,) = spec["paths"]["/{locale}/about/"]["get"]["parameters"]
    assert parameter["schema"]["enum"] == [code for code, _name in settings.LANGUAGES if code != settings.LANGUAGE_CODE]


def test_a_template_with_no_witness_is_unverified_not_dropped(monkeypatch):
    """Every sample is shadowed, but the samples are not the whole language."""
    patterns = [
        re_path(r"^files/(?!\{)[^/]+/$", read_only, name="shadow"),
        path("files/<str:name>/", manifest, name="file"),
    ]
    spec = _spec_for(monkeypatch, patterns)
    operation = spec["paths"]["/files/{name}/"]["get"]
    assert operation["x-django-openapi-unverified"] is True


def test_a_custom_converter_marks_the_operation_unverified(monkeypatch):
    converters.REGISTERED_CONVERTERS["rejecting"] = _RejectingConverter()
    converters.get_converters.cache_clear()
    try:
        patterns = [path("<rejecting:tenant>/status/", manifest, name="tenant-status")]
        spec = _spec_for(monkeypatch, patterns, mount="/plugins")
    finally:
        del converters.REGISTERED_CONVERTERS["rejecting"]
        converters.get_converters.cache_clear()

    operation = spec["paths"]["/plugins/status/"]["get"]
    assert operation["x-django-openapi-unverified"] is True


# -- Reconciled from the remote PR revision ----------------------------------


def test_a_nonempty_regex_rest_does_not_cover_an_empty_parameter(monkeypatch):
    patterns = [
        re_path(r"^items.+$", manifest, name="nonempty-rest"),
        re_path(r"^items(?P<suffix>[0-9]*)$", read_only, name="optional-suffix"),
    ]
    spec = _spec_for(monkeypatch, patterns)

    assert "get" in spec["paths"]["/items{suffix}"]


def test_an_empty_regex_rest_still_covers_a_later_parameter(monkeypatch):
    patterns = [
        re_path(r"^items.*$", manifest, name="empty-rest"),
        re_path(r"^items(?P<suffix>[0-9]*)$", read_only, name="optional-suffix"),
    ]
    spec = _spec_for(monkeypatch, patterns)

    assert "/items{suffix}" not in spec["paths"]


def test_unicode_digits_in_regex_quantifiers_do_not_abort_discovery(monkeypatch):
    patterns = [
        re_path(r"^literal{²}/$", manifest, name="unicode-quantifier"),
        path("supported/", read_only, name="supported"),
    ]
    spec = _spec_for(monkeypatch, patterns)

    assert "/supported/" in spec["paths"]


def test_rejected_candidate_does_not_reserve_path_before_ownership(monkeypatch):
    patterns = [
        path("plugins/status/", manifest, name="rejected"),
        path("plugins/status/", read_only, name="owner"),
    ]
    checked = []

    def owns_some_url(route, resolver, shadows, possible, skipped):
        checked.append(route.callback)
        return route.callback is read_only

    monkeypatch.setattr(django_urls_module, "_owns_some_url", owns_some_url)
    spec = _spec_for(monkeypatch, patterns, mount="/plugins")

    assert checked == [manifest, read_only]
    assert "get" in spec["paths"]["/plugins/status/"]
    assert spec["paths"]["/plugins/status/"]["get"]["summary"] == "Read only."


def test_staticfiles_dirs_ignores_malformed_tuple_entries(tmp_path):
    with override_settings(STATIC_ROOT=None, STATICFILES_DIRS=[("prefix",), ("prefix", "dir", "extra")]):
        assert not schema_generator_module._static_files_exist()
    # The native startup skips a directory that is not a path, and a pair with
    # a non-string prefix.
    with override_settings(STATIC_ROOT=None, STATICFILES_DIRS=[("assets", [str(tmp_path)])]):
        assert not schema_generator_module._static_files_exist()
    with override_settings(STATIC_ROOT=None, STATICFILES_DIRS=[(123, str(tmp_path))]):
        assert not schema_generator_module._static_files_exist()
    with override_settings(STATIC_ROOT=None, STATICFILES_DIRS=123):
        assert not schema_generator_module._static_files_exist()
    # A valid pair still activates the scope.
    with override_settings(STATIC_ROOT=None, STATICFILES_DIRS=[("assets", str(tmp_path))]):
        assert schema_generator_module._static_files_exist()


def test_bolt_ownership_uses_the_normalized_request_path(monkeypatch):
    patterns = [path("ping", manifest, name="ping")]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)

    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()

        @api.get("/plugins/ping")
        async def bolt_ping():
            return {}

        api.mount_django("/%70lugins", app=asgi_app, clear_root_path=False, include_in_schema=True)
        spec = _schema(api)

    assert set(spec["paths"]["/%70lugins/ping"]) == {"trace"}


# -- Independent review -------------------------------------------------------


class _LettersConverter:
    """A custom converter whose expression matches letters, not digits."""

    regex = "[a-z]+"

    def to_python(self, value):
        return value

    def to_url(self, value):
        return str(value)


def test_a_websocket_shadows_the_requoted_mount_path(monkeypatch):
    """Actix decodes %70 (but not %2F) before matching resources, so the WebSocket owns it."""
    patterns = [path("status", manifest, name="status")]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()

        @api.websocket("/plugins/status")
        async def socket(websocket):
            return None

        api.mount_django("/%70lugins", app=asgi_app, clear_root_path=False, include_in_schema=True)
        spec = _schema(api)

    # actix-router requotes /%70lugins to /plugins, so the resource intercepts it.
    assert "/%70lugins/status" not in spec["paths"]


def test_a_websocket_does_not_own_the_other_slash_form(monkeypatch):
    patterns = [path("ws/", manifest, name="ws")]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()

        @api.websocket("/plugins/ws")
        async def socket(websocket):
            return None

        api.mount_django("/plugins", app=asgi_app, clear_root_path=False, include_in_schema=True)
        spec = _schema(api)

    # The WebSocket resource is the exact path, so the trailing-slash URL reaches Django.
    assert "get" in spec["paths"]["/plugins/ws/"]


def test_a_backreference_in_a_named_group_does_not_abort_discovery(monkeypatch):
    """A fragment can be valid only in its full expression: it must not lose the mount."""
    patterns = [
        re_path(r"^(?P<team>[a-z]+)/(?P<mirror>(?P=team))/status/$", manifest, name="mirror"),
        path("supported/", read_only, name="supported"),
    ]
    spec = _spec_for(monkeypatch, patterns)

    assert "/supported/" in spec["paths"]
    operation = spec["paths"]["/{team}/{mirror}/status/"]["get"]
    assert operation["x-django-openapi-unverified"] is True


def test_a_reachable_template_is_not_dropped_by_the_witness_cap(monkeypatch):
    """The cap must try the likely values, not only the first ones of the product."""
    patterns = [
        re_path(r"^x/.*", manifest, name="shadow"),
        path("<str:a>/<str:b>/<str:c>/<str:d>/<str:e>/", read_only, name="target"),
    ]
    spec = _spec_for(monkeypatch, patterns)

    # The first combination is shadowed, but varying one parameter reaches the view.
    operation = spec["paths"]["/{a}/{b}/{c}/{d}/{e}/"]["get"]
    assert "x-django-openapi-unverified" not in operation


def test_a_custom_converter_of_an_earlier_pattern_is_not_called_for_a_template(monkeypatch, caplog):
    converters.REGISTERED_CONVERTERS["exploding"] = _ExplodingConverter()
    converters.get_converters.cache_clear()
    try:
        patterns = [
            path("<exploding:x>/", manifest, name="early"),
            path("files/<str:name>/", read_only, name="target"),
        ]
        spec = _spec_for(monkeypatch, patterns)
    finally:
        del converters.REGISTERED_CONVERTERS["exploding"]
        converters.get_converters.cache_clear()

    assert not any("converter exploded" in record.getMessage() for record in caplog.records)
    assert spec["paths"]["/files/{name}/"]["get"]["x-django-openapi-unverified"] is True


def test_a_converter_name_does_not_decide_the_parameter_schema(monkeypatch):
    """A custom converter registered under a built-in name keeps its own schema."""
    converters.REGISTERED_CONVERTERS["int"] = _LettersConverter()
    converters.get_converters.cache_clear()
    _route_to_regex.cache_clear()
    try:
        patterns = [path("<int:value>/", manifest, name="letters")]
        spec = _spec_for(monkeypatch, patterns)
    finally:
        del converters.REGISTERED_CONVERTERS["int"]
        converters.get_converters.cache_clear()
        _route_to_regex.cache_clear()

    parameter = spec["paths"]["/{value}/"]["get"]["parameters"][0]
    assert parameter["schema"] == {"type": "string"}


def test_a_character_class_does_not_define_a_parameter():
    pattern = re_path(r"^[(?P<fake>)]/(?P<real>[0-9]+)$", manifest).pattern
    patterns = dict(django_urls_module._parameter_patterns(pattern))

    assert "fake" not in patterns
    assert "real" in patterns


def test_a_reverse_only_include_is_not_documented(monkeypatch):
    """django_bolt.urls holds reverse-only entries: their view always raises Http404."""
    child = _new_api()

    @child.get("/things", name="things")
    async def things():
        return {}

    class FakeRunbolt:
        def autodiscover_apis(self):
            return [("fake.api", child)]

        def merge_apis(self, apis):
            return child

    reverse_only = ReverseOnlyURLConf(lambda: FakeRunbolt())
    patterns = [path("", (reverse_only, None, None))]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django("/legacy", app=asgi_app, include_in_schema=True)
        spec = _schema(api)

    assert not any("things" in name for name in spec["paths"])


def test_an_api_urls_include_is_not_documented(monkeypatch):
    """api.urls also expands to reverse-only entries, not to Django views."""
    child = _new_api()

    @child.get("/things", name="things")
    async def things():
        return {}

    patterns = [path("api/", child.urls)]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django("/legacy", app=asgi_app, include_in_schema=True)
        spec = _schema(api)

    assert not any("things" in name for name in spec["paths"])


def test_the_walk_limit_is_a_skip_in_strict_mode(monkeypatch, caplog):
    """A size cap is not a contradiction: strict mode does not raise for it."""
    monkeypatch.setattr(django_urls_module, "_MAX_WALKED_PATTERNS", 64)
    current = [path("leaf/", manifest, name="leaf")]
    for _level in range(6):
        current = [path("a/", include(current)), path("b/", include(current))]
    config = OpenAPIConfig(title="Django mounts", version="1", strict=True)
    spec = _spec_for(monkeypatch, current, config=config)

    assert spec["paths"] == {}
    assert "the URLconf expands" in caplog.text


def test_a_nested_mount_inherits_the_parent_include_in_schema(monkeypatch):
    patterns = [path("status/", manifest, name="status")]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    parent = _new_api(include_in_schema=True)
    child = _new_api()
    child.mount_django("/plugins", app=asgi_app)
    parent.mount("/child", child)
    with override_settings(ROOT_URLCONF=__name__):
        spec = _schema(parent)

    assert "/child/plugins/status/" in spec["paths"]


def test_a_converter_nested_in_an_earlier_include_is_not_called(monkeypatch, caplog):
    """A finished include still holds earlier patterns: its converter flag must survive."""
    converters.REGISTERED_CONVERTERS["exploding"] = _ExplodingConverter()
    converters.get_converters.cache_clear()
    try:
        patterns = [
            path("api/", include([path("<exploding:x>/", manifest, name="early")])),
            path("api/status/", read_only, name="status"),
        ]
        spec = _spec_for(monkeypatch, patterns)
    finally:
        del converters.REGISTERED_CONVERTERS["exploding"]
        converters.get_converters.cache_clear()

    assert not any("converter exploded" in record.getMessage() for record in caplog.records)
    assert "get" in spec["paths"]["/api/status/"]


def test_i18n_discovery_does_not_depend_on_the_active_language(monkeypatch):
    """LocalePrefixPattern matches the active language: discovery pins LANGUAGE_CODE."""
    patterns = i18n_patterns(path("items/<int:pk>/", manifest, name="item"), prefix_default_language=False)
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__), translation.override("fr"):
        api = _new_api()
        api.mount_django("/", app=asgi_app, clear_root_path=True, include_in_schema=True)
        spec = _schema(api)

    # The default language is served without a prefix, whatever the request language.
    assert "/items/{pk}/" in spec["paths"]
    assert "/{locale}/items/{pk}/" in spec["paths"]


def test_exclude_paths_matches_the_published_wire_path(monkeypatch):
    patterns = [path("café/", manifest, name="cafe")]

    encoded = _spec_for(
        monkeypatch, patterns, config=OpenAPIConfig(title="Django mounts", version="1", exclude_paths=["/caf%C3%A9/"])
    )
    decoded = _spec_for(
        monkeypatch, patterns, config=OpenAPIConfig(title="Django mounts", version="1", exclude_paths=["/café/"])
    )

    assert "/caf%C3%A9/" not in encoded["paths"]
    assert "/caf%C3%A9/" not in decoded["paths"]


def test_discover_normalizes_a_trailing_slash_mount_prefix(monkeypatch):
    patterns = [path("plugins/status/", manifest, name="status")]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__):
        operations = django_urls_module.discover_django_operations(
            prefix="/plugins/",
            clear_root_path=True,
            config=OpenAPIConfig(title="Django mounts", version="1"),
            diagnostics=set(),
        )

    assert {operation.wire_path for operation in operations} == {"/plugins/status/"}


def test_concurrent_schema_requests_generate_once(monkeypatch):
    """The lock makes one generation, and both callers get its snapshot."""
    api = _new_api()
    generated = []

    class SlowGenerator(schema_generator_module.SchemaGenerator):
        def generate(self):
            generated.append(1)
            time.sleep(0.05)
            return super().generate()

    monkeypatch.setattr(routes_module, "SchemaGenerator", SlowGenerator)
    registrar = routes_module.OpenAPIRouteRegistrar(api)
    threads = [threading.Thread(target=registrar._get_schema) for _index in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(generated) == 1


def test_urlconf_without_app_is_refused():
    api = _new_api()

    with pytest.raises(ValueError, match="urlconf requires app"):
        api.mount_django("/plugins", urlconf="other_urlconf_for_openapi")


def test_a_witness_does_not_resolve_when_nothing_earlier_can_match(monkeypatch):
    """The prefix index proves ownership, so the resolver (and its regexes) is skipped."""
    patterns = [
        path("other/", manifest, name="other"),
        path("files/<str:name>/", read_only, name="files"),
    ]
    calls = []
    original = URLResolver.resolve

    def counting_resolve(self, path):
        calls.append(path)
        return original(self, path)

    monkeypatch.setattr(URLResolver, "resolve", counting_resolve)
    spec = _spec_for(monkeypatch, patterns)

    assert calls == []
    assert "x-django-openapi-unverified" not in spec["paths"]["/files/{name}/"]["get"]


def test_a_skipped_pattern_is_listed_in_the_document(monkeypatch):
    """The inventory is not silently incomplete: skips ride along as an extension."""
    patterns = [re_path(r"^x/(?=y)", manifest, name="lookahead"), path("ok/", read_only, name="ok")]
    spec = _spec_for(monkeypatch, patterns)

    assert "/ok/" in spec["paths"]
    assert any("has no OpenAPI path form" in message for message in spec["x-django-openapi-skipped"])
    assert "x-django-openapi-skipped" not in _spec_for(monkeypatch, [path("ok/", read_only, name="ok")])


def test_an_anchor_inside_a_named_group_is_skipped(monkeypatch):
    """The fragment alone can match a sample that the full expression rejects."""
    patterns = [re_path(r"^(?P<x>x$)", include([re_path(r"^child$", manifest, name="child")]))]
    spec = _spec_for(monkeypatch, patterns)

    assert not any("{x}" in name for name in spec["paths"])


def test_a_backtracking_parameter_has_no_samples():
    """A nested quantifier can hang the sample match: no sample is tried."""
    assert django_urls_module._sample_candidates("([0-9a-f-]+)+z") == []
    # Ambiguous alternatives under a repeat backtrack exponentially too.
    assert django_urls_module._sample_candidates("(a|aa|aaa)+b") == []
    # So do nested capturing groups, which a flat pattern misses.
    assert django_urls_module._sample_candidates("((a)+)+b") == []
    # An optional atom under a repeat is the same ambiguity.
    assert django_urls_module._sample_candidates("(a?a?)+b") == []
    # A repeated group without an inner quantifier stays usable.
    assert "abc" in django_urls_module._sample_candidates("(?:ab)+c")


def test_a_nested_opted_in_mount_does_not_fail_strict(monkeypatch):
    """The more specific mount documents the operation, so it is not a contradiction."""
    patterns = [path("legacy/status/", manifest, name="status")]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    api = BoltAPI(openapi_config=OpenAPIConfig(title="Django mounts", version="1", strict=True))
    api.mount_django("/legacy", app=asgi_app, clear_root_path=True, include_in_schema=True)
    api.mount_django("/", app=asgi_app, clear_root_path=True, include_in_schema=True)
    with override_settings(ROOT_URLCONF=__name__):
        spec = _schema(api)

    assert "/legacy/status/" in spec["paths"]


def test_a_merged_mount_keeps_the_api_include_in_schema():
    first = _new_api(include_in_schema=True)
    first.mount_django("/plugins", app=asgi_app)
    second = _new_api()

    @second.get("/y")
    async def y():
        return {}

    merged = Command().merge_apis([("first.api", first), ("second.api", second)])

    assert merged._asgi_mount_openapi["/plugins"]["include_in_schema"] is True


def test_a_clearing_mount_fixes_the_locale_prefix(monkeypatch):
    """A mount at /en aligns with {locale}, so Django-served /en/status/ is documented."""
    patterns = i18n_patterns(path("status/", manifest, name="status"))
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__, LANGUAGE_CODE="en", LANGUAGES=[("en", "English"), ("fr", "French")]):
        api = _new_api()
        api.mount_django("/en", app=asgi_app, clear_root_path=True, include_in_schema=True)
        spec = _schema(api)

    assert "/en/status/" in spec["paths"]


def test_a_greedy_parent_does_not_give_a_verified_witness(monkeypatch):
    """The slug eats the literal, so Django never serves the fixed path."""
    patterns = [path("<slug:tenant>", include([path("status/", manifest, name="status")]))]
    spec = _spec_for(monkeypatch, patterns, mount="/plugstatus")

    assert "/plugstatus/" not in spec["paths"]


def test_a_skipped_resolver_branch_is_not_probed(monkeypatch):
    """A converter inside a skipped include must not run through a later resolve."""
    calls = []

    class RecordingConverter:
        regex = "[^/]+"

        def to_python(self, value):
            calls.append(value)
            return value

        def to_url(self, value):
            return str(value)

    converters.REGISTERED_CONVERTERS["recording"] = RecordingConverter()
    converters.get_converters.cache_clear()
    try:
        patterns = [
            re_path(r"^(?=status)(?P<bad>status)/", include([path("<recording:x>/", manifest)])),
            path("status/x/", read_only, name="later"),
        ]
        spec = _spec_for(monkeypatch, patterns)
    finally:
        del converters.REGISTERED_CONVERTERS["recording"]
        converters.get_converters.cache_clear()

    assert calls == []
    assert spec["paths"]["/status/x/"]["get"]["x-django-openapi-unverified"] is True


def test_a_root_security_requirement_is_noted_on_discovered_operations(monkeypatch):
    config = OpenAPIConfig(title="Django mounts", version="1", security=[{"BearerAuth": []}])
    patterns = [path("status/", manifest, name="status")]
    spec = _spec_for(monkeypatch, patterns, config=config)

    description = spec["paths"]["/status/"]["get"]["description"]
    assert "document-level security requirement still applies" in description


def test_an_exact_clearing_mount_prefix_uses_the_trailing_slash(monkeypatch):
    """The mount wrapper gives Django "/" for the exact prefix, so "legacy" cannot match."""
    patterns = [path("legacy", manifest, name="no-slash"), path("legacy/", read_only, name="slash")]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django("/legacy", app=asgi_app, clear_root_path=True, include_in_schema=True)
        spec = _schema(api)

    item = spec["paths"]["/legacy/"]
    assert item["get"]["summary"] == "Read only."
    assert set(item) == {"get"}
    # The no-slash pattern is not served at /legacy: Django resolves /legacy/.
    assert "/legacy" not in spec["paths"]


def test_a_catch_all_route_does_not_own_the_mount_prefix(monkeypatch):
    """matchit's catch-all needs a non-empty remainder, so /legacy/ reaches the mount."""
    patterns = [path("", manifest, name="root")]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()

        @api.get("/legacy/{rest:path}")
        async def catch_all(rest: str):
            return {}

        api.mount_django("/legacy", app=asgi_app, include_in_schema=True)
        spec = _schema(api)

    assert "get" in spec["paths"]["/legacy/"]


def test_mcp_ownership_uses_the_raw_path(monkeypatch):
    """The native MCP lookup reads the request path, not the normalized route path."""
    patterns = [path("rpc/status/", manifest, name="rpc-status")]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api._mcp_mounts.append({"path": "/plugins/rpc"})
        api.mount_django("/%70lugins", app=asgi_app, clear_root_path=False, include_in_schema=True)
        spec = _schema(api)

    assert "get" in spec["paths"]["/%70lugins/rpc/status/"]


def test_a_nested_opted_in_mount_that_publishes_nothing_fails_strict(monkeypatch):
    """Opting in is not enough: the more specific mount must document the operation."""
    empty = types.ModuleType("empty_urlconf_for_openapi")
    empty.urlpatterns = []
    monkeypatch.setitem(sys.modules, "empty_urlconf_for_openapi", empty)
    patterns = [path("legacy/status/", manifest, name="status")]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    api = BoltAPI(openapi_config=OpenAPIConfig(title="Django mounts", version="1", strict=True))
    api.mount_django(
        "/legacy",
        app=asgi_app,
        clear_root_path=True,
        include_in_schema=True,
        urlconf="empty_urlconf_for_openapi",
    )
    api.mount_django("/", app=asgi_app, clear_root_path=True, include_in_schema=True)
    with override_settings(ROOT_URLCONF=__name__), pytest.raises(OpenAPIStrictError) as error:
        _schema(api)

    assert "more specific ASGI mount" in str(error.value)


def test_an_open_ended_quantifier_is_not_a_guaranteed_prefix():
    """x{,1} can match zero times, so nothing after it is at a fixed place."""
    pattern = re_path(r"^x{,1}plugins/status/", manifest).pattern
    assert django_urls_module._literal_starts(pattern) == ("",)


def test_a_leading_bracket_class_that_spans_segments_is_skipped(monkeypatch):
    """[]!-0] is a class whose first member is ]: it can match a slash."""
    patterns = [re_path(r"^files/(?P<name>[]!-0]+)/$", manifest, name="files")]
    spec = _spec_for(monkeypatch, patterns)

    assert not any(name.startswith("/files/") for name in spec["paths"])


def test_urlconf_accepts_an_include_tuple_and_a_list(monkeypatch):
    """get_resolver() caches by argument, so an unhashable URLconf must be wrapped."""
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", [], raising=False)
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django("/listed", app=asgi_app, include_in_schema=True, urlconf=[path("x/", manifest, name="x")])
        api.mount_django(
            "/wrapped",
            app=asgi_app,
            include_in_schema=True,
            urlconf=([path("y/", manifest, name="y")], "app", "ns"),
        )
        spec = _schema(api)

    assert "/listed/x/" in spec["paths"]
    assert "/wrapped/y/" in spec["paths"]


def test_a_repeated_parameter_include_is_not_probed(monkeypatch, caplog):
    """Its children are not walked, so a later resolve must not run their converters."""
    converters.REGISTERED_CONVERTERS["exploding"] = _ExplodingConverter()
    converters.get_converters.cache_clear()
    try:
        patterns = [
            path("<str:x>/", include([path("<str:x>/", include([path("<exploding:y>/", manifest)]))])),
            path("a/b/c/", read_only, name="later"),
        ]
        spec = _spec_for(monkeypatch, patterns)
    finally:
        del converters.REGISTERED_CONVERTERS["exploding"]
        converters.get_converters.cache_clear()

    assert not any("converter exploded" in record.getMessage() for record in caplog.records)
    assert spec["paths"]["/a/b/c/"]["get"]["x-django-openapi-unverified"] is True


def test_an_exact_clearing_mount_uses_django_endpoint_matching(monkeypatch):
    """An earlier $ pattern must not steal the slash form by search."""
    patterns = [
        re_path(r"^legacy|never/$", manifest, name="either"),
        path("legacy", manifest, name="no-slash"),
        path("legacy/", read_only, name="slash"),
    ]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django("/legacy", app=asgi_app, clear_root_path=True, include_in_schema=True)
        spec = _schema(api)

    assert "/legacy" not in spec["paths"]
    assert spec["paths"]["/legacy/"]["get"]["summary"] == "Read only."


def test_discovery_restores_a_deactivated_translation(monkeypatch):
    patterns = [path("status/", manifest, name="status")]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    translation.deactivate_all()
    try:
        with override_settings(ROOT_URLCONF=__name__):
            api = _new_api()
            api.mount_django("/", app=asgi_app, clear_root_path=True, include_in_schema=True)
            _schema(api)
        assert translation.get_language() is None
    finally:
        translation.activate(settings.LANGUAGE_CODE)


def test_mount_metadata_uses_the_registered_prefix(monkeypatch):
    """An override of mount_asgi can register another path than the one passed."""
    api = _new_api()
    original = api.mount_asgi

    def prefixed(path, app):
        original("/v2" + path, app)

    monkeypatch.setattr(api, "mount_asgi", prefixed)
    api.mount_django("/legacy", app=asgi_app)

    assert "/v2/legacy" in api._asgi_mount_openapi
    assert "/legacy" not in api._asgi_mount_openapi

    # Two aliases: each gets the metadata.
    aliased_api = _new_api()
    aliased_original = aliased_api.mount_asgi

    def aliased(path, app):
        aliased_original(path, app)
        aliased_original(path + "/alias", app)

    monkeypatch.setattr(aliased_api, "mount_asgi", aliased)
    aliased_api.mount_django("/legacy", app=asgi_app)
    assert set(aliased_api._asgi_mount_openapi) == {"/legacy", "/legacy/alias"}

    # No registered prefix means no mount, so no metadata.
    silent_api = _new_api()

    def silent(_path, _app):
        return None

    monkeypatch.setattr(silent_api, "mount_asgi", silent)
    silent_api.mount_django("/legacy", app=asgi_app)
    assert silent_api._asgi_mount_openapi == {}


def test_actix_path_requotes_like_actix_router():
    """Actix decodes escapes except %25, %2F and %2B, then reads lossy UTF-8."""
    requote = schema_generator_module._actix_path

    assert requote("/%70lugins/a%2Fb%2Bc%25d") == "/plugins/a%2Fb%2Bc%25d"
    assert requote("/caf%C3%A9/") == "/café/"
    assert requote("/bad%zz%4") == "/bad%zz%4"


def test_an_active_static_scope_does_not_own_its_exact_prefix(monkeypatch, tmp_path):
    """The scope has no resource for the bare prefix: it falls back to the default service."""
    patterns = [path("assets", manifest, name="static-exact")]
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", patterns, raising=False)
    with override_settings(
        ROOT_URLCONF=__name__,
        DEBUG=False,
        STATIC_URL="/assets/",
        STATIC_ROOT=str(tmp_path),
        STATICFILES_DIRS=[],
    ):
        api = _new_api()
        api.mount_django("/", app=asgi_app, clear_root_path=True, include_in_schema=True)
        spec = _schema(api)

    assert "get" in spec["paths"]["/assets"]


def test_a_backtracking_converter_is_not_used_for_the_mount_fix():
    """The mount fix must not run a converter regex that can backtrack forever."""
    assert django_urls_module._segment_pattern("{x}", {"x": "((a)+)+b"}) is None
    assert django_urls_module._segment_pattern("{x}", {"x": "(a?a?)+b"}) is None
    assert django_urls_module._segment_pattern("{x}", {"x": "[a-z]+"}) == "(?P<x>[a-z]+)"


def test_a_one_shot_iterator_of_static_dirs_is_materialized_once(tmp_path):
    """Native startup reads the same entries after the snapshot."""
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    entries = iter([str(first), str(second)])
    with override_settings(STATIC_ROOT=None, STATICFILES_DIRS=entries):
        assert schema_generator_module._static_files_exist()
        assert list(settings.STATICFILES_DIRS) == [str(first), str(second)]
