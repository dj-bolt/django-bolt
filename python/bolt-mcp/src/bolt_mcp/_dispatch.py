"""Python execution surface for the Rust MCP core.

Rust answers every catalog request itself and calls these async callables only
to *execute* tools, resources, and prompts. Each callable takes one payload
dict (built in Rust, every key always present) and returns wire-format result
JSON as ``bytes`` — or a tagged envelope:

- ``{"__inputRequired__": [{key, method, params}]}`` — an MRTR input point
  fired (2026-07-28 clients); Rust seals the requestState and builds the
  ``input_required`` result.
- ``{"__error__": {"kind": ..., "message": ...}}`` — a JSON-RPC-level error;
  Rust maps ``kind`` to the era-correct error code.
"""

from __future__ import annotations

import json
import logging
import math
import re
from collections.abc import Awaitable, Callable, Mapping
from functools import partial
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote

import msgspec

from django_bolt._json import decode as json_decode
from django_bolt._json import encode as json_encode
from django_bolt.auth.user_loader import LazyUser
from django_bolt.exceptions import HTTPException

from ._execute import RESULT_TYPE_COMPLETE, error_result, execute_tool, tool_failed
from .context import Context, _InputRequired
from .registry import JsonRpcError, PromptGet, ResourceRead, ToolCall

if TYPE_CHECKING:
    from .registry import ResourceDef, ResourceTemplateDef, ToolDef
    from .server import MCP

_KIND_METHOD = {"elicitation": "elicitation/create", "sampling": "sampling/createMessage"}
logger = logging.getLogger(__name__)


class _InvalidResourceUri(msgspec.ValidationError):
    """A ``{var}`` of a resource URI does not convert. A plain ``ValidationError`` comes from the resource function."""


def _set_user(request: Any, loaders: tuple[Any, ...]) -> None:
    """Give ``request.user`` the user of the principal, as the dispatch of a route does.

    ``loaders`` are the user loaders of the backends that ``auth_backend_index`` counts.
    With no user, ``request.user`` stays Django's ``AnonymousUser``.
    """
    auth_context = request.context
    if auth_context is None:
        return
    user_id = auth_context.get("user_id")
    index = auth_context.get("auth_backend_index")
    if not user_id or index is None:
        return
    user_loaders = loaders[index]
    if user_loaders is not None:
        request.user = LazyUser(user_loaders, user_id, auth_context)


async def _call_tool(
    tool: ToolDef, mcp: MCP, user_loaders: tuple[Any, ...], payload: dict[str, Any], raw: Any
) -> dict[str, Any]:
    try:
        args = msgspec.convert(raw or {}, tool.args_struct)
    except msgspec.ValidationError as exc:
        return error_result(f"Invalid arguments: {exc}")
    kwargs = msgspec.structs.asdict(args)
    # Rust builds the request only for a tool that takes it or a Context.
    request = payload["request"]
    if request is not None:
        _set_user(request, user_loaders)
        if tool.request_param is not None:
            kwargs[tool.request_param] = request
    if tool.ctx_param is not None:
        kwargs[tool.ctx_param] = Context(
            payload["ctx"],
            request=request,
            resolver=partial(_resolve_resource, mcp),
        )
    return await execute_tool(tool, kwargs, mask_error_details=mcp.mask_error_details)


def _request_meta(payload: dict[str, Any]) -> dict[str, Any]:
    raw = payload["meta_json"]
    meta = json_decode(raw) if raw else {}
    return meta if isinstance(meta, dict) else {}


async def _call_through_middleware(
    middleware: list[Any], call: Any, handler: Callable[[], Awaitable[dict[str, Any]]]
) -> dict[str, Any]:
    async def call_next(index: int) -> dict[str, Any]:
        if index == len(middleware):
            return await handler()
        return await middleware[index](call, partial(call_next, index + 1))

    return await call_next(0)


async def _run_tool(tool: ToolDef, mcp: MCP, user_loaders: tuple[Any, ...], payload: dict[str, Any]) -> bytes:
    if tool.revocation_check is not None and payload["auth"]:
        refused = await _revoked_token_refusal(tool, mcp, payload["auth"])
        if refused is not None:
            return refused
    raw = json_decode(payload["arguments_json"])
    call_tool = partial(_call_tool, tool, mcp, user_loaders, payload, raw)
    try:
        if mcp._tool_middleware:
            call = ToolCall(
                name=tool.name,
                arguments=raw,
                meta=_request_meta(payload),
                principal=payload["auth"] or {},
            )
            result = await _call_through_middleware(mcp._tool_middleware, call, call_tool)
            # A middleware can build its own result. 2026-07-28 clients need resultType.
            result.setdefault("resultType", RESULT_TYPE_COMPLETE)
        else:
            result = await call_tool()
        # The encoder can run code of the result, such as a generator.
        return json_encode(result)
    except _InputRequired as pending:
        return json_encode(
            {
                "__inputRequired__": [
                    {
                        "key": pending.key,
                        "method": _KIND_METHOD[pending.kind],
                        "params": pending.params,
                    }
                ]
            }
        )
    except Exception as exc:
        return json_encode(tool_failed(tool, exc, mask_error_details=mcp.mask_error_details))


