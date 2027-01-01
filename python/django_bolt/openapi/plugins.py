from __future__ import annotations

from abc import ABC, abstractmethod
from functools import cached_property, lru_cache
from html import escape
from threading import Lock
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from django.conf import settings
from django.contrib.staticfiles.storage import staticfiles_storage

from .. import _json
from .diagnostics import _SafeSchemaDict, encode_schema

if TYPE_CHECKING:
    pass

# Import yaml at module level with try/except for optional dependency
try:
    import yaml
except ImportError:
    yaml = None  # type: ignore

__all__ = (
    "OpenAPIRenderPlugin",
    "JsonRenderPlugin",
    "YamlRenderPlugin",
    "SwaggerRenderPlugin",
    "RedocRenderPlugin",
    "ScalarRenderPlugin",
    "RapidocRenderPlugin",
    "StoplightRenderPlugin",
)

_favicon_url = (
    "https://cdn.jsdelivr.net/gh/FarhanAliRaza/django-bolt@f753a90ad11fc930dedd926bc666226eb2902fe8/docs/favicon.png"
)
_default_favicon = f"<link rel='icon' type='image/png' href='{_favicon_url}'>"
_favicon_setting = "OPENAPI_FAVICON"
_favicon_media_types = {
    "ico": "image/x-icon",
    "jpeg": "image/jpeg",
    "jpg": "image/jpeg",
    "png": "image/png",
    "svg": "image/svg+xml",
    "webp": "image/webp",
}
_default_style = "<style>body { margin: 0; padding: 0 }</style>"


# Match the complete URL. A custom file or another version has different bytes.
# Verify each CDN file against its npm archive or Git commit before an update.
_ASSET_INTEGRITY = {
    "https://cdn.jsdelivr.net/gh/litestar-org/branding@1e0399890cc1370a610af02d196b5f643a7d523e/assets/openapi/scalar.css": "sha384-/O/iW3+WmnUKQT792WKb+Hi9lyyKIukp5AwNVcj6K/P62rB1JVZpNJ/MTqqDOtfk",
    "https://cdn.jsdelivr.net/npm/@scalar/api-reference@1.89.0": "sha384-xe2T/vWpnA8/GyHv6E94/qAF/Ajwj9UzVI2Q5fRon0voFzu5RRIIc+3+XDsFp5zB",
    "https://cdn.jsdelivr.net/npm/redoc@2.5.3/bundles/redoc.standalone.js": "sha384-xiEssMQFSpSfLbzRZCGfxxIM5QDb2DTrU6vyoZdp2sV1L6pmOMy6MpTtUoLbpC96",
    "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.32.9/swagger-ui-bundle.js": "sha384-7FpIrfnye9wip2SqkAsMf4AwNYHk26Vh4hFxfZsWK6dr1Zr2Ig5fk25hy9lNlGHq",
    "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.32.9/swagger-ui-standalone-preset.js": "sha384-sm24U+dUFhSIgEfhSy6d7F66jTzh7YHwjwcdFANJ87OCxOWdQPERHk3xR2MtzMLa",
    "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.32.9/swagger-ui.css": "sha384-9Q2fpS+xeS4ffJy6CagnwoUl+4ldAYhOs9pgZuEKxypVModhmZFzeMlvVsAjf7uT",
    "https://unpkg.com/@stoplight/elements@7.7.18/styles.min.css": "sha384-1lLf7J28IOR7k5RlItk6Y+G3hDgVB3y4RCgWNq6ZSwjYfvJXPtZAdW0uklsAZbGW",
    "https://unpkg.com/@stoplight/elements@7.7.18/web-components.min.js": "sha384-jwkEvYXoC9AfmUQ2FBNtkXpWwWIM+AhgQf1BIeuk1NUsN0Hb5XsPS4/8cOCIMtYX",
    "https://unpkg.com/rapidoc@9.3.4/dist/rapidoc-min.js": "sha384-MDSxszbIJtK/9YakZ3tvi2bK6LaaHnB8+Hd2/fCfih0tLa+Mqlv6HO0bZdrICjjG",
}


def _integrity(url: str) -> str:
    digest = _ASSET_INTEGRITY.get(url)
    return f' crossorigin integrity="{digest}"' if digest else ""


