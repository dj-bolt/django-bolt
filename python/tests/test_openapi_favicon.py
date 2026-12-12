"""Tests for the favicon in generated OpenAPI docs."""

from unittest.mock import patch

import pytest
from django.test import override_settings

from django_bolt import BoltAPI
from django_bolt.openapi import (
    OpenAPIConfig,
    RapidocRenderPlugin,
    RedocRenderPlugin,
    ScalarRenderPlugin,
    StoplightRenderPlugin,
    SwaggerRenderPlugin,
)
from django_bolt.testing import TestClient

SCHEMA = {"openapi": "3.1.0", "info": {"title": "Test API"}, "paths": {}}


def _render(plugin):
    return plugin.render(SCHEMA, "/docs/openapi.json")


def test_docs_use_bolt_favicon_when_setting_is_missing():
    html = _render(SwaggerRenderPlugin())

    assert "FarhanAliRaza/django-bolt" in html


def test_docs_use_absolute_favicon_url():
    plugin = SwaggerRenderPlugin()

    with override_settings(OPENAPI_FAVICON="https://cdn.example.com/favicon.svg?v=1&x=2"):
        html = _render(plugin)

    assert '<link rel="icon" type="image/svg+xml" href="https://cdn.example.com/favicon.svg?v=1&amp;x=2">' in html


def test_docs_use_root_relative_favicon_url():
    with override_settings(OPENAPI_FAVICON="/brand/favicon.ico"):
        html = _render(SwaggerRenderPlugin())

    assert '<link rel="icon" type="image/x-icon" href="/brand/favicon.ico">' in html


def test_reused_plugin_picks_up_a_changed_favicon_url():
    plugin = SwaggerRenderPlugin()

    with override_settings(OPENAPI_FAVICON="/first.svg"):
        assert 'href="/first.svg"' in _render(plugin)
    with override_settings(OPENAPI_FAVICON="/second.svg"):
        assert 'href="/second.svg"' in _render(plugin)


def test_docs_resolve_static_favicon_name():
    with override_settings(
        OPENAPI_FAVICON="branding/favicon.png",
        STATIC_URL="/assets/",
    ):
        html = _render(SwaggerRenderPlugin())

    assert '<link rel="icon" type="image/png" href="/assets/branding/favicon.png">' in html


@override_settings(OPENAPI_FAVICON="branding/favicon.svg")
def test_storage_favicon_url_is_refreshed_on_each_render():
    plugin = SwaggerRenderPlugin()
    first = "https://cdn.example.com/favicon.svg?signature=first"
    second = "https://cdn.example.com/favicon.svg?signature=second"

    with patch("django_bolt.openapi.plugins.staticfiles_storage") as storage:
        storage.url.side_effect = [first, second]
        assert f'href="{first}"' in _render(plugin)
        assert f'href="{second}"' in _render(plugin)


def test_docs_route_uses_favicon_setting():
    api = BoltAPI(
        openapi_config=OpenAPIConfig(
            title="Favicon API",
            version="1",
            render_plugins=[SwaggerRenderPlugin()],
        )
    )
    api._register_openapi_routes()

    with (
        override_settings(OPENAPI_FAVICON="/brand/favicon.svg"),
        TestClient(api) as client,
    ):
        response = client.get("/docs")

    assert response.status_code == 200
    assert '<link rel="icon" type="image/svg+xml" href="/brand/favicon.svg">' in response.text


@pytest.mark.parametrize(
    "plugin_class",
    [
        SwaggerRenderPlugin,
        RedocRenderPlugin,
        ScalarRenderPlugin,
        RapidocRenderPlugin,
        StoplightRenderPlugin,
    ],
)
def test_favicon_setting_applies_to_every_html_plugin(plugin_class):
    with override_settings(OPENAPI_FAVICON="branding/favicon.svg"):
        html = _render(plugin_class())

    assert '<link rel="icon" type="image/svg+xml" href="/static/branding/favicon.svg">' in html


def test_explicit_favicon_override_wins():
    override = "<link rel='icon' href='/manual.ico'>"
    plugin = SwaggerRenderPlugin(favicon=override)

    with override_settings(OPENAPI_FAVICON="branding/favicon.svg"):
        html = _render(plugin)

    assert override in html
    assert "branding/favicon.svg" not in html


def test_unknown_favicon_extension_has_no_type_attribute():
    with override_settings(OPENAPI_FAVICON="https://example.com/icon"):
        html = _render(SwaggerRenderPlugin())

    assert '<link rel="icon" href="https://example.com/icon">' in html


def test_invalid_favicon_setting_raises_type_error():
    with (
        override_settings(OPENAPI_FAVICON=123),
        pytest.raises(TypeError, match="OPENAPI_FAVICON must be a string"),
    ):
        _render(SwaggerRenderPlugin())
