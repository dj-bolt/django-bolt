"""Payload-size limit enforcement across multipart and non-multipart requests.

The handler enforces ``BOLT_MAX_UPLOAD_SIZE`` (``state.max_payload_size``)
uniformly: a Content-Length over the limit is fast-rejected with 413 before the
body is read, on BOTH the multipart and non-multipart paths. Multipart also
bounds the aggregate bytes across all parts during streaming (for chunked
requests with no Content-Length), while per-file ``File(max_size=...)`` remains
the finer-grained limit.

These tests set a small ``BOLT_MAX_UPLOAD_SIZE`` so the limit is easy to cross.
The TestClient reads the setting when the app is constructed, so it must be set
before ``TestClient(api)``.
"""

from __future__ import annotations

import asyncio
from typing import Annotated

import msgspec
import pytest
from django.test import override_settings

from django_bolt import BoltAPI, UploadFile
from django_bolt.error_handlers import problem_details
from django_bolt.middleware import CompressionConfig, no_compress, skip_middleware
from django_bolt.params import File, Form
from django_bolt.testing import TestClient

# Small enough to cross easily, large enough that a tiny multipart body fits.
MAX_PAYLOAD = 2000


class Payload(msgspec.Struct):
    blob: str


class ProfileUpload(msgspec.Struct):
    document: UploadFile


def _max_payload(size: int):
    """Set BOLT_MAX_UPLOAD_SIZE in a `with` block, restoring the prior state."""
    return override_settings(BOLT_MAX_UPLOAD_SIZE=size)


async def _async_problem(error, request):
    await asyncio.sleep(0)
    return problem_details(error, request)


@pytest.fixture
def client():
    with _max_payload(MAX_PAYLOAD):
        api = BoltAPI()

        @api.post("/json")
        async def json_body(payload: Payload):
            return {"len": len(payload.blob)}

        @api.post("/upload")
        async def upload(avatar: UploadFile = File()):
            return {"size": avatar.size}

        with TestClient(api) as c:
            yield c


class TestNonMultipartPayloadLimit:
    @pytest.mark.parametrize("formatter", [None, problem_details, _async_problem])
    def test_a_size_rejection_respects_an_options_cors_opt_out(self, settings, formatter):
        settings.BOLT_MAX_UPLOAD_SIZE = 4
        api = BoltAPI(error_formatter=formatter)

        @api.options("/ignore")
        @skip_middleware("cors")
        def ignore():
            return {"ok": True}

        origin = "https://example.com"
        with TestClient(api, cors_allowed_origins=[origin]) as client:
            response = client.request("OPTIONS", "/ignore", content=b"12345", headers={"Origin": origin})
        assert response.status_code == 413
        assert "access-control-allow-origin" not in response.headers
        assert "x-bolt-skip-cors" not in response.headers

    @pytest.mark.parametrize("formatter", [None, problem_details, _async_problem])
    def test_an_oversized_head_has_no_body(self, settings, formatter):
        settings.BOLT_MAX_UPLOAD_SIZE = 4
        api = BoltAPI(error_formatter=formatter)

        @api.head("/ignore")
        def ignore():
            return {"ok": True}

        with TestClient(api) as client:
            response = client.request("HEAD", "/ignore", content=b"12345")
        assert response.status_code == 413
        assert response.content == b""

    @pytest.mark.parametrize("formatter", [None, problem_details, _async_problem])
    def test_a_size_rejection_respects_no_compress(self, settings, formatter):
        settings.BOLT_MAX_UPLOAD_SIZE = 4
        api = BoltAPI(compression=CompressionConfig(backend="gzip", minimum_size=0), error_formatter=formatter)

        @api.post("/plain")
        @no_compress
        def plain():
            return {"ok": True}

        @api.post("/compressed")
        def compressed():
            return {"ok": True}

        with TestClient(api, headers={"Accept-Encoding": "gzip"}) as client:
            plain_response = client.post("/plain", content=b"12345")
            compressed_response = client.post("/compressed", content=b"12345")
        assert plain_response.status_code == compressed_response.status_code == 413
        assert compressed_response.headers["content-encoding"] == "gzip"
        assert "content-encoding" not in plain_response.headers

    def test_a_route_that_ignores_the_body_still_checks_content_length(self, settings):
        settings.MIDDLEWARE = []
        settings.BOLT_MAX_UPLOAD_SIZE = MAX_PAYLOAD
        api = BoltAPI(django_middleware=True)
        calls = []

        @api.post("/ignore")
        def ignore():
            calls.append(1)
            return {"ok": True}

        with TestClient(api) as client:
            assert client.post("/ignore", content=b"x" * MAX_PAYLOAD).status_code == 200
            assert client.post("/ignore", content=b"x" * (MAX_PAYLOAD + 1)).status_code == 413
        assert len(calls) == 1

    def test_under_limit_succeeds(self, client):
        response = client.post("/json", json={"blob": "x" * 10})
        assert response.status_code == 200
        assert response.json()["len"] == 10

    def test_over_limit_rejected_with_413(self, client):
        # Body well over MAX_PAYLOAD → Content-Length fast-reject.
        response = client.post("/json", json={"blob": "x" * (MAX_PAYLOAD * 3)})
        assert response.status_code == 413


