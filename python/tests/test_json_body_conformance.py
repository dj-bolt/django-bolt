"""RFC 8259 conformance of the JSON request body, checked with JSONTestSuite.

The vectors are in ``tests/vectors/jsontestsuite/test_parsing`` (see the README there).
Each file goes to each body shape as the raw body of a POST request.

- ``y_`` files: the route must accept the body. The handler must get the value that ``json.loads`` gives.
- ``n_`` files: the route must reject the body with a 4xx status.
- ``i_`` files: the route can accept or reject the body, but must not fail with a 5xx status.

``KNOWN_DEVIATIONS`` records each case that does not do what the rules above say.
The test of a recorded case fails when the case starts to conform, as a strict xfail does.

A case in ``ISOLATED_FILES`` can stop the test process (a stack overflow in a worker thread).
A child pytest process runs such a case alone, and the parent reads its exit code.
"""

from __future__ import annotations

import json
import math
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Annotated, Any

import msgspec
import pytest

from django_bolt import BoltAPI
from django_bolt.params import Body
from django_bolt.testing import TestClient

VECTORS = Path(__file__).parent / "vectors" / "jsontestsuite" / "test_parsing"
FILES = sorted(path.name for path in VECTORS.glob("*.json"))
_REPO_ROOT = Path(__file__).resolve().parents[2]
# The child process sets this variable. It runs one case in the process and ignores KNOWN_DEVIATIONS.
_CHILD_ENV = "DJANGO_BOLT_JSON_CONFORMANCE_CHILD"
# Deeply nested files. A child process runs each of their cases.
ISOLATED_FILES = frozenset({"n_structure_100000_opening_arrays.json", "n_structure_open_array_object.json"})


class AnyObject(msgspec.Struct):
    """A Struct with no fields. msgspec skips each key of the object, so the skip parser reads the values."""


# Each shape is a route. The value is (path, the JSON types that the schema of the route accepts).
# `None` accepts each JSON value, so the parser alone decides.
SHAPES: dict[str, tuple[str, type | None]] = {
    "any": ("/any", None),
    "dict": ("/dict", dict),
    "struct": ("/struct", dict),
}

# (shape, file name) -> (the start of the deviation text, the reason).
# The start of the text keeps the kind of each deviation. A crash that becomes a 500 fails the test.
_INVALID_UTF8 = (
    "server error: status 500",
    "msgspec raises UnicodeDecodeError, not DecodeError, for invalid UTF-8 in a string it decodes."
    " The body extractor catches only msgspec.DecodeError, so the request fails with a 500.",
)
_STACK_OVERFLOW = (
    "test process stopped by SIGSEGV",
    "msgspec recurses on the C stack for each nesting level. On a worker thread, the stack overflows"
    " before the recursion limit of msgspec stops it, so the process stops.",
)
KNOWN_DEVIATIONS: dict[tuple[str, str], tuple[str, str]] = {
    ("any", "i_string_UTF-8_invalid_sequence.json"): _INVALID_UTF8,
    ("any", "i_string_UTF8_surrogate_U+D800.json"): _INVALID_UTF8,
    ("any", "i_string_invalid_utf-8.json"): _INVALID_UTF8,
    ("any", "i_string_iso_latin_1.json"): _INVALID_UTF8,
    ("any", "i_string_lone_utf8_continuation_byte.json"): _INVALID_UTF8,
    ("any", "i_string_not_in_unicode_range.json"): _INVALID_UTF8,
    ("any", "i_string_overlong_sequence_2_bytes.json"): _INVALID_UTF8,
    ("any", "i_string_overlong_sequence_6_bytes.json"): _INVALID_UTF8,
    ("any", "i_string_overlong_sequence_6_bytes_null.json"): _INVALID_UTF8,
    ("any", "i_string_truncated-utf-8.json"): _INVALID_UTF8,
    ("any", "n_object_lone_continuation_byte_in_key_and_trailing_comma.json"): _INVALID_UTF8,
    # The top-level value is an object, so the dict decoder reads the key and fails in the same way.
    ("dict", "n_object_lone_continuation_byte_in_key_and_trailing_comma.json"): _INVALID_UTF8,
    ("any", "n_structure_100000_opening_arrays.json"): _STACK_OVERFLOW,
    ("any", "n_structure_open_array_object.json"): _STACK_OVERFLOW,
}

_NOT_DECODED = object()


def _python_value(body: bytes) -> Any:
    """Return the value that `json.loads` gives, or `_NOT_DECODED` when it rejects the body."""
    try:
        return json.loads(body)
    except (ValueError, RecursionError):
        return _NOT_DECODED


