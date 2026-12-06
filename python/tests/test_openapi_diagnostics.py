"""A value that JSON cannot encode gives a schema error with the route, the handler and the parameter."""

from __future__ import annotations

import asyncio
import enum
import inspect
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Annotated, Any

import msgspec
import pytest

from django_bolt import BoltAPI, Depends
from django_bolt.openapi import OpenAPIConfig
from django_bolt.openapi.schema_generator import OpenAPISchemaError, SchemaGenerator
from django_bolt.params import Body, Form, Header, Query
from django_bolt.testing import TestClient


@dataclass(frozen=True)
class ForeignDepends:
    """A dependency marker of a different framework. Bolt does not resolve it."""

    dependency: Callable[..., Any]


def dependency() -> int:
    return 1


class Color(enum.Enum):
    RED = "red"


class Item(msgspec.Struct):
    name: str
    hook: Any = dependency


class Filters(msgspec.Struct):
    order: Any = dependency


def make_api() -> BoltAPI:
    return BoltAPI(openapi_config=OpenAPIConfig(title="Diagnostics", version="1", path="/docs"))


def query_default(api: BoltAPI) -> None:
    @api.get("/items/{item_slug}")
    async def bad_route(item_slug: str, kind: int = ForeignDepends(dependency)):
        return {"item_slug": item_slug}


def header_default(api: BoltAPI) -> None:
    @api.get("/items")
    async def bad_route(x_kind: Annotated[str, Header()] = dependency):
        return {}


def form_default(api: BoltAPI) -> None:
    @api.post("/items")
    async def bad_route(kind: Annotated[str, Form()] = dependency):
        return {}


def embedded_body_default(api: BoltAPI) -> None:
    @api.post("/items")
    async def bad_route(kind: Annotated[int, Body(embed=True)] = dependency):
        return {}


def body_struct_field_default(api: BoltAPI) -> None:
    @api.post("/items")
    async def bad_route(item: Item):
        return {}


def query_model_field_default(api: BoltAPI) -> None:
    @api.get("/items")
    async def bad_route(filters: Annotated[Filters, Query()]):
        return {}


def dependency_parameter_default(api: BoltAPI) -> None:
    async def pager(limit: int = dependency):
        return limit

    @api.get("/items")
    async def bad_route(page: int = Depends(pager)):
        return {}


def query_example(api: BoltAPI) -> None:
    @api.get("/items")
    async def bad_route(kind: Annotated[int, Query(example=dependency)] = 1):
        return {}


def body_example(api: BoltAPI) -> None:
    @api.post("/items")
    async def bad_route(item: Annotated[dict, Body(example=dependency)]):
        return {}


BAD_ROUTES = [
    (query_default, "GET /items/{item_slug}", "default of the query parameter 'kind'"),
    (header_default, "GET /items", "default of the header parameter 'x-kind'"),
    (form_default, "POST /items", "default of the form parameter 'kind'"),
    (embedded_body_default, "POST /items", "default of the body parameter 'kind'"),
    (body_struct_field_default, "POST /items", "default of the field 'hook'"),
    (query_model_field_default, "GET /items", "default of the field 'order'"),
    (dependency_parameter_default, "GET /items", "default of the query parameter 'limit'"),
    (query_example, "GET /items", "example of the query parameter 'kind'"),
    (body_example, "POST /items", "example of the body parameter 'item'"),
]


@pytest.mark.parametrize(("register", "route", "value"), BAD_ROUTES, ids=[case[0].__name__ for case in BAD_ROUTES])
@pytest.mark.parametrize("url", ["/docs", "/docs/openapi.json", "/docs/openapi.yaml"])
def test_docs_error_names_the_route_the_handler_and_the_value(
    register: Callable[[BoltAPI], None], route: str, value: str, url: str, caplog: pytest.LogCaptureFixture
):
    api = make_api()
    register(api)

    with caplog.at_level(logging.ERROR), TestClient(api, raise_server_exceptions=False) as client:
        response = client.get(url)

    message = "".join(record.getMessage() for record in caplog.records)
    assert response.status_code == 500
    assert "OpenAPISchemaError" in message
    assert route in message
    assert f"{register.__name__}.<locals>.bad_route" in message
    # The file and the line of the handler, which is in the body of ``register``.
    line = int(re.search(r"test_openapi_diagnostics\.py:(\d+)", message).group(1))
    lines, first = inspect.getsourcelines(register)
    assert first < line < first + len(lines)
    assert value in message
    assert "function dependency" in message
    assert "Unsupported type: <class 'function'>" in message


