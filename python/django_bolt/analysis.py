"""
Static analysis module for handler functions.

Performs AST-based analysis of handler source code to detect:
- Django ORM usage patterns
- Blocking I/O operations

This enables compile-time optimization decisions (e.g., running sync handlers
with ORM usage in a thread pool).
"""

from __future__ import annotations

import ast
import dis
import inspect
import sys
import textwrap
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .typing import REQUEST_PARAM_NAMES

__all__ = [
    "DependencyNeeds",
    "HandlerAnalysis",
    "analyze_dependency_tree",
    "analyze_handler",
    "annotation_globals",
    "resolve_introspection_target",
]


# Opcodes that let an `async def` genuinely suspend. `await` emits
# GET_AWAITABLE, but `async for` and async comprehensions emit only
# GET_AITER/GET_ANEXT (+ END_ASYNC_FOR) — no GET_AWAITABLE — so
# trivially-async detection must treat those as suspension points too.
_ASYNC_SUSPEND_OPNAMES = frozenset({"GET_AWAITABLE", "GET_AITER", "GET_ANEXT", "END_ASYNC_FOR"})


def _never_suspends(fn: Callable) -> bool:
    """Return whether one ``send(None)`` runs a coroutine of ``fn`` to its end.

    Only an ``async def`` with no opcode that can suspend does that. A sync
    function can return a coroutine that suspends, for example a wrapper that
    ``inspect.markcoroutinefunction`` marks. A ``sync_to_async`` wrapper has no code.
    """
    code = getattr(fn, "__code__", None)
    if code is None or not code.co_flags & inspect.CO_COROUTINE:
        return False
    return not any(i.opname in _ASYNC_SUSPEND_OPNAMES for i in dis.get_instructions(code))


def resolve_introspection_target(fn: Any) -> Any:
    """Return a form of ``fn`` that ``inspect.getsource`` / ``get_type_hints`` can handle.

    Class-callable instances (``Depends(Backend(...))``) are routed to their
    ``__call__`` method so downstream introspection works.

    Every other object gets the ``__call__`` of its type. For a callable in C,
    such as ``functools.partial``, that is a slot wrapper. ``inspect.getsource``
    raises for a slot wrapper, and ``get_type_hints`` gives ``{}``.
    """
    if inspect.isfunction(fn) or inspect.ismethod(fn) or inspect.isclass(fn) or inspect.ismodule(fn):
        return fn
    # The metaclass has a __call__, so the lookup always finds one.
    return inspect.getattr_static(type(fn), "__call__")


def annotation_globals(fn: Any) -> dict[str, Any]:
    """Return the globals that resolve the string annotations of ``fn``.

    These are the globals of the function, as for ``typing.get_type_hints``.
    A wrapper with ``__wrapped__`` gives the globals of the function that it
    wraps, because its annotations come from there. Bolt sets ``__wrapped__``
    on each wrapper that it makes. ``functools.wraps`` and ``sync_to_async``
    do the same.

    ``fn.__module__`` is not a safe source. It can name a module that is not
    in ``sys.modules``, or a module that did not define the function. A
    callable object gives the globals of its ``__call__``. Only an object with
    no globals at all, such as a class, uses the dict of its module.
    """
    target = inspect.unwrap(fn)
    for candidate in (target, resolve_introspection_target(target)):
        globalns = getattr(candidate, "__globals__", None)
        if globalns is not None:
            return globalns
    module = sys.modules.get(getattr(fn, "__module__", None) or "")
    return {} if module is None else module.__dict__


@dataclass
class DependencyNeeds:
    """Request-component needs aggregated across a handler's Depends() tree."""

    needs_body: bool = False
    needs_query: bool = False
    needs_headers: bool = False
    needs_cookies: bool = False
    streams_body: bool = False
    """Whether a dependency reads request.stream()"""
    reads_body: bool = False
    """Whether the source of a dependency has a read of request.body"""
    stream_readers: list[dict[str, Any]] = field(default_factory=list)
    """The bindings of the dependencies that call request.stream(), or that give
    the request to other code, which can call it."""

    def set_all(self) -> None:
        self.needs_body = True
        self.needs_query = True
        self.needs_headers = True
        self.needs_cookies = True