def _script(url: str) -> str:
    attributes = _integrity(url) or " crossorigin"
    return f'<script src="{escape(url)}"{attributes}></script>'


def _favicon_link(url: str) -> str:
    """Build an escaped icon link for a favicon URL."""
    filename = urlparse(url).path.rsplit("/", 1)[-1]
    _, dot, extension = filename.rpartition(".")
    media_type = _favicon_media_types.get(extension.lower()) if dot else None
    type_attribute = f' type="{media_type}"' if media_type else ""
    return f'<link rel="icon"{type_attribute} href="{escape(url, quote=True)}">'


@lru_cache(maxsize=1)
def _direct_favicon_link(configured: str) -> str | None:
    """Cache the link for a direct URL. Storage URLs can expire."""
    if configured.startswith(("/", "http://", "https://")):
        return _favicon_link(configured)
    return None


def _resolve_favicon_html(override: str | None) -> str:
    """Resolve the icon link from an override, settings, or the fallback."""
    if override is not None:
        return override

    configured = getattr(settings, _favicon_setting, None)
    if configured is None:
        return _default_favicon
    if not isinstance(configured, str):
        raise TypeError(f"{_favicon_setting} must be a string")
    if not configured:
        return _default_favicon

    return _direct_favicon_link(configured) or _favicon_link(staticfiles_storage.url(configured))


class OpenAPIRenderPlugin(ABC):
    """Base class for OpenAPI UI render plugins."""

    def __init__(
        self,
        *,
        path: str | list[str],
        media_type: str = "text/html; charset=utf-8",
        favicon: str | None = None,
        style: str = _default_style,
    ) -> None:
        """Initialize the OpenAPI UI render plugin.

        Args:
            path: Path(s) to serve the UI at (relative to openapi_config.path).
                Each path gets a leading slash and loses its trailing slash,
                as openapi_config.path does. Thus "swagger" is "/swagger".
            media_type: Media type for the response.
            favicon: HTML <link> tag for the favicon. When None, Bolt reads
                ``OPENAPI_FAVICON`` and uses its logo as fallback.
            style: Base styling of the html body.
        """
        paths = [path] if isinstance(path, str) else path
        self.paths = ["/" + item.strip("/") for item in paths]
        self.media_type = media_type
        self._favicon_override = favicon
        self.style = style

    @property
    def favicon(self) -> str:
        """Resolve the icon on each render because storage URLs can expire."""
        return _resolve_favicon_html(self._favicon_override)

    @favicon.setter
    def favicon(self, value: str | None) -> None:
        """Set an explicit icon link or use the project setting with None."""
        self._favicon_override = value

    @staticmethod
    def render_json(openapi_schema: dict[str, Any]) -> str:
        """Render the OpenAPI schema as JSON string.

        Args:
            openapi_schema: The OpenAPI schema as a dictionary.

        Returns:
            The rendered JSON as string.
        """
        return encode_schema(openapi_schema).decode("utf-8")

    @staticmethod
    def render_script_json(value: Any) -> str:
        """Render a value as JSON for a ``<script>`` element of an HTML page.

        The JSON has no ``<``, ``>`` or ``&``. Thus a text such as ``</script>``
        in a description does not end the script. JavaScript reads the escapes
        back to the same text.

        Args:
            value: The value to encode.

        Returns:
            The JSON as string.
        """
        if isinstance(value, _RenderedSchema):
            return value.script_json
        return _script_json(_json.encode(value))

    @abstractmethod
    def render(self, openapi_schema: dict[str, Any], schema_url: str) -> str | dict[str, Any]:
        """Render the OpenAPI UI.

        Args:
            openapi_schema: The OpenAPI schema as a dictionary.
            schema_url: URL to the OpenAPI JSON schema.

        Returns:
            The rendered text or schema dictionary.
        """
        raise NotImplementedError

    def has_path(self, path: str) -> bool:
        """Check if the plugin serves a specific path.

        Args:
            path: The path to check.

        Returns:
            True if the plugin has the path, False otherwise.
        """
        return path in self.paths


