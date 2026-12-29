"""Errors from tools, resources and prompts: ``ToolError``, logging and ``mask_error_details``."""

from __future__ import annotations

import logging

import msgspec
import pytest
from _helpers import initialize, parse_rpc, post_rpc
from bolt_mcp import MCP, ToolError, ToolResult, mount_mcp

from django_bolt import BoltAPI
from django_bolt.testing import TestClient

SECRET = "connection to db.internal:5432 refused"


def _server(**options):
    api = BoltAPI()
    mcp = MCP("errors-test", **options)

    @mcp.tool
    def no_invoice(invoice_id: int) -> dict:
        raise ToolError(f"No invoice {invoice_id}.")

    @mcp.tool
    def broken() -> dict:
        raise RuntimeError(SECRET)

    @mcp.resource("config://broken")
    def broken_resource() -> str:
        raise RuntimeError(SECRET)

    @mcp.prompt
    def broken_prompt() -> str:
        raise RuntimeError(SECRET)

    mount_mcp(api, mcp, path="/mcp")
    return api


def _post(client, method: str, params: dict) -> dict:
    _, session_id = initialize(client)
    return parse_rpc(post_rpc(client, method, params, session_id=session_id))


def _tool(client, name: str, arguments: dict) -> dict:
    return _post(client, "tools/call", {"name": name, "arguments": arguments})["result"]


@pytest.mark.parametrize("options", [{}, {"mask_error_details": False}], ids=["default", "unmasked"])
def test_tool_error_message_reaches_the_client_and_is_not_logged(options, caplog):
    with caplog.at_level(logging.ERROR), TestClient(_server(**options)) as client:
        result = _tool(client, "no_invoice", {"invoice_id": 7})
    assert result["isError"] is True
    assert result["content"][0]["text"] == "No invoice 7."
    assert not [r for r in caplog.records if r.name == "bolt_mcp._execute"]


def test_other_exception_is_logged_with_its_traceback(caplog):
    with caplog.at_level(logging.ERROR), TestClient(_server()) as client:
        _tool(client, "broken", {})
    (record,) = [r for r in caplog.records if r.name == "bolt_mcp._execute"]
    assert record.getMessage() == "MCP tool 'broken' failed"
    assert record.exc_info is not None
    assert SECRET in str(record.exc_info[1])


def test_other_exception_text_reaches_the_client_when_unmasked():
    with TestClient(_server(mask_error_details=False)) as client:
        result = _tool(client, "broken", {})
    assert result["isError"] is True
    assert result["content"][0]["text"] == SECRET


def test_tool_exception_text_is_masked_by_default():
    with TestClient(_server()) as client:
        result = _tool(client, "broken", {})
    assert result["isError"] is True
    assert result["content"][0]["text"] == "Tool 'broken' failed."
    assert SECRET not in str(result)


@pytest.mark.parametrize(
    ("method", "params", "masked"),
    [
        ("resources/read", {"uri": "config://broken"}, "Resource 'config://broken' failed."),
        ("prompts/get", {"name": "broken_prompt"}, "Prompt 'broken_prompt' failed."),
    ],
)
def test_resource_and_prompt_exceptions_are_logged_and_masked_by_default(method, params, masked, caplog):
    with caplog.at_level(logging.ERROR), TestClient(_server()) as client:
        body = _post(client, method, params)
    assert body["error"]["code"] == -32603
    assert body["error"]["message"] == masked
    assert SECRET not in str(body)
    (record,) = [r for r in caplog.records if r.name == "bolt_mcp._dispatch"]
    assert record.exc_info is not None


@pytest.mark.parametrize(
    ("method", "params"),
    [("resources/read", {"uri": "config://broken"}), ("prompts/get", {"name": "broken_prompt"})],
)
def test_resource_and_prompt_exception_text_is_kept_when_unmasked(method, params):
    with TestClient(_server(mask_error_details=False)) as client:
        body = _post(client, method, params)
    assert body["error"]["code"] == -32603
    assert body["error"]["message"] == f"MCP dispatch failed: RuntimeError: {SECRET}"


class _Upstream(msgspec.Struct):
    host: str

    def __post_init__(self):
        raise ValueError(SECRET)


class _BrokenArgument(msgspec.Struct):
    host: str

    def __post_init__(self):
        raise RuntimeError(SECRET)


class _Panic(BaseException):
    """An exception that is not an ``Exception``, such as the panic of a Rust extension."""


def _failing_messages():
    yield {"role": "user", "content": {"type": "text", "text": "hi"}}
    raise RuntimeError(SECRET)


