"""The nesting depth limit of JSON documents from requests.

msgspec decodes each nesting level with one C call. A document with thousands of
levels overflows the stack of a worker thread, and the process stops with SIGSEGV.
Bolt rejects a document deeper than ``MAX_JSON_DEPTH`` before msgspec decodes it.
"""

from __future__ import annotations

from typing import Annotated, Any

import msgspec
import pytest

from django_bolt import BoltAPI, WebSocket
from django_bolt._json import MAX_JSON_DEPTH
from django_bolt.params import Body
from django_bolt.serializers import Serializer, field_validator
from django_bolt.testing import TestClient, WebSocketTestClient

# Enough levels to overflow the 2 MiB stack of a worker thread without the limit.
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
def test_body_at_the_depth_limit_is_accepted(client, shape):
    response = _post(client, shape, MAX_JSON_DEPTH)
    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True}


@pytest.mark.parametrize("shape", SHAPES)
def test_body_one_level_deeper_than_the_limit_is_rejected(client, shape):
    response = _post(client, shape, MAX_JSON_DEPTH + 1)
    assert response.status_code == 422, response.text
    [error] = response.json()["detail"]
    assert error["type"] == "json_invalid"
    assert f"more than {MAX_JSON_DEPTH} levels" in error["msg"]
    # The position is the bracket that opens level MAX_JSON_DEPTH + 1.
    text = SHAPES[shape][1](MAX_JSON_DEPTH + 1)
    openers = [index for index, char in enumerate(text) if char in "[{"]
    assert error["ctx"]["byte_position"] == openers[MAX_JSON_DEPTH]


@pytest.mark.parametrize("shape", SHAPES)
def test_body_deep_enough_to_overflow_the_stack_is_rejected(client, shape):
    response = _post(client, shape, STACK_OVERFLOW_DEPTH)
    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["type"] == "json_invalid"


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
    [(MAX_JSON_DEPTH, "accepted"), (MAX_JSON_DEPTH + 1, "rejected"), (STACK_OVERFLOW_DEPTH, "rejected")],
)
async def test_websocket_receive_json_depth(ws_api, depth, expected):
    async with WebSocketTestClient(ws_api, "/ws/json") as ws:
        await ws.send_text(nested(depth))
        reply = await ws.receive_text()
    assert reply.startswith(expected), reply


def test_model_validate_json_rejects_a_document_deeper_than_the_limit():
    assert BeforeField.model_validate_json(in_object("data", MAX_JSON_DEPTH)).data is not None
    with pytest.raises(msgspec.DecodeError, match=f"more than {MAX_JSON_DEPTH} levels"):
        BeforeField.model_validate_json(in_object("data", MAX_JSON_DEPTH + 1))


@pytest.mark.parametrize("buffer", [bytes, bytearray, memoryview], ids=lambda kind: kind.__name__)
def test_model_validate_json_reads_each_bytes_like_object(buffer):
    """msgspec decodes `bytearray` and `memoryview`, so the depth check must read them too."""
    # More bytes than MAX_JSON_DEPTH, so that the depth check scans the document.
    shallow = b'{"data": [' + b"1," * MAX_JSON_DEPTH + b"1]}"
    assert len(BeforeField.model_validate_json(buffer(shallow)).data) == MAX_JSON_DEPTH + 1
    at_limit = in_object("data", MAX_JSON_DEPTH).encode()
    assert BeforeField.model_validate_json(buffer(at_limit)).data is not None
    too_deep = in_object("data", MAX_JSON_DEPTH + 1).encode()
    with pytest.raises(msgspec.DecodeError, match=f"more than {MAX_JSON_DEPTH} levels"):
        BeforeField.model_validate_json(buffer(too_deep))