async def _revoked_token_refusal(tool: ToolDef, mcp: MCP, auth: dict[str, Any]) -> bytes | None:
    """Run the revocation check of an exposed route. Return the refusal, or None when the token is valid.

    ``auth`` is the principal from the auth of the route. It has the backend index and the claims that HTTP reads.
    A revoked token gets the refusal of the other route checks. A store error gives an error result.
    """
    try:
        await tool.revocation_check(auth)
    except HTTPException:
        return json_encode(error_result(f"Permission denied for tool '{tool.name}'"))
    except Exception as exc:
        return json_encode(tool_failed(tool, exc, mask_error_details=mcp.mask_error_details))
    return None


def tool_entry(mcp: MCP, tool: ToolDef, mount_user_loaders: tuple[Any, ...]) -> dict[str, Any]:
    """The per-tool config dict Rust stores in its registry.

    ``mount_user_loaders`` are the user loaders of the auth backends of the mount.
    """
    # The principal of an exposed route comes from the auth of the route, else from the mount.
    user_loaders = tool.user_loaders if tool.route_auth is not None else mount_user_loaders
    return {
        "dispatch": partial(_run_tool, tool, mcp, user_loaders),
        "needs_context": tool.ctx_param is not None,
        "needs_request": tool.request_param is not None or tool.ctx_param is not None,
        "guards": [g.to_metadata() for g in tool.guards],
        "route_auth": tool.route_auth,
        "task": tool.task,
    }


async def _invoke(fn: Any, is_async: bool, /, **kwargs: Any) -> Any:
    return await fn(**kwargs) if is_async else fn(**kwargs)


async def _resolve_resource(mcp: MCP, uri: str) -> tuple[str, str, dict[str, Any] | None]:
    """Resolve a URI to ``(text, mime_type, meta)``: static resources, then templates.

    Raises ``LookupError`` for no match and ``_InvalidResourceUri`` when a
    template matches but its ``{vars}`` don't coerce to the handler's types.
    Shared by ``resources/read`` and ``Context.read_resource``.
    """
    resource: ResourceDef | None = mcp._resources.get(uri)
    if resource is not None:
        return await _invoke(resource.fn, resource.is_async), resource.mime_type, resource.meta
    tmpl: ResourceTemplateDef
    for tmpl in mcp._resource_templates.values():
        match = tmpl.pattern.match(uri)
        if match is None:
            continue
        raw = {k: unquote(v) for k, v in match.groupdict().items()}
        try:
            args = msgspec.convert(raw, tmpl.args_struct, strict=False)
        except msgspec.ValidationError as exc:
            raise _InvalidResourceUri(str(exc)) from None
        kwargs = msgspec.structs.asdict(args)
        return await _invoke(tmpl.fn, tmpl.is_async, **kwargs), tmpl.mime_type, tmpl.meta
    raise LookupError(uri)


def _error(kind: str, message: str) -> bytes:
    return json_encode({"__error__": {"kind": kind, "message": message}})


def _handler_failed(mcp: MCP, component: str, name: str, exc: Exception) -> bytes:
    """Log an exception of a resource or prompt, or of its middleware, and build its JSON-RPC internal error."""
    logger.exception("MCP %s %r failed", component, name)
    if mcp.mask_error_details:
        return _error("internal_error", f"{component.capitalize()} {name!r} failed.")
    return _error("internal_error", f"MCP dispatch failed: {type(exc).__name__}: {exc}")


async def _dispatch(
    mcp: MCP,
    component: str,
    name: str,
    middleware: list[Any],
    call: Any,
    handler: Callable[[], Awaitable[dict[str, Any]]],
) -> bytes:
    try:
        if middleware:
            result = await _call_through_middleware(middleware, call, handler)
        else:
            result = await handler()
        # The encoder can run code of the result, such as a generator.
        return json_encode(result)
    except JsonRpcError as exc:
        # An intentional error for the client: never masked.
        return _error(exc.kind, exc.message)
    except Exception as exc:
        return _handler_failed(mcp, component, name, exc)


async def _read_resource_result(mcp: MCP, uri: str) -> dict[str, Any]:
    try:
        text, mime_type, meta = await _resolve_resource(mcp, uri)
    except LookupError:
        raise JsonRpcError(f"Unknown resource: {uri!r}", kind="resource_not_found") from None
    except _InvalidResourceUri as exc:
        raise JsonRpcError(f"Invalid resource URI {uri!r}: {exc}") from None
    content: dict[str, Any] = {"uri": uri, "mimeType": mime_type, "text": text}
    if meta is not None:
        content["_meta"] = meta
    return {"contents": [content], "resultType": RESULT_TYPE_COMPLETE}