def _same_value(left: Any, right: Any) -> bool:
    """Compare two decoded JSON values. Also compare the types, so that 1 and 1.0 are different."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return list(left) == list(right) and all(_same_value(left[k], right[k]) for k in left)
    if isinstance(left, list):
        return len(left) == len(right) and all(_same_value(a, b) for a, b in zip(left, right, strict=True))
    if isinstance(left, float) and math.isnan(left):
        return math.isnan(right)
    return left == right


@pytest.fixture(scope="module")
def conformance():
    """Yield a client and the list that holds the value each handler got."""
    received: list[Any] = []
    api = BoltAPI()

    @api.post("/any")
    def any_value(value: Annotated[Any, Body()]):
        received.append(value)
        return {"ok": True}

    @api.post("/dict")
    def dict_value(value: dict):
        received.append(value)
        return {"ok": True}

    @api.post("/struct")
    def struct_value(value: AnyObject):
        received.append(value)
        return {"ok": True}

    # A handler exception must give the 500 that a real client gets, not an exception in the test.
    with TestClient(api, raise_server_exceptions=False) as client:
        yield client, received


def _deviation(shape: str, name: str, client: TestClient, received: list[Any]) -> str | None:
    """Send one vector to one shape. Return a description of the deviation, or None when the result conforms."""
    path, accepted_type = SHAPES[shape]
    body = (VECTORS / name).read_bytes()
    received.clear()
    response = client.post(path, content=body, headers={"Content-Type": "application/json"})
    status = response.status_code
    outcome = f"status {status}, body {response.text[:300]!r}"

    if status >= 500:
        return f"server error: {outcome}"
    if name.startswith("n_"):
        return None if 400 <= status < 500 else f"accepted malformed JSON: {outcome}"
    if name.startswith("i_"):
        # Either side conforms. Print the side for the record (run with -s).
        print(f"{shape}/{name}: {'accept' if status < 300 else 'reject'} ({status})")
        return None

    expected = _python_value(body)
    if accepted_type is not None and expected is not _NOT_DECODED and type(expected) is not accepted_type:
        # The schema rejects this valid JSON value, so expect the 422 of a validation error.
        return None if status == 422 else f"schema did not reject a {type(expected).__name__}: {outcome}"
    if not 200 <= status < 300:
        return f"rejected valid JSON: {outcome}"
    if len(received) != 1:
        return f"handler got {len(received)} values"
    if accepted_type is None and expected is not _NOT_DECODED and not _same_value(received[0], expected):
        return f"value {received[0]!r} is not the json.loads value {expected!r}"
    return None


CASES = [pytest.param(shape, name, id=f"{shape}-{name}") for shape in SHAPES for name in FILES]


def test_vectors_are_present():
    """The suite has 318 files. A missing directory must not give an empty parametrization."""
    assert len(FILES) == 318
    assert {name[:2] for name in FILES} == {"y_", "n_", "i_"}


def test_known_deviations_name_real_cases():
    """Each recorded deviation names a shape and a vector file that exist."""
    for shape, name in KNOWN_DEVIATIONS:
        assert shape in SHAPES
        assert name in FILES


def _deviation_in_child(shape: str, name: str) -> str | None:
    """Run one case in a child pytest process. Return a description of the deviation, or None."""
    node = f"{Path(__file__).relative_to(_REPO_ROOT)}::test_json_body_conformance[{shape}-{name}]"
    env = {key: value for key, value in os.environ.items() if key != "PYTEST_ADDOPTS"}
    env[_CHILD_ENV] = "1"
    result = subprocess.run(
        [sys.executable, "-m", "pytest", node, "-p", "no:cacheprovider", "-q"],
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    if result.returncode == 0:
        return None
    if result.returncode < 0:
        return f"test process stopped by {signal.Signals(-result.returncode).name}"
    return f"child pytest exit code {result.returncode}: {result.stdout[-1500:]}"


@pytest.mark.parametrize(("shape", "name"), CASES)
def test_json_body_conformance(request, shape: str, name: str):
    if os.environ.get(_CHILD_ENV):
        client, received = request.getfixturevalue("conformance")
        deviation = _deviation(shape, name, client, received)
        assert deviation is None, f"{shape}/{name}: {deviation}"
        return
    if name in ISOLATED_FILES:
        deviation = _deviation_in_child(shape, name)
    else:
        client, received = request.getfixturevalue("conformance")
        deviation = _deviation(shape, name, client, received)
    if (shape, name) in KNOWN_DEVIATIONS:
        kind, reason = KNOWN_DEVIATIONS[(shape, name)]
        assert deviation is not None, f"{shape}/{name} conforms now. Remove it from KNOWN_DEVIATIONS: {reason}"
        assert deviation.startswith(kind), f"{shape}/{name}: the deviation changed. Expected {kind!r}, got {deviation}"
    else:
        assert deviation is None, f"{shape}/{name}: {deviation}"
