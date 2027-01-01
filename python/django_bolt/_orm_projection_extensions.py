"""Isolate application expressions in a SELECT on the invoking Django worker.

A private copy substitutes typed values for application code. The Rust
renderer checks this copy before calling any SQL hooks, then renders the
original selections so converters, aliases, and grouping retain their exact
Django expression objects.
"""

from __future__ import annotations

from collections import defaultdict, deque
from inspect import getattr_static

from django.core.exceptions import EmptyResultSet, FullResultSet
from django.db.models import Aggregate, Case, ExpressionWrapper, F, Func, IntegerField, Transform, Value, When, Window
from django.db.models.base import ModelBase
from django.db.models.expressions import BaseExpression, CombinedExpression, OrderBy, Ref
from django.db.models.options import Options
from django.utils.hashable import make_hashable

from . import _orm_nested
from ._orm_eligibility import _FIELDS, _NODES, _RELATIONS, _column, _field, _registered

_CHILDREN = {
    Ref: ("source",),
    OrderBy: ("expression",),
    ExpressionWrapper: ("expression",),
    Case: ("cases", "default"),
    When: ("condition", "result"),
    Window: ("source_expression", "partition_by", "order_by"),
}


def _sources(cls):
    if issubclass(cls, Func):
        return ("source_expressions", "filter", "order_by")
    if issubclass(cls, CombinedExpression):
        return ("lhs", "rhs")
    return _CHILDREN.get(cls, ())


def _order_field(query, path):
    if path in query.annotations:
        expr = query.annotations[path]
        if type(type(expr)) is not type or type(expr) not in _NODES:
            return None
        return object.__getattribute__(expr, "__dict__").get("output_field")
    model = query.model
    for part in path.split("__"):
        if type(model) is not ModelBase or type(opts := vars(model).get("_meta")) is not Options:
            return None
        field = opts.pk if part == "pk" else _column(opts, part)
        if not _field(field):
            return None
        model = field.remote_field.model if type(field) in _RELATIONS else None
    return field