async def _read_resource(mcp: MCP, payload: dict[str, Any]) -> bytes:
    uri = payload["uri"]
    read = None
    if mcp._resource_middleware:
        read = ResourceRead(uri=uri, meta=_request_meta(payload), principal=payload["auth"] or {})
    return await _dispatch(
        mcp, "resource", uri, mcp._resource_middleware, read, partial(_read_resource_result, mcp, uri)
    )


def resource_dispatch(mcp: MCP) -> Any:
    return partial(_read_resource, mcp)


async def _get_prompt_result(mcp: MCP, name: str, raw: Any) -> dict[str, Any]:
    prompt = mcp._prompts.get(name)
    if prompt is None:
        raise JsonRpcError(f"Unknown prompt: {name!r}")
    try:
        args = msgspec.convert(raw or {}, prompt.args_struct)
    except msgspec.ValidationError as exc:
        raise JsonRpcError(f"Invalid arguments: {exc}") from None
    kwargs = msgspec.structs.asdict(args)
    rendered = await _invoke(prompt.fn, prompt.is_async, **kwargs)
    if isinstance(rendered, str):
        messages = [{"role": "user", "content": {"type": "text", "text": rendered}}]
    else:
        messages = rendered
    result: dict[str, Any] = {"messages": messages, "resultType": RESULT_TYPE_COMPLETE}
    if prompt.description:
        result["description"] = prompt.description
    return result


async def _get_prompt(mcp: MCP, payload: dict[str, Any]) -> bytes:
    name = payload["name"]
    raw = json_decode(payload["arguments_json"])
    get = None
    if mcp._prompt_middleware:
        get = PromptGet(name=name, arguments=raw, meta=_request_meta(payload), principal=payload["auth"] or {})
    return await _dispatch(
        mcp, "prompt", name, mcp._prompt_middleware, get, partial(_get_prompt_result, mcp, name, raw)
    )


def prompt_dispatch(mcp: MCP) -> Any:
    return partial(_get_prompt, mcp)


# A 309-digit integer can exceed the range of a JSON number in the Rust guard evaluator.
_LONG_DIGITS = re.compile(rb"[0-9]{309}")


def _guard_integer(text: str) -> int | None:
    return int(text) if math.isfinite(float(text)) else None


def _guard_claims_json(claims: Mapping[str, Any]) -> str:
    encoded = json_encode(claims)
    if len(encoded) >= 309 and _LONG_DIGITS.search(encoded):
        # Keep the original claims for the verifier. Expose unsupported integers as null to guards.
        encoded = json_encode(json.loads(encoded, parse_int=_guard_integer))
    return encoded.decode()


def make_verify_token(oauth_resource: Any) -> Any:
    """Adapt a ``ProtectedResource`` to the flat principal contract Rust expects.

    Returns ``None`` for invalid tokens or insufficient scope; otherwise a dict
    with every key present: user_id / is_staff / is_superuser / permissions /
    claims_json / backend.
    """

    def verify(token: str) -> dict[str, Any] | None:
        claims = oauth_resource.token_verifier(token) if oauth_resource.token_verifier else None
        if not isinstance(claims, Mapping):
            return None
        if oauth_resource.required_scopes:
            raw_scope = claims.get("scope")
            if raw_scope is None:
                raw_scope = claims.get("scp")
            if isinstance(raw_scope, str):
                granted = set(raw_scope.split())
            elif isinstance(raw_scope, (list, tuple)) and all(isinstance(scope, str) for scope in raw_scope):
                granted = set(raw_scope)
            else:
                return None
            if not granted.issuperset(oauth_resource.required_scopes):
                return None
        # As for a token on a route: `sub` must be a string, and a claim
        # grants only in its exact form. Rust reads the other claims.
        user_id = claims.get("sub")
        if user_id is not None and not isinstance(user_id, str):
            return None
        if "sub" in claims and user_id is None:
            # A null `sub` is a missing `sub`. Rust reads a typed claim of null as malformed.
            claims = {name: value for name, value in claims.items() if name != "sub"}
        permissions = claims.get("permissions")
        if not (isinstance(permissions, (list, tuple)) and all(isinstance(name, str) for name in permissions)):
            permissions = []
        claims_json: str | None = None
        try:
            claims_json = _guard_claims_json(claims)
        except Exception:
            logger.exception("Failed to encode OAuth token claims")
        return {
            "user_id": user_id,
            "is_staff": claims.get("is_staff") is True,
            "is_superuser": claims.get("is_superuser") is True,
            "permissions": list(permissions),
            "claims_json": claims_json,
            "backend": "oauth",
        }

    return verify
