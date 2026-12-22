"""BOLT_BODY_SPOOL_THRESHOLD: a large body goes to a temporary file, not to memory."""

from __future__ import annotations

import os

import msgspec
import pytest

from django_bolt import BoltAPI, Request
from django_bolt.responses import FileResponse
from django_bolt.testing import TestClient


def _api(seen: dict) -> BoltAPI:
    api = BoltAPI()

    @api.post("/raw")
    def raw(request: Request) -> dict:
        path = request.body_path
        seen["path"] = path
        if path is not None:
            with open(path, "rb") as body_file:
                seen["file"] = body_file.read()
        seen["body"] = request.body
        return {}

    return api


def test_a_body_above_the_threshold_is_in_a_temporary_file(settings):
    settings.BOLT_BODY_SPOOL_THRESHOLD = 8
    seen: dict = {}
    with TestClient(_api(seen)) as client:
        response = client.post("/raw", content=b"0123456789abcdef")

    assert response.status_code == 200
    assert seen["path"] is not None
    assert seen["file"] == b"0123456789abcdef"
    # `body` still gives the bytes, from the file.
    assert seen["body"] == b"0123456789abcdef"
    # The file lives as long as the request.
    assert not os.path.exists(seen["path"])


def test_a_body_at_the_threshold_stays_in_memory(settings):
    settings.BOLT_BODY_SPOOL_THRESHOLD = 8
    seen: dict = {}
    with TestClient(_api(seen)) as client:
        response = client.post("/raw", content=b"01234567")

    assert response.status_code == 200
    assert seen["path"] is None
    assert seen["body"] == b"01234567"


def test_a_chunked_body_goes_to_a_file_once_it_passes_the_threshold(settings):
    settings.BOLT_BODY_SPOOL_THRESHOLD = 8
    seen: dict = {}

    def chunks():
        yield b"0123"
        yield b"4567"
        yield b"89ab"

    with TestClient(_api(seen)) as client:
        response = client.post("/raw", content=chunks())

    assert response.status_code == 200
    assert seen["file"] == b"0123456789ab"


def test_the_upload_limit_still_applies_to_a_spooled_body(settings):
    settings.BOLT_BODY_SPOOL_THRESHOLD = 4
    settings.BOLT_MAX_UPLOAD_SIZE = 10
    seen: dict = {}
    with TestClient(_api(seen)) as client:
        declared = client.post("/raw", content=b"0123456789a")

        def chunks():
            yield b"012345"
            yield b"6789ab"

        streamed = client.post("/raw", content=chunks())

    assert declared.status_code == 413
    assert streamed.status_code == 413
    assert seen == {}


def test_without_the_setting_every_body_is_in_memory(settings):
    seen: dict = {}
    with TestClient(_api(seen)) as client:
        response = client.post("/raw", content=b"x" * 4096)

    assert response.status_code == 200
    assert seen["path"] is None
    assert seen["body"] == b"x" * 4096


class Item(msgspec.Struct):
    name: str
    tags: list[str]


def _typed_api(seen: dict) -> BoltAPI:
    api = BoltAPI()

    @api.post("/item")
    def item(request: Request, body: Item) -> dict:
        seen["path"] = request.body_path
        seen["attribute"] = request.body
        seen["item"] = request["body"]
        seen["get"] = request.get("body")
        return {"name": body.name, "tags": body.tags}

    return api


def test_every_body_accessor_reads_a_spooled_body(settings):
    settings.BOLT_BODY_SPOOL_THRESHOLD = 8
    seen: dict = {}
    with TestClient(_typed_api(seen)) as client:
        payload = {"name": "n" * 32, "tags": ["a", "b"]}
        response = client.post("/item", json=payload)

    assert response.status_code == 200, response.text
    assert response.json() == payload
    assert seen["path"] is not None
    assert seen["attribute"] == seen["item"] == seen["get"]
    assert msgspec.json.decode(seen["attribute"]) == payload