class _Projections:
    entered = False
    cyclic = False

    def __init__(self, preview):
        self.preview = preview
        self.kinds = {}
        self.masked = {}
        self.formatted = defaultdict(deque)

    def register(self, kinds):
        """Only the worker's live pass may discover new application expressions."""
        resolve = kinds["contrib"]

        def live_kind(value):
            kind = resolve(value)
            if kind is not None or not self.entered:
                return kind
            # A SELECT hook can append a custom ordering, including an
            # expression created by a transform or resolve_expression().
            # Reuse the preview's class checks for each new concrete type.
            cls = type(value)
            if type(cls) is type and cls not in _NODES and issubclass(cls, BaseExpression):
                if cls not in self.kinds:
                    self.mask(value)
                return self.kinds.get(cls)
            return None

        kinds.update(self.kinds)
        kinds["contrib"] = live_kind

    def mask_select(self, query):
        preview = self.preview
        preview.annotations = {alias: self.mask(expr) for alias, expr in query.annotations.items()}
        if not query.extra_order_by and type(query.order_by) in (tuple, list):
            preview.order_by = tuple(self.order_key(key) for key in query.order_by)
        preview._annotation_select_cache = None
        if type(query.group_by) is tuple:
            preview.group_by = tuple(self.mask(expr) for expr in query.group_by)

    def _walk(self, root, steps, *, fallback=None):
        """Drive preview visitors without recursing through expression trees.

        A visitor yields a child and its visitor, then receives the child's
        replacement. Only the current path is active. Two branches can share
        the same expression, including a lookup in a nested subquery.
        """
        stack = [(id(root), steps)]
        active = {id(root)}
        result = None
        while stack:
            key, visit = stack[-1]
            try:
                child, descend = visit.send(result)
            except StopIteration as done:
                result = done.value
                active.remove(key)
                stack.pop()
            else:
                key = id(child)
                if key in active:
                    self.cyclic = True
                    return fallback
                active.add(key)
                stack.append((key, descend))
                result = None
        return result

    def mask(self, expression, *, ordering=False):
        return self._walk(expression, self._mask(expression, ordering), fallback=expression)

    def _mask(self, expression, ordering):
        """Walk stored attributes. Never call application cloning or resolution hooks."""
        cls = type(expression)
        if type(cls) is not type:
            return expression
        if ordering and cls is F:
            attrs = object.__getattribute__(expression, "__dict__")
            name = attrs.get("name")
            if type(name) is str and (masked := self.order_key(name)) is not name:
                reference = object.__new__(F)
                vars(reference).update(attrs, name=masked)
                return reference
            return expression
        if not issubclass(cls, BaseExpression):
            return expression
        key = id(expression), ordering
        if key in self.masked:
            return self.masked[key]
        self.masked[key] = expression
        if cls not in _NODES:
            module = vars(cls).get("__module__")
            if type(module) is not str or module.startswith("django."):
                return expression
            if self.preview.group_by is not None:
                grouping = getattr_static(expression, "get_group_by_cols", None)
                if grouping is not BaseExpression.get_group_by_cols and grouping is not Aggregate.get_group_by_cols:
                    # Custom grouping can introduce new unverified expressions.
                    return expression
            if (
                ordering
                and getattr_static(expression, "resolve_expression", None) is not BaseExpression.resolve_expression
            ):
                return expression
            self.kinds[cls] = "UserExpression"
            field = getattr_static(expression, "output_field", None)
            if type(type(field)) is not type or type(field) not in _FIELDS:
                field = IntegerField()
            masked = Value(None, output_field=field)
        else:
            data = object.__getattribute__(expression, "__dict__")
            changed = {}
            for name in _sources(cls):
                value = data.get(name)
                if type(value) is list:
                    children = []
                    for item in value:
                        child = yield item, self._mask(item, ordering)
                        children.append(child)
                    if any(a is not b for a, b in zip(children, value, strict=True)):
                        changed[name] = children
                elif value is not None:
                    child = yield value, self._mask(value, ordering)
                    if child is not value:
                        changed[name] = child
            if not changed:
                return expression
            # Keep stock functions and their PostgreSQL checks. Never hash
            # an application argument during speculative grouping.
            masked = object.__new__(cls)
            vars(masked).update(data, identity=(cls, key), **changed)
        self.masked[key] = masked
        return masked

    def order_key(self, key):
        # Resolving a transform constructs it. Check the terminal registration
        # without calling lookup factories on the preview query.
        if type(key) is not str:
            return self.mask(key, ordering=True)
        name = key.removeprefix("-")
        if name in self.preview.annotations or "__" not in name:
            return key
        alias, transform = name.rsplit("__", 1)
        field = _order_field(self.preview, alias)
        if type(type(field)) is not type or type(field) not in _FIELDS or type(field) in _RELATIONS:
            return key
        cls = _registered(field, transform)
        if type(cls) is not type or not issubclass(cls, Transform):
            return key
        module = vars(cls).get("__module__")
        if type(module) is not str or module.startswith("django."):
            return key
        if (
            getattr_static(cls, "get_group_by_cols") is not BaseExpression.get_group_by_cols
            or getattr_static(cls, "resolve_expression") is not BaseExpression.resolve_expression
        ):
            return key
        self.kinds[cls] = "UserExpression"
        return f"-{alias}" if key.startswith("-") else alias

    @staticmethod
    def unique_key():
        """A parameter from a live SQL hook can define equality and hashing."""
        seen = set()

        def unique(sql, params):
            key = sql, make_hashable(params)
            if key in seen:
                return False
            seen.add(key)
            return True

        return unique

    def render(self, compiler, expression):
        _orm_nested.include(compiler)
        self.entered = True
        hook = getattr(expression, "as_postgresql", None) or expression.as_sql
        try:
            sql, params = hook(compiler, compiler.connection)
        except EmptyResultSet:
            return False
        except FullResultSet:
            return True
        self.last = sql, params if type(params) in (list, tuple) else tuple(params)
        return self.last

    def select(self, compiler, expression):
        # Preserve the concrete parameter container in compiler.select. An
        # application's select_format() may also change the SQL and bindings.
        sql, params = expression.select_format(compiler, *self.last)
        self.formatted[id(expression)].append((sql, params))
        return sql, tuple(params)

    def forward(self, wrapper):
        # ExpressionWrapper forwards its argument's exact parameter object.
        expression = wrapper
        while type(expression) is ExpressionWrapper:
            expression = expression.expression
        if type(expression) in self.kinds:
            self.formatted[id(wrapper)].append(self.last)

    def pair(self, expression, default):
        pairs = self.formatted.get(id(expression))
        if pairs:
            return pairs.popleft()
        return default

    @staticmethod
    def inner_compiler(compiler):
        return compiler.query.inner_query.get_compiler(
            using=compiler.using, connection=compiler.connection, elide_empty=compiler.elide_empty
        )
