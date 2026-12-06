"""The nesting depth limit of JSON documents from requests.

msgspec decodes each nesting level with one C call. Before the fix, a document with
thousands of levels overflowed the 2 MiB stack of a worker thread, and the process
stopped with SIGSEGV. Now Python stops the recursion of msgspec on each Bolt thread
before the stack is full, and Bolt answers as for malformed JSON.

The limit is not one number. It is about 2000 levels on Python 3.12 and 3.13, and
the size of the stack on later versions. So the tests use a depth that each version
accepts and a depth that each version refuses.
"""

from __future__ import annotations

from typing import Annotated, Any

import msgspec
import pytest

from django_bolt import BoltAPI, WebSocket
from django_bolt.params import Body
from django_bolt.serializers import Serializer, field_validator
from django_bolt.testing import TestClient, WebSocketTestClient

# Each supported Python accepts a document with this many levels.
ACCEPTED_DEPTH = 1000
# More levels than the C recursion limit of Python 3.12 and 3.13 (10,000), and
# enough to overflow the 2 MiB stack of a worker thread without the fix.
STACK_OVERFLOW_DEPTH = 100_000


def nested(depth: int) -> str:
    """Return a JSON array with `depth` levels."""
    return "[" * depth + "]" * depth


def in_object(key: str, depth: int) -> str:
    """Return a JSON object with `depth` levels. The value at `key` is an array."""
    return f'{{"{key}": {nested(depth - 1)}}}'


class AnyField(msgspec.Struct):
    data: Any


class BeforeField(Serializer):
    data: Any

    @field_validator("data", mode="before")
    @classmethod
    def keep(cls, value):
        return value


class PlainField(Serializer):
    data: Any


class RecursiveValidator(Serializer):
    data: Any

    @field_validator("data")
    @classmethod
    def recurse(cls, value):
        return cls.recurse(value)


# Each shape: (path, the body with `depth` levels).
SHAPES = {
    "any": ("/any", nested),
    "dict": ("/dict", lambda depth: in_object("data", depth)),
    "struct": ("/struct", lambda depth: in_object("data", depth)),
    "embed": ("/embed", lambda depth: in_object("item", depth)),
    "before": ("/before", lambda depth: in_object("data", depth)),
    "async": ("/async", nested),
}


@pytest.fixture(scope="module")
def client():
    api = BoltAPI()

    @api.post("/any")
    def any_value(value: Annotated[Any, Body()]):
        return {"ok": True}

    @api.post("/dict")
    def dict_value(value: dict):
        return {"ok": True}

    @api.post("/struct")
    def struct_value(value: AnyField):
        return {"ok": True}

    @api.post("/embed")
    def embed_value(item: Annotated[Any, Body(embed=True)]):
        return {"ok": True}

    @api.post("/recursive-validator")
    def recursive_validator(value: RecursiveValidator):
        return {"ok": True}

    @api.post("/before")
    def before_value(value: BeforeField):
        return {"ok": True}

    @api.post("/async")
    async def async_value(value: Annotated[Any, Body()]):
        return {"ok": True}

    with TestClient(api, raise_server_exceptions=False) as test_client:
        yield test_client


def _post(client: TestClient, shape: str, depth: int):
    path, body = SHAPES[shape]
    return client.post(path, content=body(depth).encode(), headers={"Content-Type": "application/json"})


@pytest.mark.parametrize("shape", SHAPES)
def test_body_with_1000_levels_is_accepted(client, shape):
    response = _post(client, shape, ACCEPTED_DEPTH)
    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True}


@pytest.mark.parametrize("depth", [20_000, STACK_OVERFLOW_DEPTH])
@pytest.mark.parametrize("shape", SHAPES)
def test_body_deep_enough_to_overflow_the_stack_is_rejected(client, shape, depth):
    response = _post(client, shape, depth)
    assert response.status_code == 422, response.text
    [error] = response.json()["detail"]
    assert error["type"] == "json_invalid"
    assert "nested too deeply" in error["msg"]


def test_requests_after_a_rejected_body_are_served(client):
    for _ in range(3):
        assert _post(client, "any", STACK_OVERFLOW_DEPTH).status_code == 422
        assert _post(client, "any", ACCEPTED_DEPTH).status_code == 200


def test_recursion_error_of_a_validator_is_not_a_json_error(client):
    """Only the RecursionError of the msgspec decoder gives the 422."""
    response = client.post("/recursive-validator", content=b'{"data": 1}', headers={"Content-Type": "application/json"})
    assert response.status_code == 500, response.text


def test_brackets_in_strings_do_not_count(client):
    text = '["' + '\\"' + "[{" * STACK_OVERFLOW_DEPTH + '"]'
    response = client.post("/any", content=text.encode(), headers={"Content-Type": "application/json"})
    assert response.status_code == 200, response.text


@pytest.fixture(scope="module")
def ws_api():
    api = BoltAPI()

    @api.websocket("/ws/json")
    async def receive(websocket: WebSocket):
        await websocket.accept()
        try:
            await websocket.receive_json()
        except msgspec.DecodeError as error:
            await websocket.send_text(f"rejected: {error}")
        else:
            await websocket.send_text("accepted")

    return api


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("depth", "expected"),
    [(ACCEPTED_DEPTH, "accepted"), (STACK_OVERFLOW_DEPTH, "rejected")],
)
async def test_websocket_receive_json_depth(ws_api, depth, expected):
    async with WebSocketTestClient(ws_api, "/ws/json") as ws:
        await ws.send_text(nested(depth))
        reply = await ws.receive_text()
    assert reply.startswith(expected), reply


def test_model_validate_json_rejects_a_document_that_is_too_deep():
    assert BeforeField.model_validate_json(in_object("data", ACCEPTED_DEPTH)).data is not None
    for serializer in (BeforeField, PlainField):
        with pytest.raises(msgspec.DecodeError, match="nested too deeply"):
            serializer.model_validate_json(in_object("data", STACK_OVERFLOW_DEPTH))


@pytest.mark.parametrize("buffer", [bytes, bytearray, memoryview], ids=lambda kind: kind.__name__)
def test_model_validate_json_reads_each_bytes_like_object(buffer):
    """msgspec decodes `bytearray` and `memoryview`. A long document in one of them must decode."""
    shallow = b'{"data": [' + b"1," * 1000 + b"1]}"
    assert len(BeforeField.model_validate_json(buffer(shallow)).data) == 1001
    with pytest.raises(msgspec.DecodeError, match="nested too deeply"):
        BeforeField.model_validate_json(buffer(in_object("data", STACK_OVERFLOW_DEPTH).encode()))