class JsonRenderPlugin(OpenAPIRenderPlugin):
    """Render the OpenAPI schema as JSON."""

    def __init__(
        self,
        *,
        path: str | list[str] = "/openapi.json",
        media_type: str = "application/vnd.oai.openapi+json",
        **kwargs: Any,
    ) -> None:
        super().__init__(path=path, media_type=media_type, **kwargs)

    def render(self, openapi_schema: dict[str, Any], schema_url: str) -> dict[str, Any]:
        """Render OpenAPI schema as dict.

        Returns the schema dict directly so django-bolt's serialization
        layer can handle it with proper JSON encoding.
        """
        return openapi_schema


class YamlRenderPlugin(OpenAPIRenderPlugin):
    """Render the OpenAPI schema as YAML."""

    def __init__(
        self,
        *,
        path: str | list[str] = None,
        media_type: str = "text/yaml; charset=utf-8",
        **kwargs: Any,
    ) -> None:
        if path is None:
            path = ["/openapi.yaml", "/openapi.yml"]
        super().__init__(path=path, media_type=media_type, **kwargs)

    def render(self, openapi_schema: dict[str, Any], schema_url: str) -> str:
        """Render OpenAPI schema as YAML."""
        if yaml is not None:
            # Match JSON rendering for types supported by msgspec but not PyYAML.
            encoded = (
                openapi_schema.json_bytes
                if isinstance(openapi_schema, _RenderedSchema)
                else encode_schema(openapi_schema)
            )
            json_schema = _json.decode(encoded)
            return yaml.safe_dump(json_schema, default_flow_style=False)
        else:
            # Fallback to JSON if PyYAML not installed
            return "# PyYAML not installed. Install with: pip install pyyaml\n" + self.render_json(openapi_schema)


class SwaggerRenderPlugin(OpenAPIRenderPlugin):
    """Render the OpenAPI schema using Swagger UI."""

    def __init__(
        self,
        *,
        # Swagger UI versions before 5.32.0 reject OpenAPI 3.2 documents.
        # Bolt emits 3.2.0 when an API contains the QUERY HTTP method.
        version: str = "5.32.9",
        js_url: str | None = None,
        css_url: str | None = None,
        standalone_preset_js_url: str | None = None,
        path: str | list[str] = "/swagger",
        **kwargs: Any,
    ) -> None:
        """Initialize Swagger UI plugin.

        Args:
            version: Swagger UI version to download from CDN.
            js_url: Custom JS bundle URL (overrides version).
            css_url: Custom CSS bundle URL (overrides version).
            standalone_preset_js_url: Custom preset JS URL (overrides version).
            path: Path(s) to serve Swagger UI at.
            **kwargs: Additional arguments to pass to base class.
        """
        self.js_url = js_url or f"https://cdn.jsdelivr.net/npm/swagger-ui-dist@{version}/swagger-ui-bundle.js"
        self.css_url = css_url or f"https://cdn.jsdelivr.net/npm/swagger-ui-dist@{version}/swagger-ui.css"
        self.standalone_preset_js_url = (
            standalone_preset_js_url
            or f"https://cdn.jsdelivr.net/npm/swagger-ui-dist@{version}/swagger-ui-standalone-preset.js"
        )
        super().__init__(path=path, **kwargs)

    def render(self, openapi_schema: dict[str, Any], schema_url: str) -> str:
        """Render Swagger UI HTML page."""
        head = f"""
          <head>
            <title>{escape(openapi_schema["info"]["title"])}</title>
            {self.favicon}
            <meta charset="utf-8"/>
            <meta name="viewport" content="width=device-width, initial-scale=1">
            <link href="{escape(self.css_url)}" rel="stylesheet"{_integrity(self.css_url)}>
            {_script(self.js_url)}
            {_script(self.standalone_preset_js_url)}
            {self.style}
          </head>
        """

        body = f"""
            <body>
              <div id='swagger-container'/>
                <script type='text/javascript'>
                const ui = SwaggerUIBundle({{
                  spec: {self.render_script_json(openapi_schema)},
                  dom_id: '#swagger-container',
                  deepLinking: true,
                  showExtensions: true,
                  showCommonExtensions: true,
                  presets: [
                      SwaggerUIBundle.presets.apis,
                      SwaggerUIBundle.SwaggerUIStandalonePreset
                  ],
                }})
                ui.initOAuth({{}})
            </script>
          </body>
        """

        return f"<!DOCTYPE html><html>{head}{body}</html>"


