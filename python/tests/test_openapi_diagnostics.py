"""The docs leave out a value that JSON cannot encode. A warning names the route, the handler and the value."""

from __future__ import annotations

import asyncio
import enum
import inspect
import logging
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Annotated, Any

import msgspec
import pytest

from django_bolt import BoltAPI, Depends
from django_bolt.openapi import OpenAPIConfig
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
    (query_default, "GET /items/{item_slug}: ", "the default of the query parameter 'kind'"),
    (header_default, "GET /items: ", "the default of the header parameter 'x-kind'"),
    (form_default, "POST /items: ", "the default of the field 'kind'"),
    (embedded_body_default, "POST /items: ", "the default of the field 'kind'"),
    (query_model_field_default, "GET /items: ", "the default of the query parameter 'order'"),
    (dependency_parameter_default, "GET /items: ", "the default of the query parameter 'limit'"),
    (query_example, "GET /items: ", "the example of the query parameter 'kind'"),
    (body_example, "POST /items: ", "the example at #/paths/~1items/post/requestBody"),
]


def find(node: Any, wanted: Any) -> bool:
    """True when ``wanted`` is a key or a value in a JSON document."""
    if isinstance(node, dict):
        return any(key == wanted or find(value, wanted) for key, value in node.items())
    if isinstance(node, list):
        return any(find(value, wanted) for value in node)
    return node == wanted


@pytest.mark.parametrize(("register", "route", "value"), BAD_ROUTES, ids=[case[0].__name__ for case in BAD_ROUTES])
@pytest.mark.parametrize("url", ["/docs", "/docs/openapi.json", "/docs/openapi.yaml"])
def test_docs_load_and_a_warning_names_the_route_the_handler_and_the_value(
    register: Callable[[BoltAPI], None], route: str, value: str, url: str, caplog: pytest.LogCaptureFixture
):
    api = make_api()
    register(api)

    with caplog.at_level(logging.WARNING, logger="django_bolt.openapi"), TestClient(api) as client:
        response = client.get(url)

    assert response.status_code == 200
    records = [record for record in caplog.records if record.name == "django_bolt.openapi"]
    assert records
    assert {record.levelno for record in records} == {logging.WARNING}
    message = records[0].getMessage()
    assert message.startswith(route)
    assert f"handler {register.__name__}.<locals>.bad_route" in message
    # The file and the line of the handler, which is in the body of ``register``.
    line = int(re.search(r"test_openapi_diagnostics\.py:(\d+)", message).group(1))
    lines, first = inspect.getsourcelines(register)
    assert first < line < first + len(lines)
    assert value in message
    assert "JSON cannot encode a value of the type function." in message


def test_schema_without_the_value_keeps_the_rest_of_the_parameter():
    api = make_api()
    header_default(api)

    with TestClient(api) as client:
        document = client.get("/docs/openapi.json").json()

    (parameter,) = document["paths"]["/items"]["get"]["parameters"]
    assert parameter["name"] == "x-kind"
    assert parameter["in"] == "header"
    assert "default" not in parameter["schema"]


def test_warning_names_a_struct_field_and_its_schema(caplog: pytest.LogCaptureFixture):
    api = make_api()
    body_struct_field_default(api)

    with caplog.at_level(logging.WARNING, logger="django_bolt.openapi"), TestClient(api) as client:
        document = client.get("/docs/openapi.json").json()

    # A component is not in one route, so the warning names the schema and the field.
    (message,) = [record.getMessage() for record in caplog.records if record.name == "django_bolt.openapi"]
    assert "the default of the field 'hook' at #/components/schemas/Item/properties/hook/default" in message
    assert "default" not in document["components"]["schemas"]["Item"]["properties"]["hook"]
    assert document["components"]["schemas"]["Item"]["properties"]["name"] == {"type": "string"}


def test_each_value_gives_one_warning_for_the_life_of_the_schema(caplog: pytest.LogCaptureFixture):
    api = make_api()

    @api.get("/first")
    async def first(kind: Annotated[Any, Query()] = dependency):
        return {}

    @api.get("/second")
    async def second(kind: Annotated[Any, Query(example=dependency)] = 1):
        return {}

    with caplog.at_level(logging.WARNING, logger="django_bolt.openapi"), TestClient(api) as client:
        for url in ("/docs/openapi.json", "/docs", "/docs/openapi.yaml", "/docs/openapi.json"):
            assert client.get(url).status_code == 200

    starts = Counter(record.getMessage().split(": ")[0] for record in caplog.records)
    assert starts == {"GET /first": 1, "GET /second": 1}


