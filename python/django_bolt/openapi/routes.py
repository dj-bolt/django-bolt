"""
OpenAPI route registration for BoltAPI.

This module handles the registration of OpenAPI documentation routes
(JSON, YAML, and UI plugins) separately from the main BoltAPI class.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from django.core.exceptions import ImproperlyConfigured
from django.urls import get_script_prefix

from django_bolt.concurrency import sync_to_thread
from django_bolt.openapi.config import DefaultServers
from django_bolt.openapi.diagnostics import _json_safe_copy, assert_json_safe
from django_bolt.openapi.plugins import (
    JsonRenderPlugin,
    RapidocRenderPlugin,
    RedocRenderPlugin,
    ScalarRenderPlugin,
    StoplightRenderPlugin,
    SwaggerRenderPlugin,
    YamlRenderPlugin,
    _RenderedSchema,
)
from django_bolt.openapi.schema_generator import SchemaGenerator
from django_bolt.responses import HTML, JSON, PlainText, Response

if TYPE_CHECKING:
    from django_bolt.api import BoltAPI


class OpenAPIRouteRegistrar:
    """Handles registration of OpenAPI documentation routes."""

    def __init__(self, api: BoltAPI, *, middleware: list[Any] | None = None):
        """Initialize the registrar with a BoltAPI instance.

        Args:
            api: The BoltAPI instance to register routes on
        """
        self.api = api
        self._prefixed: tuple[dict[str, Any], str, _RenderedSchema] | None = None
        self._middleware = middleware
        # The handler of each docs path. A later handler replaces an earlier one
        # with the same path, so each path registers one time.
        self._handlers: dict[str, Callable] = {}

    def _add(self, path: str, handler: Callable) -> None:
        """Set the handler of a docs path."""
        # Two paths that differ only in the trailing slash are one route, unless
        # the API keeps the slash.
        key = path if self.api.trailing_slash == "keep" else path.rstrip("/") or "/"
        self._handlers[key] = handler

    def register_routes(self) -> None:
        """Register OpenAPI documentation routes.

        This registers:
        - /docs/openapi.json - JSON schema endpoint
        - /docs/openapi.yaml - YAML schema endpoint
        - /docs/openapi.yml - YAML schema endpoint (alternative)
        - UI plugin routes (e.g., /docs/swagger, /docs/redoc)
        - Root redirect to default UI
        """
        if not self.api._openapi_config or self.api._openapi_routes_registered:
            return

        # Check if docs are enabled
        if not self.api._openapi_config.enabled:
            return

        # Get guards and auth from config for protecting doc routes
        guards = self.api._openapi_config.guards
        auth = self.api._openapi_config.auth

        # Docs are at absolute paths (e.g., /docs/*) regardless of API prefix,
        # so each docs route registers with _skip_prefix=True.
        route_prefix = self.api._openapi_config.path
        # The docs pages fetch the schema from a fixed URL. A prefix with a path
        # parameter, such as path("<org>/", api.urls), has no fixed URL.
        if "{" in route_prefix:
            raise ImproperlyConfigured(
                f"The docs of this API would be at {route_prefix!r}, under a URLconf prefix with a path "
                "parameter. Disable them with OpenAPIConfig(enabled=False), or mount the API under a prefix "
                "without a parameter."
            )

        self._add(f"{route_prefix}/openapi.json", self._make_handler(JsonRenderPlugin(), ""))
        yaml_handler = self._make_handler(YamlRenderPlugin(), "")
        self._add(f"{route_prefix}/openapi.yaml", yaml_handler)
        self._add(f"{route_prefix}/openapi.yml", yaml_handler)

        # Register UI plugin routes
        self._register_ui_plugins(route_prefix)

        # Add root redirect to default plugin
        self._register_root_redirect(route_prefix)

        for path, handler in self._handlers.items():
            self.api._route_decorator(
                "GET",
                path,
                guards=guards,
                auth=auth,
                _skip_prefix=True,
                _router_middleware=self._middleware,
            )(handler)

        self.api._openapi_routes_registered = True

    def _get_schema(self) -> _RenderedSchema:
        """Return a snapshot, even if another TestClient clears the cache.

        This call can walk a large Django URLconf, so a request handler uses
        ``_get_schema_async`` instead, which moves it off the event loop.
        """
        schema = self.api._openapi_schema
        if schema is not None:
            return schema
        # One generation at a time: a concurrent request waits for the first
        # one instead of walking the URLconf again.
        with self.api._openapi_schema_lock:
            schema = self.api._openapi_schema
            if schema is None:
                generator = SchemaGenerator(self.api, self.api._openapi_config)
                openapi = generator.generate()
                schema = _RenderedSchema(_json_safe_copy(openapi.to_schema()))
                assert_json_safe(schema)
                self.api._openapi_schema = schema
        return schema

    async def _get_schema_async(self) -> _RenderedSchema:
        """Return the schema without blocking the event loop on its generation."""
        schema = self.api._openapi_schema
        if schema is not None:
            return schema
        return await sync_to_thread(self._get_schema)

    async def _served_schema(self) -> _RenderedSchema:
        """The schema for a docs request.

        Under ``FORCE_SCRIPT_NAME``, the API is behind the script name. The
        default server ``/`` is the root of the host, so the script name
        replaces it. A server list that the user sets stays.
        """
        schema = await self._get_schema_async()
        if isinstance(self.api._openapi_config.servers, DefaultServers):
            script_name = get_script_prefix().rstrip("/")
            if script_name and schema.get("servers") == [{"url": "/"}]:
                cached = self._prefixed
                if cached is not None and cached[0] is schema and cached[1] == script_name:
                    return cached[2]
                served = _RenderedSchema({**schema, "servers": [{"url": script_name}]})
                self._prefixed = (schema, script_name, served)
                return served
        return schema

    def _schema_url(self, schema_url: str) -> str:
        """The URL from which a docs page loads the schema: the script name, then ``schema_url``."""
        return get_script_prefix().rstrip("/") + schema_url

    def _register_ui_plugins(self, route_prefix: str) -> None:
        """Register UI plugin routes (Swagger UI, ReDoc, etc.)."""
        # Schema URL is always the full path (for the UI to fetch)
        schema_url = f"{self.api._openapi_config.path}/openapi.json"

        for plugin in self.api._openapi_config.render_plugins:
            for plugin_path in plugin.paths:
                full_path = f"{route_prefix}{plugin_path}"

                self._add(full_path, self._make_handler(plugin, schema_url))

    def _register_root_redirect(self, route_prefix: str) -> None:
        """Serve the default UI directly to avoid a redirect loop."""
        plugin = self.api._openapi_config.default_plugin
        if plugin:
            schema_url = f"{self.api._openapi_config.path}/openapi.json"
            self._add(route_prefix, self._make_handler(plugin, schema_url))

    def _make_handler(self, plugin, schema_url: str) -> Callable:
        """Only the built-in renderers can read the shared schema directly."""
        if type(plugin) is JsonRenderPlugin:

            async def openapi_json_handler(request):
                try:
                    schema = await self._served_schema()
                    return Response(schema.json_bytes, media_type=plugin.media_type)
                except Exception as e:
                    raise Exception(f"Failed to generate OpenAPI JSON schema: {type(e).__name__}: {str(e)}") from e

            return openapi_json_handler

        if type(plugin) is YamlRenderPlugin:

            async def openapi_yaml_handler(request):
                schema = await self._served_schema()
                data = schema.yaml_bytes
                if data is None:
                    data = await sync_to_thread(schema.render_yaml, plugin)
                return Response(data, media_type=plugin.media_type)

            return openapi_yaml_handler

        builtin = type(plugin) in (
            SwaggerRenderPlugin,
            RedocRenderPlugin,
            ScalarRenderPlugin,
            RapidocRenderPlugin,
            StoplightRenderPlugin,
        )
        response_class = (
            JSON
            if isinstance(plugin, JsonRenderPlugin)
            else PlainText
            if isinstance(plugin, YamlRenderPlugin)
            else HTML
        )

        async def ui_handler(request):
            try:
                schema = await self._served_schema()
                rendered = plugin.render(schema if builtin else _json_safe_copy(schema), self._schema_url(schema_url))
                return response_class(rendered, headers={"content-type": plugin.media_type})
            except Exception as e:
                raise Exception(
                    f"Failed to render OpenAPI UI plugin {plugin.__class__.__name__}: {type(e).__name__}: {str(e)}"
                ) from e

        return ui_handler
