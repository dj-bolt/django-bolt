from __future__ import annotations

import inspect
import logging
from collections import namedtuple
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID

import msgspec
import pytest

from django_bolt import BoltAPI, Depends, _json
from django_bolt._kwargs.extractors import _materialize_iterator_default
from django_bolt._kwargs.model import compile_binder
from django_bolt.openapi import OpenAPIConfig, SwaggerRenderPlugin
from django_bolt.openapi.diagnostics import (
    OpenAPISchemaError,
    _json_safe_copy,
    assert_json_safe,
    find_unsupported_value,
)
from django_bolt.openapi.plugins import YamlRenderPlugin
from django_bolt.openapi.routes import OpenAPIRouteRegistrar
from django_bolt.openapi.schema_generator import SchemaGenerator, _checked_schema_default
from django_bolt.params import Form, Query
from django_bolt.testing import TestClient


@dataclass(frozen=True)
class ForeignDepends:
    dependency: Callable[..., Any]


@dataclass(frozen=True)
class Options:
    mode: str = "classic"


def dependency() -> int:
    return 1


class ParameterModel(msgspec.Struct):
    value: int = ForeignDepends(dependency)


def api_with_bad_default() -> BoltAPI:
    api = BoltAPI(openapi_config=OpenAPIConfig(title="Diagnostics", version="1", path="/docs"))

    @api.get("/items/{item_slug}")
    async def item_detail(item_slug: str, kind: int = ForeignDepends(dependency)):
        return {"item_slug": item_slug}

    return api


def test_openapi_reports_unsupported_parameter_default_with_route_context():
    with pytest.raises(OpenAPISchemaError) as exc_info:
        SchemaGenerator(api_with_bad_default(), OpenAPIConfig(title="Diagnostics", version="1")).generate()

    message = str(exc_info.value)
    assert "item_detail" in message
    assert "GET /items/{item_slug}" in message
    assert "parameter 'kind'" in message
    assert "source=query" in message
    assert "schema.default.dependency" in message
    assert "function" in message


def test_incompatible_default_does_not_change_request_handling():
    with TestClient(api_with_bad_default()) as client:
        response = client.get("/items/example")

    assert response.status_code == 200
    assert response.json() == {"item_slug": "example"}


@pytest.mark.parametrize(
    ("url", "prefix"),
    [
        ("/docs", "Failed to render OpenAPI UI"),
        ("/docs/openapi.json", "Failed to generate OpenAPI JSON schema"),
    ],
)
def test_docs_endpoints_report_route_context(url: str, prefix: str, caplog: pytest.LogCaptureFixture):
    api = api_with_bad_default()
    api._register_openapi_routes()

    with caplog.at_level(logging.ERROR), TestClient(api, raise_server_exceptions=False) as client:
        response = client.get(url)

    message = "".join(record.getMessage() for record in caplog.records)
    assert response.status_code == 500
    assert prefix in message
    assert "GET /items/{item_slug}" in message
    assert "parameter 'kind'" in message
    assert "source=query" in message


def test_bolt_depends_is_not_reported_as_unsupported_default():
    api = BoltAPI()

    @api.get("/items")
    async def items(value: int = Depends(dependency)):
        return {"value": value}

    schema = SchemaGenerator(api, OpenAPIConfig(title="Diagnostics", version="1")).generate().to_schema()

    assert "/items" in schema["paths"]


def test_json_safe_defaults_are_unchanged():
    api = BoltAPI()

    @api.get("/items")
    async def items(mode: str = "classic", page: int = 1):
        return {"mode": mode, "page": page}

    schema = SchemaGenerator(api, OpenAPIConfig(title="Diagnostics", version="1")).generate().to_schema()
    parameters = schema["paths"]["/items"]["get"]["parameters"]
    defaults = {parameter["name"]: parameter["schema"].get("default") for parameter in parameters}

    assert defaults == {"mode": "classic", "page": 1}


def test_json_safe_dataclass_default_is_accepted():
    assert assert_json_safe(Options()) is None