# Django ORM manager attributes
ORM_MANAGER_ATTRS = frozenset(
    {
        "objects",
        "_default_manager",
        "_base_manager",
    }
)

# Sync ORM methods on QuerySet/Manager (blocking)
SYNC_ORM_METHODS = frozenset(
    {
        # QuerySet evaluation (blocking)
        "all",
        "filter",
        "exclude",
        "get",
        "first",
        "last",
        "earliest",
        "latest",
        "create",
        "get_or_create",
        "update_or_create",
        "bulk_create",
        "bulk_update",
        "update",
        "delete",
        "count",
        "exists",
        "aggregate",
        "annotate",
        "values",
        "values_list",
        "distinct",
        "order_by",
        "select_related",
        "prefetch_related",
        "only",
        "defer",
        "using",
        "raw",
        "extra",
    }
)

# Model instance methods that hit the database (blocking)
# These are detected separately since they're called on model instances, not managers
MODEL_INSTANCE_METHODS = frozenset(
    {
        "save",
        "delete",
        "refresh_from_db",
        "full_clean",
        "clean",
        "validate_unique",
    }
)

# Async model instance methods (Django 4.1+)
ASYNC_MODEL_INSTANCE_METHODS = frozenset(
    {
        "asave",
        "adelete",
        "arefresh_from_db",
    }
)

# Async ORM methods on QuerySet/Manager (Django 4.1+)
ASYNC_ORM_METHODS = frozenset(
    {
        "aget",
        "afirst",
        "alast",
        "aearliest",
        "alatest",
        "acreate",
        "aget_or_create",
        "aupdate_or_create",
        "abulk_create",
        "abulk_update",
        "aupdate",
        "adelete",
        "acount",
        "aexists",
        "aaggregate",
        "ain_bulk",
        "aiterator",
        "acontains",
        "aexplain",
    }
)

# QuerySet iteration patterns (blocking when used synchronously)
QUERYSET_ITERATION_PATTERNS = frozenset(
    {
        "__iter__",
        "__len__",
        "__bool__",
        "__getitem__",
    }
)

# Blocking I/O operations
BLOCKING_IO_FUNCTIONS = frozenset(
    {
        # File operations
        "open",
        "read",
        "write",
        "close",
        # Network
        "urlopen",
        "request",
        "get",
        "post",
        "put",
        "patch",
        "delete",
        # Time
        "sleep",
        # Subprocess
        "run",
        "call",
        "check_output",
        "check_call",
        "Popen",
    }
)

# Blocking I/O modules
BLOCKING_IO_MODULES = frozenset(
    {
        "requests",
        "urllib.request",
        "urllib3",
        "httpx",  # sync client
        "socket",
        "subprocess",
        "os",
        "io",
        "time",
    }
)


@dataclass
class HandlerAnalysis:
    """
    Result of static analysis on a handler function.

    Contains information about ORM usage and blocking operations
    to determine if sync handlers should run in a thread pool.
    """

    # ORM detection
    uses_orm: bool = False
    """Whether handler accesses Django ORM"""

    orm_operations: set[str] = field(default_factory=set)
    """Set of ORM operations detected (e.g., {'filter', 'get', 'all'})"""

    # Blocking I/O detection
    has_blocking_io: bool = False
    """Whether handler has potential blocking I/O calls"""

    blocking_operations: set[str] = field(default_factory=set)
    """Set of blocking operations detected"""

    # Request component access detection
    request_needs_body: bool = False
    """Whether the handler reads request.body"""

    request_streams_body: bool = False
    """Whether the handler reads request.stream()"""

    request_reads_body: bool = False
    """Whether the source has a read of request.body. A request that the
    handler hands on sets only request_needs_body."""

    request_handed_on: bool = False
    """Whether the handler gives the request to other code, which can read any part of it"""

    request_needs_query: bool = False
    """Whether the handler reads request.query or query-derived helpers"""

    request_needs_headers: bool = False
    """Whether the handler reads request.headers or header-derived helpers"""

    request_needs_cookies: bool = False
    """Whether the handler reads request.cookies"""

    # Analysis metadata
    analysis_failed: bool = False
    """Whether AST analysis failed (e.g., couldn't get source)"""

    failure_reason: str | None = None
    """Reason for analysis failure if any"""

    @property
    def is_blocking(self) -> bool:
        """Whether handler is likely to block (any ORM usage or blocking I/O)."""
        return self.uses_orm or self.has_blocking_io