class RedocRenderPlugin(OpenAPIRenderPlugin):
    """Render the OpenAPI schema using Redoc."""

    def __init__(
        self,
        *,
        version: str = "2.5.3",
        js_url: str | None = None,
        google_fonts: bool = False,
        path: str | list[str] = "/redoc",
        **kwargs: Any,
    ) -> None:
        """Initialize Redoc plugin.

        Args:
            version: Redoc version to download from CDN.
            js_url: Custom JS bundle URL (overrides version).
            google_fonts: Download Google fonts via CDN.
            path: Path(s) to serve Redoc at.
            **kwargs: Additional arguments to pass to base class.
        """
        self.js_url = js_url or f"https://cdn.jsdelivr.net/npm/redoc@{version}/bundles/redoc.standalone.js"
        self.google_fonts = google_fonts
        super().__init__(path=path, **kwargs)

    def render(self, openapi_schema: dict[str, Any], schema_url: str) -> str:
        """Render Redoc HTML page."""
        head = f"""
          <head>
            <title>{escape(openapi_schema["info"]["title"])}</title>
            {self.favicon}
            <meta charset="utf-8"/>
            <meta name="viewport" content="width=device-width, initial-scale=1">
            """

        if self.google_fonts:
            head += """
            <link href="https://fonts.googleapis.com/css?family=Montserrat:300,400,700|Roboto:300,400,700" rel="stylesheet">
            """

        head += f"""
            {_script(self.js_url)}
            {self.style}
          </head>
        """

        body = f"<body><div id='redoc-container'/><script type='text/javascript'>Redoc.init({self.render_script_json(openapi_schema)},undefined,document.getElementById('redoc-container'))</script></body>"

        return f"<!DOCTYPE html><html>{head}{body}</html>"