def _late_failure_server(**options):
    """Components that fail after their function returns, or with an exception that Bolt could misread."""
    api = BoltAPI()
    mcp = MCP("late-errors-test", **options)

    @mcp.tool
    def lazy_meta() -> ToolResult:
        return ToolResult(content="ok", meta={"rows": _failing_messages()})

    @mcp.tool
    def broken_argument(target: _BrokenArgument) -> str:
        return target.host

    @mcp.tool
    async def panic_tool() -> dict:
        raise _Panic(SECRET)

    @mcp.resource("config://lazy")
    def lazy_resource():
        return _failing_messages()

    @mcp.resource("config://upstream")
    def upstream_resource() -> str:
        return msgspec.convert({"host": "db"}, _Upstream).host

    @mcp.prompt
    def lazy_prompt():
        return _failing_messages()

    mount_mcp(api, mcp, path="/mcp")
    return api


@pytest.mark.parametrize(
    ("method", "params", "masked"),
    [
        ("resources/read", {"uri": "config://lazy"}, "Resource 'config://lazy' failed."),
        ("resources/read", {"uri": "config://upstream"}, "Resource 'config://upstream' failed."),
        ("prompts/get", {"name": "lazy_prompt"}, "Prompt 'lazy_prompt' failed."),
        ("tools/call", {"name": "panic_tool", "arguments": {}}, "MCP dispatch failed"),
    ],
    ids=["resource-encoding", "resource-validation-error", "prompt-encoding", "base-exception"],
)
def test_late_exception_text_is_masked_by_default(method, params, masked):
    with TestClient(_late_failure_server()) as client:
        body = _post(client, method, params)
    assert body["error"]["code"] == -32603
    assert body["error"]["message"] == masked
    assert SECRET not in str(body)


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [("lazy_meta", {}), ("broken_argument", {"target": {"host": "db"}})],
    ids=["result-encoding", "argument-conversion"],
)
def test_exception_outside_the_tool_function_is_masked_and_logged(caplog, tool, arguments):
    with caplog.at_level(logging.ERROR), TestClient(_late_failure_server()) as client:
        result = _tool(client, tool, arguments)
    assert result["isError"] is True
    assert result["content"][0]["text"] == f"Tool '{tool}' failed."
    (record,) = [r for r in caplog.records if r.name == "bolt_mcp._execute"]
    assert SECRET in str(record.exc_info[1])


@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("resources/read", {"uri": "config://lazy"}),
        ("prompts/get", {"name": "lazy_prompt"}),
        ("tools/call", {"name": "lazy_meta", "arguments": {}}),
        ("tools/call", {"name": "broken_argument", "arguments": {"target": {"host": "db"}}}),
    ],
    ids=["resource-encoding", "prompt-encoding", "result-encoding", "argument-conversion"],
)
def test_late_exception_text_is_kept_when_unmasked(method, params):
    with TestClient(_late_failure_server(mask_error_details=False)) as client:
        body = _post(client, method, params)
    message = body["result"]["content"][0]["text"] if method == "tools/call" else body["error"]["message"]
    assert SECRET in message


def test_tool_middleware_that_returns_none_is_masked():
    api = BoltAPI()
    mcp = MCP("none-middleware")

    @mcp.tool
    def ping() -> str:
        return "pong"

    @mcp.tool_middleware
    async def forgets_the_result(call, call_next):
        await call_next()

    mount_mcp(api, mcp, path="/mcp")
    with TestClient(api) as client:
        result = _tool(client, "ping", {})
    assert result["isError"] is True
    assert result["content"][0]["text"] == "Tool 'ping' failed."


@pytest.mark.parametrize("options", [{}, {"mask_error_details": False}], ids=["default", "unmasked"])
@pytest.mark.parametrize("method", ["prompts/get", "tools/call"])
def test_invalid_dispatch_result_hides_rejected_values(method, options):
    api = BoltAPI()
    mcp = MCP("errors-test", **options)

    @mcp.prompt
    def invalid_prompt():
        return [{"role": "example-value", "content": {"type": "text", "text": "sample"}}]

    @mcp.tool
    def ping() -> str:
        return "pong"

    @mcp.tool_middleware
    async def invalid_content(call, call_next):
        return {"content": "example-value"}

    mount_mcp(api, mcp, path="/mcp")
    params = {"name": "invalid_prompt"} if method == "prompts/get" else {"name": "ping", "arguments": {}}
    with TestClient(api) as client:
        response = _post(client, method, params)
    assert response["error"]["code"] == -32603
    assert response["error"]["message"] == "MCP dispatch returned invalid result JSON"
    assert "example-value" not in str(response)
