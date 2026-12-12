"""Regression tests for schema rendering and Django middleware on docs."""

import asyncio
import sys

import msgspec
import pytest
import yaml
from django.conf import settings
from django.test import override_settings

from django_bolt import BoltAPI
from django_bolt.openapi import (
    JsonRenderPlugin,
    OpenAPIConfig,
    ScalarRenderPlugin,
    SwaggerRenderPlugin,
    YamlRenderPlugin,
)
from django_bolt.openapi.spec import Components, OpenAPIFormat, OpenAPIType, Schema
from django_bolt.testing import TestClient

from .debug_toolbar_urls import toolbar_urlpatterns


@pytest.mark.parametrize("plugin_path", ["/openapi.json", "/schema.json"])
def test_explicit_json_plugin(plugin_path):
    api = BoltAPI(
        openapi_config=OpenAPIConfig(
            title="Explicit JSON", version="1", render_plugins=[JsonRenderPlugin(path=plugin_path)]
        )
    )
    api._register_openapi_routes()
    with TestClient(api) as client:
        for url in ["/docs", f"/docs{plugin_path}", "/docs/openapi.json"]:
            response = client.get(url)
            assert response.status_code == 200, response.text
            assert response.headers["content-type"] == "application/vnd.oai.openapi+json"
            assert response.json()["info"]["title"] == "Explicit JSON"


def test_explicit_yaml_plugin():
    api = BoltAPI(openapi_config=OpenAPIConfig(title="YAML", version="1", render_plugins=[YamlRenderPlugin()]))
    api._register_openapi_routes()
    with TestClient(api) as client:
        for url in ["/docs", "/docs/openapi.yaml", "/docs/openapi.yml"]:
            response = client.get(url)
            assert response.status_code == 200, response.text
            assert response.headers["content-type"] == "text/yaml; charset=utf-8"
            assert "title: YAML" in response.text


def test_enum_value_of_a_user_schema_is_plain_text_in_json_and_yaml():
    """``OpenAPIType`` and ``OpenAPIFormat`` members of a schema of the config go out as their values."""
    legacy = Schema(type=OpenAPIType.STRING, format=OpenAPIFormat.DATE)
    api = BoltAPI(
        openapi_config=OpenAPIConfig(title="Enums", version="1", components=Components(schemas={"Legacy": legacy}))
    )
    api._register_openapi_routes()
    with TestClient(api) as client:
        as_json = client.get("/docs/openapi.json")
        as_yaml = client.get("/docs/openapi.yaml")

    assert as_json.json()["components"]["schemas"]["Legacy"] == {"type": "string", "format": "date"}
    assert as_yaml.status_code == 200, as_yaml.text
    assert yaml.safe_load(as_yaml.text)["components"]["schemas"]["Legacy"] == {"type": "string", "format": "date"}


@pytest.mark.parametrize("plugin", [ScalarRenderPlugin(), SwaggerRenderPlugin()])
def test_debug_toolbar_in_docs(plugin, monkeypatch):
    with override_settings(
        INSTALLED_APPS=[*settings.INSTALLED_APPS, "debug_toolbar"],
        ROOT_URLCONF=__name__,
        DEBUG_TOOLBAR_PANELS=["debug_toolbar.panels.timer.TimerPanel"],
        DEBUG_TOOLBAR_CONFIG={"SHOW_TOOLBAR_CALLBACK": lambda _request: True, "RENDER_PANELS": True},
    ):
        monkeypatch.setattr(
            sys.modules[__name__],
            "urlpatterns",
            toolbar_urlpatterns(),
            raising=False,
        )
        api = BoltAPI(
            django_middleware=["debug_toolbar.middleware.DebugToolbarMiddleware"],
            openapi_config=OpenAPIConfig(title="Toolbar", version="1", render_plugins=[plugin]),
        )
        api._register_openapi_routes()
        with TestClient(api) as client:
            for url in ["/docs", f"/docs{plugin.paths[0]}"]:
                response = client.get(url)
                assert response.status_code == 200, response.text
                assert 'id="djDebug"' in response.text
                assert response.text.index('id="djDebug"') < response.text.lower().rindex("</body>")
            response = client.get("/docs/openapi.json")
            assert response.status_code == 200
            assert response.json()["info"]["title"] == "Toolbar"
            assert 'id="djDebug"' not in response.text


def test_yaml_aliases_share_one_render_outside_the_request_loop(monkeypatch):
    calls = []
    dump = yaml.safe_dump

    def record(*args, **kwargs):
        calls.append(asyncio.events._get_running_loop())
        return dump(*args, **kwargs)

    monkeypatch.setattr(yaml, "safe_dump", record)
    api = BoltAPI(openapi_config=OpenAPIConfig(title="Cached", version="1"))
    api._register_openapi_routes()
    with TestClient(api) as client:
        document = client.get("/docs/openapi.json").json()
        for path in ("/docs/openapi.yaml", "/docs/openapi.yml", "/docs/openapi.yaml"):
            assert yaml.safe_load(client.get(path).text) == document
    assert calls == [None]


def test_custom_render_cannot_change_a_cached_document():
    class Custom(SwaggerRenderPlugin):
        def render(self, openapi_schema, schema_url):
            openapi_schema["info"]["title"] = "Private"
            return super().render(openapi_schema, schema_url)

    api = BoltAPI(openapi_config=OpenAPIConfig(title="Public", version="1", render_plugins=[Custom()]))
    api._register_openapi_routes()
    with TestClient(api) as client:
        assert "Private" in client.get("/docs").text
        assert client.get("/docs/openapi.json").json()["info"]["title"] == "Public"


def test_custom_render_cannot_edit_mutable_examples_in_place():
    class Item(msgspec.Struct):
        label: str

    class Custom(SwaggerRenderPlugin):
        def render(self, openapi_schema, schema_url):
            example = openapi_schema["components"]["schemas"]["Demo"]["example"]
            example["data"][:] = b"private"
            example["item"].label = "private"
            return super().render(openapi_schema, schema_url)

    example = {"data": bytearray(b"public"), "item": Item("public")}
    config = OpenAPIConfig(
        title="Demo",
        version="1",
        render_plugins=[Custom()],
        components=Components(schemas={"Demo": Schema(example=example)}),
    )
    api = BoltAPI(openapi_config=config)
    api._register_openapi_routes()
    with TestClient(api) as client:
        assert "private" in client.get("/docs").text
        document = client.get("/docs/openapi.json").json()
    assert document["components"]["schemas"]["Demo"]["example"] == {
        "data": "cHVibGlj",
        "item": {"label": "public"},
    }
