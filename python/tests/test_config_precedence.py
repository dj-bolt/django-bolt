"""Check configuration precedence through public route registration."""

from __future__ import annotations

from itertools import product

import pytest

from django_bolt import BoltAPI, Router, action
from django_bolt.views import APIView, ViewSet

VALUES = (None, False, True)


def _route_meta(api, path):
    for method, route_path, handler_id, _ in api._routes:
        if method == "GET" and route_path == path:
            return api._handler_meta[handler_id]
    raise AssertionError(f"Missing route {path}")


@pytest.mark.parametrize("setting", ("include_in_schema", "validate_response"))
@pytest.mark.parametrize("style", ("view", "crud", "action"))
@pytest.mark.parametrize("handler,registration,cls,child_value,parent_value", tuple(product(VALUES, repeat=5)))
def test_handler_registration_class_precedence(setting, style, handler, registration, cls, child_value, parent_value):
    api = BoltAPI(**{setting: False})
    parent = Router(prefix="/p", **{setting: parent_value})
    child = Router(prefix="/c", **{setting: child_value})
    parent.include_router(child)

    async def method(self, request):
        return {}

    if style == "action":
        method = action(methods=["GET"], detail=False, path="custom", **{setting: handler})(method)
    else:
        setattr(method, setting, handler)
    base = APIView if style == "view" else ViewSet
    name = {"view": "get", "crud": "list", "action": "custom"}[style]
    view = type("Example", (base,), {setting: cls, name: method})
    register = child.view if style == "view" else child.viewset
    register("/items", **{setting: registration})(view)
    api.include_router(parent)

    path = "/p/c/items/custom" if style == "action" else "/p/c/items"
    expected = next(
        value for value in (handler, registration, cls, child_value, parent_value, False) if value is not None
    )
    actual = _route_meta(api, path)[setting]
    if setting == "include_in_schema" and actual is None:
        actual = api.include_in_schema
    assert actual is expected


@pytest.mark.parametrize("setting", ("include_in_schema", "validate_response"))
@pytest.mark.parametrize("api_value,parent_value,child_value", tuple(product(VALUES, repeat=3)))
def test_nested_router_precedence(setting, api_value, parent_value, child_value):
    api = BoltAPI(**({setting: api_value} if api_value is not None else {}))
    parent = Router(prefix="/p", **{setting: parent_value})
    child = Router(prefix="/c", **{setting: child_value})
    parent.include_router(child)

    @child.get("/items")
    async def items():
        return {}

    api.include_router(parent, prefix="/one")
    api.include_router(parent, prefix="/two")
    expected = next((value for value in (child_value, parent_value, api_value) if value is not None), None)
    for prefix in ("/one", "/two"):
        actual = _route_meta(api, prefix + "/p/c/items")[setting]
        if setting == "include_in_schema" and actual is None:
            actual = api.include_in_schema
            if actual is None:
                actual = True
            expected = True if expected is None else expected
        if setting == "validate_response" and expected is None:
            expected = True
        assert actual is expected


def test_action_method_attributes_override_action_options():
    api = BoltAPI()

    @api.viewset("/items", include_in_schema=True, validate_response=True)
    class Items(ViewSet):
        @action(methods=["GET"], detail=False, include_in_schema=True, validate_response=True)
        async def custom(self, request):
            return {}

        custom.fn.include_in_schema = False
        custom.fn.validate_response = False

    meta = _route_meta(api, "/items/custom")
    assert meta["include_in_schema"] is False
    assert meta["validate_response"] is False


def test_function_handler_attributes_override_registration():
    api = BoltAPI()

    async def items():
        return {}

    items.include_in_schema = False
    items.validate_response = True
    api.get("/items", include_in_schema=True, validate_response=False)(items)
    meta = _route_meta(api, "/items")
    assert meta["include_in_schema"] is False
    assert meta["validate_response"] is True
