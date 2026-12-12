"""JSON documents from requests that have invalid UTF-8.

msgspec 0.23 changed the exception for invalid UTF-8 in a JSON string.
Bolt must keep the same 422 response and document-relative position.
"""

from __future__ import annotations

from typing import Annotated, Any

import msgspec
import pytest

from django_bolt import BoltAPI, WebSocket
from django_bolt.params import Body
from django_bolt.serializers import Serializer, field_validator
from django_bolt.testing import TestClient, WebSocketTestClient


class AnyField(msgspec.Struct):
    data: Any


class TextField(msgspec.Struct):
    data: str


class BeforeField(Serializer):
    data: Any

    @field_validator("data", mode="before")
    @classmethod
    def keep(cls, value):
        return value


class PlainSerializer(Serializer):
    data: Any


# Each shape: (path, the key of the value in the body).
SHAPES = {
    "any": ("/any", "data"),
    "dict": ("/dict", "data"),
    "struct": ("/struct", "data"),
    "text": ("/text", "data"),
    "embed": ("/embed", "item"),
    "before": ("/before", "data"),
    "async": ("/async", "data"),
}

# Each case: (the body for the key, the invalid bytes). The error is at the first invalid byte.
CASES = {
    "value": (lambda key: b'{"' + key + b'":"a\xffb"}', b"\xff"),
    "overlong": (lambda key: b'{"' + key + b'":"a\xc0\xafb"}', b"\xc0"),
    "surrogate": (lambda key: b'{"' + key + b'":"a\xed\xa0\x80b"}', b"\xed"),
    "truncated_in_string": (lambda key: b'{"' + key + b'":"a\xe2\x82"}', b"\xe2"),
}

# A Struct skips the keys that are not fields, and does not decode them. So the
# shapes with a Struct accept an invalid key at the top level. The other shapes reject it.
STRUCT_SHAPES = {"struct", "text", "embed"}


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

    @api.post("/text")
    def text_value(value: TextField):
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


def _post(client: TestClient, path: str, body: bytes):
    return client.post(path, content=body, headers={"Content-Type": "application/json"})


def _assert_json_invalid(response, position: int | None) -> dict[str, Any]:
    assert response.status_code == 422, response.text
    # The error body is valid UTF-8 JSON. The invalid bytes become U+FFFD.
    response.content.decode("utf-8")
    [error] = response.json()["detail"]
    assert error["type"] == "json_invalid"
    if position is not None:
        assert error["ctx"]["byte_position"] == position
        assert "invalid UTF-8" in error["msg"]
    return error


@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize("shape", SHAPES)
def test_invalid_utf8_in_a_string_is_rejected(client, shape, case):
    path, key = SHAPES[shape]
    make_body, invalid = CASES[case]
    body = make_body(key.encode())
    error = _assert_json_invalid(_post(client, path, body), body.index(invalid))
    assert "�" in error["input"]


@pytest.mark.parametrize("shape", SHAPES)
def test_invalid_utf8_in_a_top_level_key(client, shape):
    path, key = SHAPES[shape]
    body = b'{"' + key.encode() + b'":"x","\xff":1}'
    response = _post(client, path, body)
    if shape in STRUCT_SHAPES:
        assert response.status_code == 200, response.text
    else:
        _assert_json_invalid(response, body.index(b"\xff"))


@pytest.mark.parametrize("shape", [shape for shape in SHAPES if shape != "text"])
def test_invalid_utf8_in_a_nested_key_is_rejected(client, shape):
    """The value of the field is an object, so each shape decodes its keys."""
    path, key = SHAPES[shape]
    body = b'{"' + key.encode() + b'":{"\xff":1}}'
    _assert_json_invalid(_post(client, path, body), body.index(b"\xff"))


@pytest.mark.parametrize("shape", SHAPES)
def test_truncated_multibyte_sequence_at_the_end_of_the_body(client, shape):
    path, key = SHAPES[shape]
    body = b'{"' + key.encode() + b'":"a\xe2\x82'
    _assert_json_invalid(_post(client, path, body), None)


def test_error_position_counts_the_bytes_before_the_string(client):
    """The position is in the body. The error of msgspec gives a position in the string only."""
    body = b'{\n  "data": "abc\xffdef"\n}'
    error = _assert_json_invalid(_post(client, "/any", body), body.index(b"\xff"))
    assert error["loc"] == ["body", 2, 15]


def test_invalid_utf8_counts_bytes_for_the_offset_and_characters_for_the_column(client):
    body = b'{"data":"caf\xc3\xa9\xff"}'
    error = _assert_json_invalid(_post(client, "/text", body), 14)
    assert error["loc"] == ["body", 1, 14]


@pytest.mark.parametrize("serializer", [PlainSerializer, BeforeField])
def test_model_validate_json_raises_decode_error_for_invalid_utf8(serializer):
    with pytest.raises(msgspec.DecodeError, match=r"invalid UTF-8, invalid start byte \(byte 10\)"):
        serializer.model_validate_json(b'{"data":"a\xffb"}')


def test_model_validate_json_keeps_the_validation_error_of_an_earlier_field():
    """A typed decode stops at the first wrong field. Malformed JSON after it keeps that error."""

    class Typed(Serializer):
        count: int
        data: Any

    with pytest.raises(msgspec.ValidationError):
        Typed.model_validate_json(b'{"count":"x","data":"\xff"}')


@pytest.fixture(scope="module")
def ws_api():
    api = BoltAPI()

    @api.websocket("/ws/json")
    async def receive(websocket: WebSocket):
        await websocket.accept()
        try:
            value = await websocket.receive_json(mode="binary")
        except msgspec.DecodeError as error:
            await websocket.send_text(f"rejected: {error}")
        else:
            await websocket.send_text(f"accepted: {value}")

    return api


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("frame", "expected"),
    [
        (b'{"data":"a\xffb"}', "rejected: JSON is malformed: invalid UTF-8, invalid start byte (byte 10)"),
        (b"\xff", "rejected: JSON is malformed: invalid character (byte 0)"),
        (b"{bad", "rejected: JSON is malformed"),
        ('"café"'.encode(), "accepted: café"),
    ],
)
async def test_websocket_receive_json_binary_frame(ws_api, frame, expected):
    async with WebSocketTestClient(ws_api, "/ws/json") as ws:
        await ws.send_bytes(frame)
        reply = await ws.receive_text()
    assert reply.startswith(expected), reply