class ScalarRenderPlugin(OpenAPIRenderPlugin):
    """Render the OpenAPI schema using Scalar."""

    _default_css_url = "https://cdn.jsdelivr.net/gh/litestar-org/branding@1e0399890cc1370a610af02d196b5f643a7d523e/assets/openapi/scalar.css"

    def __init__(
        self,
        *,
        version: str = "1.89.0",
        js_url: str | None = None,
        css_url: str | None = None,
        path: str | list[str] = None,
        options: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        """Initialize Scalar plugin.

        Args:
            version: Scalar version to download from CDN.
            js_url: Custom JS bundle URL (overrides version).
            css_url: Custom CSS bundle URL (uses Litestar branding by default).
            path: Path(s) to serve Scalar at.
            options: Scalar configuration options.
            **kwargs: Additional arguments to pass to base class.
        """
        if path is None:
            path = ["/scalar", "/"]
        self.js_url = js_url or f"https://cdn.jsdelivr.net/npm/@scalar/api-reference@{version}"
        self.css_url = css_url or self._default_css_url
        self.options = options
        super().__init__(path=path, **kwargs)

    def render(self, openapi_schema: dict[str, Any], schema_url: str) -> str:
        """Render Scalar HTML page."""
        head = f"""
                  <head>
                    <title>{escape(openapi_schema["info"]["title"])}</title>
                    {self.style}
                    <meta charset="utf-8"/>
                    <meta name="viewport" content="width=device-width, initial-scale=1">
                    {self.favicon}
                    <link rel="stylesheet" type="text/css" href="{escape(self.css_url)}"{_integrity(self.css_url)}>
                  </head>
                """

        options_script = ""
        if self.options:
            options_script = f"""
                <script>
                  document.getElementById('api-reference').dataset.configuration = JSON.stringify({self.render_script_json(self.options)})
                </script>
                """

        body = f"""
              <body>
                <noscript>
                    Scalar requires Javascript to function. Please enable it to browse the documentation.
                </noscript>
                <script
                  id="api-reference"
                  data-url="{schema_url}">
                </script>
                {options_script}
                {_script(self.js_url)}
              </body>
                """

        return f"""
                <!DOCTYPE html>
                    <html>
                        {head}
                        {body}
                    </html>
                """


class RapidocRenderPlugin(OpenAPIRenderPlugin):
    """Render the OpenAPI schema using Rapidoc."""

    def __init__(
        self,
        *,
        version: str = "9.3.4",
        js_url: str | None = None,
        path: str | list[str] = "/rapidoc",
        **kwargs: Any,
    ) -> None:
        """Initialize Rapidoc plugin.

        Args:
            version: Rapidoc version to download from CDN.
            js_url: Custom JS bundle URL (overrides version).
            path: Path(s) to serve Rapidoc at.
            **kwargs: Additional arguments to pass to base class.
        """
        self.js_url = js_url or f"https://unpkg.com/rapidoc@{version}/dist/rapidoc-min.js"
        super().__init__(path=path, **kwargs)

    def render(self, openapi_schema: dict[str, Any], schema_url: str) -> str:
        """Render Rapidoc HTML page."""
        head = f"""
          <head>
            <title>{escape(openapi_schema["info"]["title"])}</title>
            {self.favicon}
            <meta charset="utf-8"/>
            <meta name="viewport" content="width=device-width, initial-scale=1">
            {_script(self.js_url)}
            {self.style}
          </head>
        """

        body = f"""
          <body>
            <rapi-doc spec-url="{schema_url}" />
          </body>
        """

        return f"""
        <!DOCTYPE html>
            <html>
                {head}
                {body}
            </html>
        """


class StoplightRenderPlugin(OpenAPIRenderPlugin):
    """Render an OpenAPI schema using StopLight Elements."""

    def __init__(
        self,
        *,
        version: str = "7.7.18",
        js_url: str | None = None,
        css_url: str | None = None,
        path: str | list[str] = "/elements",
        **kwargs: Any,
    ) -> None:
        """Initialize the OpenAPI UI render plugin.

        Args:
            version: StopLight Elements version to download from the CDN. If js_url is provided, this is ignored.
            js_url: Download url for the StopLight Elements JS bundle. If not provided, the version will be used to
                construct the url.
            css_url: Download url for the StopLight Elements CSS bundle. If not provided, the version will be used to
                construct the url.
            path: Path to serve the OpenAPI UI at.
            **kwargs: Additional arguments to pass to the base class.
        """
        self.js_url = js_url or f"https://unpkg.com/@stoplight/elements@{version}/web-components.min.js"
        self.css_url = css_url or f"https://unpkg.com/@stoplight/elements@{version}/styles.min.css"
        super().__init__(path=path, **kwargs)

    def render(self, openapi_schema: dict[str, Any], schema_url: str) -> str:
        """Render an HTML page for StopLight Elements.

        Args:
            openapi_schema: The OpenAPI schema as a dictionary.
            schema_url: URL to the OpenAPI JSON schema.

        Returns:
            A rendered HTML string.
        """
        head = f"""
          <head>
            <title>{escape(openapi_schema["info"]["title"])}</title>
            {self.favicon}
            <meta charset="utf-8"/>
            <meta name="viewport" content="width=device-width, initial-scale=1, shrink-to-fit=no">
            <link rel="stylesheet" href="{escape(self.css_url)}"{_integrity(self.css_url)}>
            {_script(self.js_url)}
            {self.style}
          </head>
        """

        body = f"""
          <body>
            <elements-api
                apiDescriptionUrl="{schema_url}"
                router="hash"
                layout="sidebar"
            />
          </body>
        """

        return f"""
        <!DOCTYPE html>
            <html>
                {head}
                {body}
            </html>
        """


def _script_json(encoded: bytes) -> str:
    text = encoded.decode("utf-8")
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


class _RenderedSchema(_SafeSchemaDict):
    """Keep the bytes with the generated schema. A new schema starts with an empty cache."""

    def __init__(self, schema):
        super().__init__(schema)
        self.yaml_bytes: bytes | None = None
        self._yaml_lock = Lock()

    @cached_property
    def json_bytes(self) -> bytes:
        return encode_schema(self)

    @cached_property
    def script_json(self) -> str:
        return _script_json(self.json_bytes)

    def render_yaml(self, plugin: YamlRenderPlugin) -> bytes:
        # Only executor threads wait for a concurrent render.
        with self._yaml_lock:
            if self.yaml_bytes is None:
                self.yaml_bytes = plugin.render(self, "").encode()
            return self.yaml_bytes