def test_a_typed_body_decodes_the_same_on_both_sides_of_the_threshold(settings):
    settings.BOLT_BODY_SPOOL_THRESHOLD = 64
    small = {"name": "s", "tags": []}
    large = {"name": "l" * 200, "tags": ["x"] * 10}
    seen: dict = {}
    with TestClient(_typed_api(seen)) as client:
        below = client.post("/item", json=small)
        below_path = seen["path"]
        above = client.post("/item", json=large)
        above_path = seen["path"]
        invalid = client.post("/item", content=b'{"name": 1, "tags": []}' + b" " * 100)

    assert (below.status_code, below.json()) == (200, small)
    assert below_path is None
    assert (above.status_code, above.json()) == (200, large)
    assert above_path is not None
    # A spooled body that fails validation gives the same 422 as one in memory.
    assert invalid.status_code == 422


def _spool_files(directory) -> list:
    return sorted(p.name for p in directory.iterdir())


def test_a_chunked_body_past_the_threshold_leaves_no_file(settings, tmp_path, monkeypatch):
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    settings.BOLT_BODY_SPOOL_THRESHOLD = 8
    seen: dict = {}

    def chunks():
        yield b"0123"
        yield b"4567"
        yield b"89ab"

    with TestClient(_api(seen)) as client:
        response = client.post("/raw", content=chunks())

    assert response.status_code == 200
    assert seen["path"].startswith(str(tmp_path))
    assert seen["body"] == b"0123456789ab"
    assert _spool_files(tmp_path) == []


def test_a_chunked_body_past_the_limit_after_the_threshold_leaves_no_file(settings, tmp_path, monkeypatch):
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    settings.BOLT_BODY_SPOOL_THRESHOLD = 4
    settings.BOLT_MAX_UPLOAD_SIZE = 10
    seen: dict = {}

    def chunks():
        # The first two chunks pass the threshold, so the body is in a file
        # when the third passes the limit.
        yield b"012"
        yield b"345"
        yield b"6789ab"

    with TestClient(_api(seen)) as client:
        response = client.post("/raw", content=chunks())

    assert response.status_code == 413
    assert seen == {}
    assert _spool_files(tmp_path) == []


def test_a_handler_that_reads_only_body_path_gets_the_file(settings):
    settings.BOLT_BODY_SPOOL_THRESHOLD = 8
    api = BoltAPI()

    @api.post("/size")
    def size(request) -> dict:
        return {"size": os.path.getsize(request.body_path)}

    with TestClient(api) as client:
        response = client.post("/size", content=b"x" * 64)

    assert response.json() == {"size": 64}


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
def test_a_file_response_can_send_the_spooled_body(settings, tmp_path, monkeypatch, is_async):
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    settings.BOLT_BODY_SPOOL_THRESHOLD = 8
    api = BoltAPI()

    if is_async:

        @api.post("/echo")
        async def echo(request: Request):
            return FileResponse(request.body_path)

    else:

        @api.post("/echo")
        def echo(request: Request):
            return FileResponse(request.body_path)

    with TestClient(api) as client:
        response = client.post("/echo", content=b"0123456789abcdef")

    # The file lives until Bolt opens it for the response.
    assert response.status_code == 200
    assert response.content == b"0123456789abcdef"
    assert _spool_files(tmp_path) == []


def test_the_request_protocol_has_body_path():
    assert isinstance(Request.__dict__.get("body_path"), property)


def test_a_body_that_cannot_be_spooled_is_a_500_and_reaches_no_handler(settings, tmp_path, monkeypatch):
    monkeypatch.setenv("TMPDIR", str(tmp_path / "missing"))
    settings.BOLT_BODY_SPOOL_THRESHOLD = 8
    seen: dict = {}
    with TestClient(_api(seen)) as client:
        response = client.post("/raw", content=b"0123456789abcdef")

    assert response.status_code == 500
    # The answer does not name the path of the file.
    assert response.json() == {"error": "Failed to store request body"}
    assert seen == {}