def test_schema_generator_raises_the_schema_error_with_its_cause():
    api = make_api()
    query_default(api)

    with pytest.raises(OpenAPISchemaError) as exc_info:
        SchemaGenerator(api, api._openapi_config).generate()

    assert "GET /items/{item_slug}" in str(exc_info.value)
    assert isinstance(exc_info.value.__cause__, OpenAPISchemaError)
    assert isinstance(exc_info.value.__cause__.__cause__, TypeError)


def test_route_with_a_bad_default_still_serves_requests():
    api = make_api()
    query_default(api)

    with TestClient(api) as client:
        response = client.get("/items/example")

    assert response.status_code == 200
    assert response.json() == {"item_slug": "example"}


def test_hidden_route_with_a_bad_default_does_not_break_the_docs():
    api = make_api()

    @api.get("/hidden", include_in_schema=False)
    async def hidden(kind: Annotated[Any, Query()] = dependency):
        return {}

    @api.get("/shown")
    async def shown(page: int = 1):
        return {}

    with TestClient(api) as client:
        response = client.get("/docs/openapi.json")

    assert response.status_code == 200
    assert list(response.json()["paths"]) == ["/shown"]


def test_bolt_depends_default_is_not_a_schema_value():
    api = make_api()

    @api.get("/items")
    async def items(value: int = Depends(dependency)):
        return {"value": value}

    with TestClient(api) as client:
        response = client.get("/docs/openapi.json")

    assert response.status_code == 200
    assert "parameters" not in response.json()["paths"]["/items"]["get"]


def test_defaults_that_json_can_encode_stay_as_they_are():
    api = make_api()

    @api.get("/items")
    async def items(
        mode: str = "classic",
        page: int = 1,
        tags: Annotated[list[str], Query()] = ("a", "b"),
        color: Color = Color.RED,
        price: Decimal = Decimal("1.50"),
    ):
        return {}

    generated = SchemaGenerator(api, api._openapi_config).generate().to_schema()
    in_memory = {p["name"]: p["schema"]["default"] for p in generated["paths"]["/items"]["get"]["parameters"]}
    with TestClient(api) as client:
        served = client.get("/docs/openapi.json").json()
    in_document = {p["name"]: p["schema"]["default"] for p in served["paths"]["/items"]["get"]["parameters"]}

    # The check does not change the value in the schema.
    assert in_memory == {"mode": "classic", "page": 1, "tags": ("a", "b"), "color": "red", "price": Decimal("1.50")}
    assert in_document == {"mode": "classic", "page": 1, "tags": ["a", "b"], "color": "red", "price": "1.50"}


def test_registration_leaves_an_iterator_default_to_the_handler():
    api = BoltAPI()

    @api.get("/items")
    async def items(q: Annotated[Any, Query()] = (number for number in (1, 2))):
        return {"q": list(q)}

    with TestClient(api) as client:
        response = client.get("/items")

    # Registration does not read the default. The handler gets the generator with its items.
    assert response.json() == {"q": [1, 2]}


class BadRepr:
    def __repr__(self) -> str:
        raise RuntimeError("no repr")


@pytest.mark.parametrize("default", [BadRepr(), [*range(100_000), dependency]], ids=["repr_raises", "long_repr"])
def test_schema_error_message_is_short_for_each_value(default: Any):
    api = make_api()

    @api.get("/items")
    async def bad_route(kind: Annotated[Any, Query()] = default):
        return {}

    with pytest.raises(OpenAPISchemaError) as exc_info:
        SchemaGenerator(api, api._openapi_config).generate()

    message = str(exc_info.value)
    assert "GET /items" in message
    assert "default of the query parameter 'kind'" in message
    assert len(message) < 1000


def test_registration_does_not_change_the_function_of_the_user():
    api = BoltAPI()

    async def items(q: Annotated[Any, Query()] = (number for number in (1, 2))):
        return {"q": list(q)}

    before = dict(vars(items))
    api.get("/items")(items)

    # Bolt adds only its own route config. It sets no signature and keeps the default.
    assert set(vars(items)) - set(before) <= {"__bolt_unread_config__"}
    assert asyncio.run(items()) == {"q": [1, 2]}