def test_openapi_render_json_reports_schema_path():
    schema = {
        "openapi": "3.1.0",
        "info": {"title": "Diagnostics", "version": "1"},
        "paths": {
            "/items": {
                "get": {
                    "parameters": [
                        {
                            "name": "value",
                            "in": "query",
                            "schema": {"default": {"dependency": lambda: None}},
                        }
                    ]
                }
            }
        },
    }

    with pytest.raises(OpenAPISchemaError) as exc_info:
        SwaggerRenderPlugin().render_json(schema)

    message = str(exc_info.value)
    assert "$.paths['/items'].get.parameters[0].schema.default.dependency" in message
    assert "function" in message


def test_unsupported_dictionary_key_reports_containing_dictionary_path():
    schema = {"value": {(1, 2): "value"}}

    bad = find_unsupported_value(schema)
    assert bad == ("$.value", (1, 2))

    with pytest.raises(OpenAPISchemaError) as exc_info:
        assert_json_safe(schema)

    assert "$.value" in str(exc_info.value)
    assert "tuple" in str(exc_info.value)


def test_json_safe_copy_reuses_materialized_values_for_shared_iterator_examples():
    shared = (value for value in (1, 2))

    copied = _json_safe_copy({"first": shared, "second": shared})

    assert copied["first"] == [1, 2]
    assert copied["second"] == [1, 2]
    assert copied["first"] is copied["second"]


def test_find_unsupported_value_does_not_consume_raw_generator():
    values = (value for value in (1, 2))

    bad = find_unsupported_value(values)

    assert bad is not None
    assert bad[0] == "$"
    assert bad[1] is values
    assert next(values) == 1


def test_generator_default_is_not_consumed_by_validation():
    api = BoltAPI(openapi_config=OpenAPIConfig(title="Diagnostics", version="1", path="/docs"))

    @api.get("/items")
    async def item_detail(q: list[int] = (x for x in (1, 2))):
        return {"item_slug": "example"}

    schema = OpenAPIRouteRegistrar(api)._get_schema()
    rendered = _json.encode(schema).decode("utf-8")

    assert '"default":[1,2]' in rendered


def test_generator_default_remains_available_to_requests_after_schema_generation():
    api = BoltAPI(openapi_config=OpenAPIConfig(title="Diagnostics", version="1", path="/docs"))

    @api.get("/items")
    async def item(q: list[int] = (x for x in (1, 2))):
        return {"q": q}

    OpenAPIRouteRegistrar(api)._get_schema()

    with TestClient(api) as client:
        response = client.get("/items")

    assert response.status_code == 200
    assert response.json() == {"q": [1, 2]}


def test_form_default_reports_handler_and_source_context():
    api = BoltAPI()

    @api.post("/items")
    async def item(value: Annotated[str, Form()] = ForeignDepends(dependency)):
        return {}

    with pytest.raises(OpenAPISchemaError) as exc_info:
        SchemaGenerator(api, OpenAPIConfig(title="Diagnostics", version="1")).generate()

    message = str(exc_info.value)
    assert "item" in message
    assert "POST /items" in message
    assert "parameter 'value'" in message
    assert "source=form" in message
    assert "schema.default.dependency" in message


def test_parameter_model_default_reports_handler_and_source_context():
    api = BoltAPI()

    @api.get("/items")
    async def item(query: Annotated[ParameterModel, Query()]):
        return {}

    with pytest.raises(OpenAPISchemaError) as exc_info:
        SchemaGenerator(api, OpenAPIConfig(title="Diagnostics", version="1")).generate()

    message = str(exc_info.value)
    assert "item" in message
    assert "GET /items" in message
    assert "parameter 'value'" in message
    assert "source=query" in message
    assert "schema.default.dependency" in message


def test_namedtuple_default_keeps_its_type_for_request_handling():
    Point = namedtuple("Point", "x")
    api = BoltAPI()

    @api.get("/point")
    async def point(value: Annotated[Any, Query()] = Point(7)):
        return {"x": value.x}

    with TestClient(api) as client:
        response = client.get("/point")

    assert response.status_code == 200
    assert response.json() == {"x": 7}