class TestMultipartPayloadLimit:
    def test_small_upload_succeeds(self, client):
        response = client.post(
            "/upload",
            files={"avatar": ("small.bin", b"x" * 100, "application/octet-stream")},
        )
        assert response.status_code == 200
        assert response.json()["size"] == 100

    def test_oversized_upload_rejected_with_413(self, client):
        # Total multipart body exceeds MAX_PAYLOAD → 413 (not 422), matching the
        # non-multipart path. Previously multipart had no aggregate fast-reject.
        response = client.post(
            "/upload",
            files={"avatar": ("big.bin", b"x" * (MAX_PAYLOAD * 3), "application/octet-stream")},
        )
        assert response.status_code == 413


class TestPerFieldMaxSize:
    """A File(max_size=...) limits its own part, not the other file parts of the route."""

    def test_file_with_no_max_size_gets_the_global_limit(self):
        with _max_payload(MAX_PAYLOAD):
            api = BoltAPI()

            @api.post("/two")
            async def two(
                avatar: Annotated[UploadFile, File(max_size=100)],
                document: Annotated[UploadFile, File()],
            ):
                return {"avatar": avatar.size, "document": document.size}

            with TestClient(api) as client:
                response = client.post(
                    "/two",
                    files={
                        "avatar": ("a.png", b"a" * 10, "image/png"),
                        "document": ("d.pdf", b"d" * 500, "application/pdf"),
                    },
                )
                assert response.status_code == 200, response.text
                assert response.json() == {"avatar": 10, "document": 500}

                response = client.post(
                    "/two",
                    files={
                        "avatar": ("a.png", b"a" * 101, "image/png"),
                        "document": ("d.pdf", b"d" * 10, "application/pdf"),
                    },
                )
                assert response.status_code == 422
                assert response.json()["detail"][0]["type"] == "file_too_large"
                assert response.json()["detail"][0]["loc"] == ["body", "avatar"]

    def test_form_struct_file_gets_the_global_limit(self):
        with _max_payload(MAX_PAYLOAD):
            api = BoltAPI()

            @api.post("/mixed")
            async def mixed(
                avatar: Annotated[UploadFile, File(max_size=100)],
                profile: Annotated[ProfileUpload, Form()],
            ):
                return {"avatar": avatar.size, "document": profile.document.size}

            with TestClient(api) as client:
                response = client.post(
                    "/mixed",
                    files={
                        "avatar": ("a.png", b"a" * 10, "image/png"),
                        "document": ("d.pdf", b"d" * 500, "application/pdf"),
                    },
                )
                assert response.status_code == 200, response.text
                assert response.json() == {"avatar": 10, "document": 500}
