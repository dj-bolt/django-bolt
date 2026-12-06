"""
OpenAPI route registration for BoltAPI.

This module handles the registration of OpenAPI documentation routes
(JSON, YAML, and UI plugins) separately from the main BoltAPI class.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from django.core.exceptions import ImproperlyConfigured
from django.urls import get_script_prefix

from django_bolt import _json
from django_bolt.openapi.config import DefaultServers
from django_bolt.openapi.plugins import JsonRenderPlugin, YamlRenderPlugin
from django_bolt.openapi.schema_generator import SchemaGenerator
from django_bolt.responses import HTML, JSON, PlainText

if TYPE_CHECKING:
    from django_bolt.api import BoltAPI

logger = logging.getLogger("django_bolt.openapi")

_DROPPED = object()
_HTTP_METHODS = frozenset({"get", "put", "post", "delete", "options", "head", "patch", "trace", "query"})


def _without_unencodable(node: Any, path: tuple[Any, ...], dropped: list[tuple[tuple[Any, ...], Any]]) -> Any:
    """Return a copy of ``node`` without the values that JSON cannot encode.

    Each dropped value goes into ``dropped`` with its path in the schema.
    The copy keeps a default of the user unchanged: the handler still gets it.
    """
    if isinstance(node, dict):
        result = {}
        for key, value in node.items():
            kept = _without_unencodable(value, (*path, key), dropped)
            if kept is not _DROPPED:
                result[key] = kept
        return result
    if isinstance(node, list):
        items = [_without_unencodable(value, (*path, index), dropped) for index, value in enumerate(node)]
        return [item for item in items if item is not _DROPPED]
    if node is None or isinstance(node, (str, int, float)):
        return node
    try:
        _json.encode(node)
    except TypeError:
        dropped.append((path, node))
        return _DROPPED
    return node


def _describe_dropped(schema: dict[str, Any], path: tuple[Any, ...]) -> str:
    """Name a dropped value: its keyword, then the parameter or the field that holds it."""
    keyword = next((key for key in reversed(path) if key in ("default", "example", "examples")), "value")
    owner = ""
    node: Any = schema
    for index, key in enumerate(path[:-1]):
        node = node[key]
        if key == "properties":
            owner = f" of the field {path[index + 1]!r}"
        elif isinstance(node, dict) and "name" in node and "in" in node:
            owner = f" of the {node['in']} parameter {node['name']!r}"
    pointer = "/".join(str(key).replace("~", "~0").replace("/", "~1") for key in path)
    return f"the {keyword}{owner} at #/{pointer}"


class OpenAPIRouteRegistrar:
    """Handles registration of OpenAPI documentation routes."""

    def __init__(self, api: BoltAPI, *, middleware: list[Any] | None = None):
        """Initialize the registrar with a BoltAPI instance.

        Args:
            api: The BoltAPI instance to register routes on
        """
        self.api = api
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

        # Always register JSON endpoint
        json_plugin = JsonRenderPlugin()

        async def openapi_json_handler(request):
            """Serve OpenAPI schema as JSON."""
            try:
                schema = self._served_schema()
                rendered = json_plugin.render(schema, "")
                return JSON(rendered, status_code=200, headers={"content-type": json_plugin.media_type})
            except Exception as e:
                raise Exception(f"Failed to generate OpenAPI JSON schema: {type(e).__name__}: {str(e)}") from e

        self._add(f"{route_prefix}/openapi.json", openapi_json_handler)

        # Always register YAML endpoints
        yaml_plugin = YamlRenderPlugin()

        async def openapi_yaml_handler(request):
            """Serve OpenAPI schema as YAML."""
            schema = self._served_schema()
            rendered = yaml_plugin.render(schema, "")
            return PlainText(rendered, status_code=200, headers={"content-type": yaml_plugin.media_type})

        self._add(f"{route_prefix}/openapi.yaml", openapi_yaml_handler)

        async def openapi_yml_handler(request):
            """Serve OpenAPI schema as YAML (alternative extension)."""
            schema = self._served_schema()
            rendered = yaml_plugin.render(schema, "")
            return PlainText(rendered, status_code=200, headers={"content-type": yaml_plugin.media_type})

        self._add(f"{route_prefix}/openapi.yml", openapi_yml_handler)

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

    def _get_schema(self) -> dict[str, Any]:
        """Get or generate OpenAPI schema.

        Returns:
            OpenAPI schema as dictionary
        """
        if self.api._openapi_schema is None:
            generator = SchemaGenerator(self.api, self.api._openapi_config)
            openapi = generator.generate()
            self.api._openapi_schema = self._encodable_schema(openapi.to_schema())

        return self.api._openapi_schema

    def _encodable_schema(self, schema: dict[str, Any]) -> dict[str, Any]:
        """Return a schema that JSON can encode.

        A default or an example can be a value that JSON cannot encode. The docs
        pages then leave the value out, and a warning names its route and handler.
        """
        try:
            _json.encode(schema)
        except TypeError:
            dropped: list[tuple[tuple[Any, ...], Any]] = []
            cleaned = _without_unencodable(schema, (), dropped)
            # A different cause, such as a dict key that JSON cannot encode, stays an error.
            _json.encode(cleaned)
        else:
            return schema

        handlers = {(path, method.lower()): handler for method, path, _, handler in self.api._routes}
        for path, value in dropped:
            route = ""
            if len(path) > 2 and path[0] == "paths" and path[2] in _HTTP_METHODS:
                route = f"{path[2].upper()} {path[1]}: "
                handler = handlers.get((path[1], path[2]))
                if handler is not None:
                    code = getattr(handler, "__code__", None)
                    name = getattr(handler, "__qualname__", repr(handler))
                    where = f" ({code.co_filename}:{code.co_firstlineno})" if code is not None else ""
                    route = f"{route}handler {name}{where}: "
            logger.warning(
                "%sthe OpenAPI schema leaves out %s. JSON cannot encode a value of the type %s.",
                route,
                _describe_dropped(schema, path),
                type(value).__qualname__,
            )
        return cleaned

    def _served_schema(self) -> dict[str, Any]:
        """The schema for a docs request.

        Under ``FORCE_SCRIPT_NAME``, the API is behind the script name. The
        default server ``/`` is the root of the host, so the script name
        replaces it. A server list that the user sets stays.
        """
        schema = self._get_schema()
        if isinstance(self.api._openapi_config.servers, DefaultServers):
            script_name = get_script_prefix().rstrip("/")
            if script_name and schema.get("servers") == [{"url": "/"}]:
                return {**schema, "servers": [{"url": script_name}]}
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

                # Create closure to capture plugin reference
                def make_handler(p):
                    response_class = (
                        JSON
                        if isinstance(p, JsonRenderPlugin)
                        else PlainText
                        if isinstance(p, YamlRenderPlugin)
                        else HTML
                    )

                    async def ui_handler(request):
                        """Serve OpenAPI UI."""
                        try:
                            schema = self._served_schema()
                            rendered = p.render(schema, self._schema_url(schema_url))
                            return response_class(rendered, status_code=200, headers={"content-type": p.media_type})
                        except Exception as e:
                            raise Exception(
                                f"Failed to render OpenAPI UI plugin {p.__class__.__name__}: "
                                f"{type(e).__name__}: {str(e)}"
                            ) from e

                    return ui_handler

                handler = make_handler(plugin)
                self._add(full_path, handler)

    def _register_root_redirect(self, route_prefix: str) -> None:
        """Register root path to serve default UI directly.

        Serves the default UI at the root path instead of redirecting.
        This avoids redirect loops caused by NormalizePath::trim() middleware
        which strips trailing slashes (e.g., /docs/ -> /docs).
        """
        if self.api._openapi_config.default_plugin:
            # Schema URL is always the full path (for the UI to fetch)
            schema_url = f"{self.api._openapi_config.path}/openapi.json"
            plugin = self.api._openapi_config.default_plugin

            # Capture plugin in closure
            def make_root_handler(p, url):
                response_class = (
                    JSON if isinstance(p, JsonRenderPlugin) else PlainText if isinstance(p, YamlRenderPlugin) else HTML
                )

                async def openapi_root_handler(request):
                    """Serve default OpenAPI UI at root path."""
                    try:
                        schema = self._served_schema()
                        rendered = p.render(schema, self._schema_url(url))
                        return response_class(rendered, status_code=200, headers={"content-type": p.media_type})
                    except Exception as e:
                        raise Exception(f"Failed to render OpenAPI UI: {type(e).__name__}: {str(e)}") from e

                return openapi_root_handler

            handler = make_root_handler(plugin, schema_url)
            self._add(route_prefix, handler)