def test_valid_schema_gives_no_warning(caplog: pytest.LogCaptureFixture):
    api = make_api()

    @api.get("/items")
    async def items(page: int = 1, price: Decimal = Decimal("1.50"), color: Color = Color.RED):
        return {}

    with caplog.at_level(logging.WARNING, logger="django_bolt.openapi"), TestClient(api) as client:
        assert client.get("/docs/openapi.json").status_code == 200

    assert [record for record in caplog.records if record.name == "django_bolt.openapi"] == []


def test_the_default_of_the_user_does_not_change():
    api = make_api()
    default = {"keep": 1, "hook": dependency}

    @api.get("/items")
    async def items(kind: Annotated[Any, Query()] = default):
        return {"keys": sorted(kind)}

    with TestClient(api) as client:
        document = client.get("/docs/openapi.json").json()
        response = client.get("/items")

    # The docs keep the part that JSON can encode. The handler gets the complete default.
    (parameter,) = document["paths"]["/items"]["get"]["parameters"]
    assert parameter["schema"]["default"] == {"keep": 1}
    assert default == {"keep": 1, "hook": dependency}
    assert response.json() == {"keys": ["hook", "keep"]}


def test_route_with_a_bad_default_still_serves_requests():
    api = make_api()
    query_default(api)

    with TestClient(api) as client:
        response = client.get("/items/example")

    assert response.status_code == 200
    assert response.json() == {"item_slug": "example"}


def test_hidden_route_with_a_bad_default_gives_no_warning(caplog: pytest.LogCaptureFixture):
    api = make_api()

    @api.get("/hidden", include_in_schema=False)
    async def hidden(kind: Annotated[Any, Query()] = dependency):
        return {}

    @api.get("/shown")
    async def shown(page: int = 1):
        return {}

    with caplog.at_level(logging.WARNING, logger="django_bolt.openapi"), TestClient(api) as client:
        response = client.get("/docs/openapi.json")

    assert response.status_code == 200
    assert list(response.json()["paths"]) == ["/shown"]
    assert [record for record in caplog.records if record.name == "django_bolt.openapi"] == []


def test_bolt_depends_default_is_not_a_schema_value():
    api = make_api()

    @api.get("/items")
    async def items(value: int = Depends(dependency)):
        return {"value": value}

    with TestClient(api) as client:
        response = client.get("/docs/openapi.json")

    assert response.status_code == 200
    assert "parameters" not in response.json()["paths"]["/items"]["get"]


class BadRepr:
    def __repr__(self) -> str:
        raise RuntimeError("no repr")


@pytest.mark.parametrize("default", [BadRepr(), [*range(100_000), dependency]], ids=["repr_raises", "long_repr"])
def test_warning_is_short_for_each_value(default: Any, caplog: pytest.LogCaptureFixture):
    api = make_api()

    @api.get("/items")
    async def bad_route(kind: Annotated[Any, Query()] = default):
        return {}

    with caplog.at_level(logging.WARNING, logger="django_bolt.openapi"), TestClient(api) as client:
        assert client.get("/docs/openapi.json").status_code == 200

    (message,) = [record.getMessage() for record in caplog.records if record.name == "django_bolt.openapi"]
    assert "the default of the query parameter 'kind'" in message
    assert len(message) < 1000


def test_registration_leaves_an_iterator_default_to_the_handler():
    api = BoltAPI()

    @api.get("/items")
    async def items(q: Annotated[Any, Query()] = (number for number in (1, 2))):
        return {"q": list(q)}

    with TestClient(api) as client:
        response = client.get("/items")

    # Registration does not read the default. The handler gets the generator with its items.
    assert response.json() == {"q": [1, 2]}


def test_registration_does_not_change_the_function_of_the_user():
    api = BoltAPI()

    async def items(q: Annotated[Any, Query()] = (number for number in (1, 2))):
        return {"q": list(q)}

    before = dict(vars(items))
    api.get("/items")(items)

    # Bolt adds only its own route config. It sets no signature and keeps the default.
    assert set(vars(items)) - set(before) <= {"__bolt_unread_config__"}
    assert asyncio.run(items()) == {"q": [1, 2]}