def test_cyclic_list_default_does_not_recurse_during_registration():
    default: list[Any] = []
    default.append(default)
    api = BoltAPI()

    @api.get("/cycle")
    async def cycle(value: list[Any] = default):
        return {}

    with pytest.raises(OpenAPISchemaError) as exc_info:
        OpenAPIRouteRegistrar(api)._get_schema()

    message = str(exc_info.value)
    assert "GET /cycle" in message
    assert "parameter 'value'" in message


def test_iterator_materialization_memo_retains_source_identity():
    memo: dict[int, tuple[Any, Any]] = {}
    first = iter((1,))
    first_result = _materialize_iterator_default(first, memo)
    first_entry = memo[id(first)]

    assert first_entry[0] is first
    assert first_entry[1] is first_result

    second = iter((2,))
    second_result = _materialize_iterator_default(second, memo)
    assert second_result == [2]
    assert second_result != first_result


def test_slotted_callable_dependency_can_be_compiled():
    class SlottedDependency:
        __slots__ = ()

        def __call__(self, value: int = 1):
            return value

    metadata = compile_binder(SlottedDependency(), "GET", "/dependency")
    assert metadata is not None


def test_compile_binder_does_not_publish_unchanged_signature():
    async def handler(value: int = 1):
        return value

    compile_binder(handler, "GET", "/items")
    assert not hasattr(handler, "__signature__")


def test_assert_json_safe_reports_cyclic_dictionary_without_rejecting_shared_references():
    schema: dict[str, Any] = {}
    schema["self"] = schema

    with pytest.raises(OpenAPISchemaError, match=r"\$\.self"):
        assert_json_safe(schema)

    shared: list[int] = [1, 2]
    assert_json_safe([shared, shared])


def test_checked_schema_default_rejects_nested_iterator_without_consuming_it():
    values = iter((1, 2))

    async def handler():
        return {}

    with pytest.raises(OpenAPISchemaError, match="one-shot iterator"):
        _checked_schema_default(
            (object(), values),
            handler=handler,
            method="GET",
            path="/items",
            alias="value",
            source="query",
        )

    assert next(values) == 1


def test_generator_defaults_shared_across_parameters_share_materialization_memo():
    api = BoltAPI()
    shared = (value for value in (1, 2))

    async def handler(
        first: Annotated[Any, Query()] = shared,
        second: Annotated[Any, Query()] = shared,
    ):
        return {"first": first, "second": second}

    api.get("/shared")(handler)

    parameters = inspect.signature(handler).parameters
    assert parameters["first"].default is parameters["second"].default
    assert parameters["first"].default == [1, 2]

    with TestClient(api) as client:
        response = client.get("/shared")

    assert response.status_code == 200
    assert response.json() == {"first": [1, 2], "second": [1, 2]}


def test_materialized_generator_default_applies_to_every_route_of_a_handler():
    api = BoltAPI()
    shared = (value for value in (1, 2))

    async def handler(value: Annotated[Any, Query()] = shared):
        return {"value": value}

    api.get("/first")(handler)
    api.get("/second")(handler)

    with TestClient(api) as client:
        assert client.get("/first").json() == {"value": [1, 2]}
        assert client.get("/second").json() == {"value": [1, 2]}


def test_generator_default_is_shared_across_routes_using_same_handler():
    api = BoltAPI()

    async def shared(q: list[int] = (value for value in (1, 2))):
        return {"q": q}

    api.get("/first")(shared)
    api.get("/second")(shared)

    # Schema generation inspects the handler signature separately from the
    # request binder, so it must see the same materialized default.
    assert inspect.signature(shared).parameters["q"].default == [1, 2]

    with TestClient(api) as client:
        first = client.get("/first")
        second = client.get("/second")

    assert first.json() == {"q": [1, 2]}
    assert second.json() == {"q": [1, 2]}


def test_yaml_render_normalizes_decimal_and_uuid_values():
    yaml = pytest.importorskip("yaml")
    plugin = YamlRenderPlugin(path="/openapi.yaml")
    schema = {
        "decimal": Decimal("12.50"),
        "uuid": UUID("12345678-1234-5678-1234-567812345678"),
    }

    rendered = plugin.render(schema, "/openapi.json")

    assert yaml.safe_load(rendered) == {
        "decimal": "12.50",
        "uuid": "12345678-1234-5678-1234-567812345678",
    }
