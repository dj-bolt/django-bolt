"""Tests for the favicon of the OpenAPI docs pages."""

from __future__ import annotations

import pytest
from django.test import override_settings

from django_bolt import BoltAPI
from django_bolt.openapi import OpenAPIConfig, RedocRenderPlugin, SwaggerRenderPlugin
from django_bolt.testing import TestClient

DOCS_PAGES = ["/docs", "/docs/redoc", "/docs/scalar", "/docs/rapidoc", "/docs/stoplight"]
BOLT_FAVICON = "FarhanAliRaza/django-bolt@master/docs/favicon.png"


def _docs_api(**config) -> BoltAPI:
    return BoltAPI(openapi_config=OpenAPIConfig(title="Favicon API", version="1", **config))


def _get(api: BoltAPI, url: str) -> str:
    with TestClient(api) as client:
        response = client.get(url)
    assert response.status_code == 200
    return response.text


@pytest.mark.parametrize("url", DOCS_PAGES)
def test_docs_page_has_the_bolt_favicon_by_default(url):
    html = _get(_docs_api(), url)

    assert BOLT_FAVICON in html
    assert html.count('rel="icon"') + html.count("rel='icon'") == 1


@pytest.mark.parametrize("url", DOCS_PAGES)
def test_each_docs_page_has_the_favicon_of_the_config(url):
    html = _get(_docs_api(favicon="/brand/favicon.svg"), url)

    assert '<link rel="icon" href="/brand/favicon.svg">' in html
    assert BOLT_FAVICON not in html


@pytest.mark.parametrize(
    "favicon",
    ["https://cdn.example.com/favicon.svg", "http://example.com/favicon.ico", "//cdn.example.com/favicon.png"],
)
def test_favicon_url_stays_as_it_is(favicon):
    with override_settings(STATIC_URL="/assets/"):
        html = _get(_docs_api(favicon=favicon), "/docs")

    assert f'<link rel="icon" href="{favicon}">' in html


def test_other_favicon_value_is_a_static_file_name():
    with override_settings(STATIC_URL="/assets/"):
        html = _get(_docs_api(favicon="branding/favicon.png"), "/docs")

    assert '<link rel="icon" href="/assets/branding/favicon.png">' in html


def test_static_file_name_follows_a_static_url_on_another_host():
    with override_settings(STATIC_URL="https://cdn.example.com/s/"):
        html = _get(_docs_api(favicon="branding/favicon.png"), "/docs")

    assert '<link rel="icon" href="https://cdn.example.com/s/branding/favicon.png">' in html


def test_favicon_value_cannot_add_html_to_the_page():
    html = _get(_docs_api(favicon="""/x"'><script>alert(1)</script>&v=1"""), "/docs")

    assert '<link rel="icon" href="/x&quot;&#x27;&gt;&lt;script&gt;alert(1)&lt;/script&gt;&amp;v=1">' in html
    assert "<script>alert(1)</script>" not in html


def test_plugin_with_its_own_favicon_keeps_it():
    own = "<link rel='icon' href='/manual.ico'>"
    api = _docs_api(
        favicon="/brand/favicon.svg",
        render_plugins=[SwaggerRenderPlugin(path="/", favicon=own), RedocRenderPlugin()],
    )

    swagger = _get(api, "/docs")
    redoc = _get(api, "/docs/redoc")

    assert own in swagger
    assert "/brand/favicon.svg" not in swagger
    assert '<link rel="icon" href="/brand/favicon.svg">' in redoc


def test_two_apis_have_their_own_favicons():
    first = _get(_docs_api(favicon="/first.ico"), "/docs")
    second = _get(_docs_api(favicon="/second.ico"), "/docs")

    assert '<link rel="icon" href="/first.ico">' in first
    assert '<link rel="icon" href="/second.ico">' in second


def test_empty_favicon_gives_the_bolt_favicon():
    assert BOLT_FAVICON in _get(_docs_api(favicon=""), "/docs")


def test_favicon_that_is_not_a_string_stops_the_config():
    with pytest.raises(TypeError, match="OpenAPIConfig.favicon must be a str, got int 123"):
        _docs_api(favicon=123)


def test_static_file_without_manifest_entry_stops_startup(tmp_path):
    """Bolt builds the favicon URL at startup. A request does not find the error."""
    manifest_storage = {"BACKEND": "django.contrib.staticfiles.storage.ManifestStaticFilesStorage"}
    api = _docs_api(favicon="branding/missing.svg")

    with (
        override_settings(DEBUG=False, STATIC_ROOT=str(tmp_path), STORAGES={"staticfiles": manifest_storage}),
        pytest.raises(ValueError, match="Missing staticfiles manifest entry for 'branding/missing.svg'"),
    ):
        api._register_openapi_routes()


def test_static_file_name_gets_the_hashed_name_of_the_manifest(tmp_path):
    (tmp_path / "staticfiles.json").write_text(
        '{"version": "1.1", "hash": "", "paths": {"branding/favicon.svg": "branding/favicon.0a1b2c3d4e5f.svg"}}'
    )
    manifest_storage = {"BACKEND": "django.contrib.staticfiles.storage.ManifestStaticFilesStorage"}

    with override_settings(DEBUG=False, STATIC_ROOT=str(tmp_path), STORAGES={"staticfiles": manifest_storage}):
        html = _get(_docs_api(favicon="branding/favicon.svg"), "/docs")

    assert '<link rel="icon" href="/static/branding/favicon.0a1b2c3d4e5f.svg">' in html