# Names that django.db exports for database connections.
DB_CONNECTION_NAMES = frozenset(("connection", "connections"))


def _dotted_name(node: ast.AST) -> str | None:
    """Return ``a.b.c`` for a chain of attributes on a name, or None for other nodes."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    parts.append(node.id)
    return ".".join(reversed(parts))


class OrmVisitor(ast.NodeVisitor):
    """
    AST visitor that detects Django ORM usage, blocking I/O and the request
    parts that a function reads.

    ORM usage:
    - a manager attribute (``.objects``) or a raw cursor of ``connection``
    - a QuerySet method (``filter``, ``aget``) on a chain through a manager,
      such as ``User.objects.filter(...).first()``. A chain that does not go
      through a manager (``dict.get()``) is not ORM work.
    - a model instance method (``save``, ``adelete``)
    - a loop or a comprehension over a QuerySet method (``qs.filter()``)
    """

    def __init__(self, request_param_names: set[str] | None = None) -> None:
        self.analysis = HandlerAnalysis()
        self.request_param_names = request_param_names or set()
        self.self_is_view = True

    def _is_request_name(self, node: ast.AST) -> bool:
        return isinstance(node, ast.Name) and node.id in self.request_param_names

    def _visit_nested_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda) -> None:
        """Visit a function in the handler. Its own parameters hide the names of the handler."""
        args = node.args
        # The defaults, the annotations and the decorators run in the outer scope.
        for outer in (args, getattr(node, "returns", None), *getattr(node, "decorator_list", ())):
            if outer is not None:
                self.visit(outer)
        positional = (*args.posonlyargs, *args.args)
        own = {arg.arg for arg in (*positional, *args.kwonlyargs, args.vararg, args.kwarg) if arg is not None}
        # A parameter whose default is the request, as in ``request=request``, is the request.
        with_default = (
            *zip(positional[::-1], args.defaults[::-1], strict=False),
            *zip(args.kwonlyargs, args.kw_defaults, strict=True),
        )
        captured = {arg.arg for arg, default in with_default if default is not None and self._is_request(default)}
        outer_names = self.request_param_names, self.self_is_view
        self.request_param_names = (self.request_param_names - own) | captured
        self.self_is_view = self.self_is_view and "self" not in own
        for inner in [node.body] if isinstance(node, ast.Lambda) else node.body:
            self.visit(inner)
        self.request_param_names, self.self_is_view = outer_names

    visit_FunctionDef = visit_AsyncFunctionDef = visit_Lambda = _visit_nested_function

    def _is_request(self, node: ast.AST) -> bool:
        """Whether ``node`` is the request. A class-based view has it in ``self.request`` too."""
        return self._is_request_name(node) or (self.self_is_view and _dotted_name(node) == "self.request")

    def _mark_request_component_attr(self, attr_name: str) -> None:
        if attr_name == "body":
            self.analysis.request_needs_body = True
        elif attr_name == "query":
            self.analysis.request_needs_query = True
        elif attr_name == "headers":
            self.analysis.request_needs_headers = True
        elif attr_name in {"cookies", "raw_cookies"}:
            self.analysis.request_needs_cookies = True
        elif attr_name == "META":
            self.analysis.request_needs_headers = True
            self.analysis.request_needs_query = True
        elif attr_name == "get_full_path":
            self.analysis.request_needs_query = True
        elif attr_name in {"build_absolute_uri", "scheme", "is_secure"}:
            # These read META, as the "META" branch above.
            self.analysis.request_needs_headers = True
            self.analysis.request_needs_query = True
        elif attr_name not in {"stream", "method", "path", "params", "context", "state", "user", "auser"}:
            # Unknown methods and descriptors can read any request component.
            self._mark_all_request_components()

    def _mark_all_request_components(self) -> None:
        for attr_name in ("body", "query", "headers", "cookies"):
            self._mark_request_component_attr(attr_name)

    def _mark_request_component_key(self, key: str) -> None:
        # Of the request parts, request.get(key) and request[key] serve only
        # these. Another key, such as "META", gives the default or a KeyError.
        if key in ("body", "query", "headers", "cookies"):
            self._mark_request_component_attr(key)

    def _mark_body_key(self, key: ast.AST) -> None:
        if isinstance(key, ast.Constant) and key.value == "body":
            self.analysis.request_reads_body = True

    def _check_for_objects_chain(self, node: ast.AST) -> bool:
        """Return whether ``node`` reaches a manager through attributes and calls.

        For example ``User.objects.filter`` and ``User.objects.filter(...).first``.
        """
        current = node
        while True:
            if isinstance(current, ast.Attribute):
                if current.attr in ORM_MANAGER_ATTRS:
                    return True
                current = current.value
            elif isinstance(current, ast.Call):
                current = current.func
            else:
                return False

    def _check_queryset_iteration(self, iterable: ast.AST, kind: str) -> None:
        """Mark a loop or a comprehension over a QuerySet method, such as ``qs.filter()``."""
        if isinstance(iterable, ast.Call) and isinstance(iterable.func, ast.Attribute):
            method_name = iterable.func.attr
            if method_name in SYNC_ORM_METHODS or method_name in ASYNC_ORM_METHODS:
                self.analysis.uses_orm = True
                self.analysis.orm_operations.add(f"{kind}_{method_name}")

    def visit_Attribute(self, node: ast.Attribute) -> None:
        """Detect attribute access patterns like Model.objects.filter()."""
        attr_name = node.attr

        reads_request = self._is_request_name(node.value)
        if reads_request:
            self._mark_request_component_attr(attr_name)
        if self._is_request(node.value):
            if attr_name == "stream":
                self.analysis.request_streams_body = True
            elif attr_name == "body":
                self.analysis.request_reads_body = True

        # Check for .objects manager access
        if attr_name in ORM_MANAGER_ATTRS:
            self.analysis.uses_orm = True

        # A raw cursor is blocking database work too: connection.cursor() and
        # connections["alias"].cursor().
        if attr_name == "cursor":
            owner = node.value.value if isinstance(node.value, ast.Subscript) else node.value
            if isinstance(owner, ast.Name) and owner.id in DB_CONNECTION_NAMES:
                self.analysis.uses_orm = True
                self.analysis.orm_operations.add("cursor")

        # A QuerySet method counts only on a chain through a manager. This
        # reduces false positives like dict.get(). The manager attribute of
        # the chain sets uses_orm when the visitor gets to it.
        if (attr_name in SYNC_ORM_METHODS or attr_name in ASYNC_ORM_METHODS) and self._check_for_objects_chain(node):
            self.analysis.orm_operations.add(attr_name)

        # Check for model instance methods (save, delete, etc.)
        # These are called on model instances, not managers
        if attr_name in MODEL_INSTANCE_METHODS or attr_name in ASYNC_MODEL_INSTANCE_METHODS:
            self.analysis.uses_orm = True
            self.analysis.orm_operations.add(attr_name)

        # Continue visiting children. A request receiver is a read, not a hand-on.
        if not reads_request:
            self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        """Mark every request part when the request goes anywhere but a read.

        A request handed on (to a callable, another name, a container or an
        attribute) can be read where this analysis does not look.
        """
        if isinstance(node.ctx, ast.Load) and node.id in self.request_param_names:
            self._mark_all_request_components()
            self.analysis.request_handed_on = True

    def visit_Call(self, node: ast.Call) -> None:
        """Detect function calls that might be blocking."""
        if (
            isinstance(node.func, ast.Attribute)
            and node.func.attr in ("get", "setdefault")
            and node.args
            and self._is_request(node.func.value)
        ):
            self._mark_body_key(node.args[0])
        if isinstance(node.func, ast.Attribute) and self._is_request_name(node.func.value) and node.func.attr == "get":
            if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                self._mark_request_component_key(node.args[0].value)
            else:
                self._mark_all_request_components()
            for argument in (*node.args, *node.keywords):
                self.visit(argument)
            return
        # Check for direct blocking function calls
        if isinstance(node.func, ast.Name):
            func_name = node.func.id
            if func_name in BLOCKING_IO_FUNCTIONS:
                self.analysis.has_blocking_io = True
                self.analysis.blocking_operations.add(func_name)

        # Check for method calls on blocking modules
        elif isinstance(node.func, ast.Attribute):
            # visit_Attribute marks a request method, such as get_full_path().

            # e.g., requests.get(), time.sleep(), urllib.request.urlopen()
            module_name = _dotted_name(node.func.value)
            if module_name in BLOCKING_IO_MODULES:
                self.analysis.has_blocking_io = True
                self.analysis.blocking_operations.add(f"{module_name}.{node.func.attr}")

        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        """Detect request['headers'] style access."""
        if self._is_request(node.value):
            self._mark_body_key(node.slice)
        if self._is_request_name(node.value):
            if isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str):
                self._mark_request_component_key(node.slice.value)
            else:
                # A key known only at run time can name any part.
                self._mark_all_request_components()
            # A request receiver is a read, not a hand-on.
            self.visit(node.slice)
            return

        self.generic_visit(node)

    def visit_For(self, node: ast.For | ast.AsyncFor) -> None:
        """Detect iteration over QuerySets (blocking): for user in qs.filter(...)."""
        self._check_queryset_iteration(node.iter, "iterate")
        self.generic_visit(node)

    visit_AsyncFor = visit_For

    def visit_comprehension(self, node: ast.comprehension) -> None:
        """Detect a list, set, dict or generator comprehension over a QuerySet."""
        self._check_queryset_iteration(node.iter, "comprehension")
        self.generic_visit(node)


def analyze_handler(
    fn: Callable[..., Any],
    request_param_names: set[str] | None = None,
) -> HandlerAnalysis:
    """
    Analyze a handler function for ORM usage and blocking operations.

    Uses AST parsing to statically analyze the handler source code
    and detect patterns that would block the event loop.

    Args:
        fn: The handler function to analyze
        request_param_names: The parameters of ``fn`` that get the request

    Returns:
        HandlerAnalysis with detected patterns
    """
    analysis = HandlerAnalysis()

    visitor = OrmVisitor(request_param_names=request_param_names)
    target = _unwrap(resolve_introspection_target(_unwrap(fn, visitor)), visitor)
    # A call of a class runs its __init__, which can come from a base class.
    if inspect.isclass(target):
        # A metaclass __call__ and a __new__ run before __init__. The analysis
        # reads __init__ only, so it cannot see what they read.
        if type(target).__call__ is not type.__call__ or any("__new__" in vars(base) for base in target.__mro__[:-1]):
            analysis.analysis_failed = True
            analysis.failure_reason = f"{target.__name__} runs a __new__ or a metaclass __call__ before __init__"
            return analysis
        target = _unwrap(target.__init__, visitor)

    # Try to get source code
    try:
        source = inspect.getsource(target)
    except (OSError, TypeError) as e:
        # Can't get source (e.g., built-in, C extension, or lambda)
        analysis.analysis_failed = True
        analysis.failure_reason = f"Could not get source: {e}"
        return analysis

    # Dedent source code (handles indented methods)
    source = textwrap.dedent(source)

    # Parse AST
    try:
        tree = ast.parse(source)
    except SyntaxError as e:
        analysis.analysis_failed = True
        analysis.failure_reason = f"Syntax error parsing source: {e}"
        return analysis

    name = target.__code__.co_name
    definition = _find_definition(tree, name)
    if definition is None:
        analysis.analysis_failed = True
        analysis.failure_reason = f"Could not find one definition of {name} in its source"
        return analysis

    # Analyze only the body, not the decorators. A decorator name such as
    # @api.delete("/m") is not an ORM call.
    if isinstance(definition, ast.Lambda):
        visitor.visit(definition.body)
    else:
        for stmt in definition.body:
            visitor.visit(stmt)

    return visitor.analysis


def _unwrap(fn: Any, visitor: OrmVisitor) -> Any:
    """Return the function under the wrappers of ``fn``.

    A wrapper (a function with ``__wrapped__``) gets the request before the
    function that it wraps. It can read any part, so mark every part.
    """
    target = inspect.unwrap(fn)
    if target is not fn:
        visitor._mark_all_request_components()
    return target


def _find_definition(tree: ast.AST, name: str) -> ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda | None:
    """Return the definition named ``name`` in ``tree``.

    The source of a lambda is its whole line, so it must hold one lambda only.
    Otherwise this cannot tell which lambda the handler is, and returns None.
    """
    if name == "<lambda>":
        lambdas = [node for node in ast.walk(tree) if isinstance(node, ast.Lambda)]
        return lambdas[0] if len(lambdas) == 1 else None
    return next(
        (
            node
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name
        ),
        None,
    )


def _dep_request_param_names(dep_meta: dict[str, Any]) -> set[str]:
    """Return the set of parameter names that receive the raw request object."""
    # compile_binder always sets mode, sig and fields.
    if dep_meta["mode"] == "request_only":
        return {p.name for p in dep_meta["sig"].parameters.values() if p.name in REQUEST_PARAM_NAMES}
    return {f.name for f in dep_meta["fields"] if f.source == "request"}


def analyze_dependency_tree(
    meta: dict[str, Any],
    compile_dep_fn: Callable[[Callable[..., Any]], dict[str, Any]],
) -> DependencyNeeds:
    """Recursively analyze a handler's Depends targets for request-component access.

    Walks every field in ``meta["fields"]`` that is a Depends-backed field,
    compiles its own parameter binder (via ``compile_dep_fn``), and aggregates
    the request components (body/query/headers/cookies) that any dep reads —
    either through a typed parameter (Query/Header/Cookie/Body/Form/File) or by
    touching ``request.query`` / ``request.headers`` / ``request.body`` /
    ``request.cookies`` inside its body.

    Without this, static AST analysis would stop at the handler boundary,
    causing Rust to skip request-component parsing even though a dep needs it.

    Args:
        meta: Handler metadata (must have ``fields`` list already populated).
        compile_dep_fn: Callable that returns a dep's compiled HandlerMetadata.
            Responsible for caching so repeated deps aren't recompiled.

    Returns:
        DependencyNeeds aggregated across the whole dep subtree.
    """
    result = DependencyNeeds()
    _walk_dep_tree(meta, compile_dep_fn, result, visited=set())
    return result


def _walk_dep_tree(
    meta: dict[str, Any],
    compile_dep_fn: Callable[[Callable[..., Any]], dict[str, Any]],
    acc: DependencyNeeds,
    visited: set[int],
) -> None:
    for dep_field in meta["fields"]:
        if dep_field.source != "dependency":
            continue
        # A bare Depends() has no callable. compile_dep_fn raises for it below.
        dep_fn = dep_field.dependency.dependency
        dep_id = id(dep_fn)
        if dep_id in visited:
            continue
        visited.add(dep_id)

        try:
            dep_meta = compile_dep_fn(dep_fn)
        except Exception:
            # Unknown introspection failure — assume the dep needs every component.
            acc.set_all()
            continue

        # A request_only dependency has no needs_* flags.
        acc.needs_body |= bool(dep_meta.get("needs_body"))
        acc.needs_query |= bool(dep_meta.get("needs_query"))
        acc.needs_headers |= bool(dep_meta.get("needs_headers"))
        acc.needs_cookies |= bool(dep_meta.get("needs_cookies"))

        dep_request_names = _dep_request_param_names(dep_meta)
        if dep_request_names:
            dep_analysis = analyze_handler(dep_fn, request_param_names=dep_request_names)
            if dep_analysis.analysis_failed:
                acc.set_all()
            acc.streams_body |= dep_analysis.request_streams_body
            acc.reads_body |= dep_analysis.request_reads_body
            if dep_analysis.request_streams_body or dep_analysis.request_handed_on or dep_analysis.analysis_failed:
                acc.stream_readers.append(dep_meta)
            acc.needs_body |= dep_analysis.request_needs_body
            acc.needs_query |= dep_analysis.request_needs_query
            acc.needs_headers |= dep_analysis.request_needs_headers
            acc.needs_cookies |= dep_analysis.request_needs_cookies

        _walk_dep_tree(dep_meta, compile_dep_fn, acc, visited)
