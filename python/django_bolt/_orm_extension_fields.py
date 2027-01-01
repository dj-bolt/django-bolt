"""Validate read-only column references to fields with application converters.

The worker retains the actual Query, field and expression objects for rendering
and result conversion. Only the eligibility walk sees a shallow copy with
already checked metadata removed. A parameterized predicate is checked
separately even if the same Col is also selected. Key adapters run only after
the surrounding statement passes its own compilation preview.
"""

from __future__ import annotations

from copy import copy
from inspect import getattr_static
from types import FunctionType

from django.db import models
from django.db.models.base import ModelBase
from django.db.models.expressions import Col, OrderBy, Ref
from django.db.models.fields.json import KeyTextTransform, KeyTransform, KeyTransformIsNull
from django.db.models.fields.related_lookups import RelatedExact, RelatedIn
from django.db.models.lookups import Exact, In, IsNull
from django.db.models.query_utils import PathInfo
from django.db.models.sql.datastructures import Join
from django.db.models.sql.where import WhereNode

from . import _core, _orm_json_encoder, _orm_resolved_json
from ._orm_eligibility import (
    _COLUMN_HOOKS,
    _FIELD_HOOKS,
    _FIELDS,
    _JOIN_METHODS,
    _ORDER_HOOKS,
    _column,
    _column_metadata,
    _field,
    _implicit_scalar,
    _model,
    _order_path,
    _order_references,
    _scalar_base,
    can_compile,
    ordinary_options,
    safe_value,
)
from ._orm_hooks import CLASS_METADATA, django_hooks
from ._orm_projection_extensions import _Projections
from ._orm_resolved_lookups import LOOKUP_GUARDS

_KEY_TESTS = (Exact, RelatedExact, In, RelatedIn)
# These leaves are omitted from the preview. Reject per-instance changes
# before any earlier sibling can cause application key preparation.
_KEY_STATE = frozenset(
    (
        "_constructor_args",
        "lhs",
        "rhs",
        "bilateral_transforms",
        "contains_aggregate",
        "contains_over_clause",
        "contains_subquery",
        "contains_column_references",
        "is_summary",
        "output_field",
        "identity",
        "convert_value",
        "_output_field_or_none",
    )
)
_MISSING = object()
_READ_ONLY = frozenset(
    (
        Col,
        *_KEY_TESTS,
        WhereNode,
        Ref,
        IsNull,
        KeyTransformIsNull,
        KeyTransform,
        KeyTextTransform,
        models.Count,
        models.Max,
        models.Min,
        models.Avg,
        models.Sum,
    )
)

_ACCESS = _core._OrmGuard(
    (
        *django_hooks(
            _READ_ONLY, ("__getattribute__", "__getattr__", "children", "source", "source_expressions", "target")
        ).values(),
        *django_hooks((*_KEY_TESTS, IsNull, KeyTransformIsNull), ("lhs", "rhs", "bilateral_transforms")).values(),
    )
)
_FORWARD = (models.ForeignKey, models.OneToOneField)
_JOIN_ACCESS = _core._OrmGuard(tuple(django_hooks(_FORWARD, (*_JOIN_METHODS, "__getattr__", "get_col")).values()))


def _result_field(field):
    """A custom result converter alone doesn't affect SQL or value preparation."""
    cls = type(field)
    if cls is models.JSONField:
        return _field(field, sql_only=True, metadata=True) and _orm_json_encoder.ordinary_decoder_field(field)
    if cls in _FIELDS:
        return False
    # The ordinary guard rejected this type. Only admit subclasses with
    # unchanged column access, SQL hooks and parameter preparation. Require
    # the same checks on an unbound output_field supplied to Value().
    base = _scalar_base(cls)
    if base is None or base in (models.GeneratedField, models.BinaryField, models.JSONField):
        return False
    for parent in cls.__mro__:
        if parent is base:
            break
        for name, method in vars(parent).items():
            if name in CLASS_METADATA:
                continue
            if name not in ("from_db_value", "get_db_converters") or type(method) is not FunctionType:
                return False
    data = object.__getattribute__(field, "__dict__")
    if type(data) is not dict or not _FIELD_HOOKS.isdisjoint(data):
        return False
    col = data.get("cached_col")
    return col is None or (
        type(col) is Col
        and _COLUMN_HOOKS.isdisjoint(vars(col))
        and vars(col).get("target") is field
        and vars(col).get("output_field") is field
    )


def converter_query(compiler):
    """Keep result conversion with Django, including after a successful worker compilation."""
    found = False

    def accept(field):
        nonlocal found
        if not _result_field(field):
            return False
        found = True
        return True

    return can_compile(compiler, worker_field=accept) and found


class _InvalidTree(Exception):
    """The worker must leave this expression graph to Django."""


class _Columns:
    def __init__(self, model):
        self.fields = set()
        self.keys = set()
        self.bindings = set()
        self.names = {}
        self.seen = {}
        self.unbound = {}
        self.used = False
        self.add_model(model, root=True)

    def add_model(self, model, *, root=False):
        """Collect dormant scalar columns separately for each side of a join."""
        if id(model) in self.names:
            return
        if (
            type(model) is not ModelBase
            or not ordinary_options(opts := vars(model).get("_meta"))
            or type(opts.local_fields) is not list
        ):
            return
        names = self.names[id(model)] = {}
        for field in opts.local_fields:
            cls = type(field)
            if (cls is models.ForeignKey or cls is models.OneToOneField) and type(
                name := vars(field).get("name")
            ) is str:
                # A preceding converter field can prevent _column() from
                # reaching this link until Django builds its first field map.
                names[name] = field
            if cls is models.JSONField:
                if not (_field(field, metadata=True) and not _field(field) and type(vars(field).get("name")) is str):
                    continue
            elif (
                root
                and type(cls) is type
                and (field is opts.pk or cls in _FORWARD)
                and not _field(field)
                and _column_metadata(field, cls, model, opts, vars(model))
            ):
                self.keys.add(id(field))
            elif type(cls) is not type or cls in _FIELDS or not _implicit_scalar(field, cls, model, vars(model)):
                continue
            names[vars(field)["name"]] = field
            self.fields.add(id(field))

    def related(self, field):
        # String ordering and DISTINCT can introduce a join after this check,
        # before there is a Join or Col to validate in the query tree.
        if (type(field) is not models.ForeignKey and type(field) is not models.OneToOneField) or not _field(field):
            return None
        model = field.remote_field.model
        if "path_infos" in vars(field):
            paths = vars(field)["path_infos"]
            if (
                type(paths) is not list
                or len(paths) != 1
                or type(path := paths[0]) is not PathInfo
                or path.join_field is not field
                or path.to_opts is not vars(model).get("_meta")
                or type(path.target_fields) is not tuple
                or len(path.target_fields) != 1
                or len(field.to_fields) != 1
                or path.target_fields[0] is not _column(path.to_opts, field.to_fields[0])
                or path.filtered_relation is not None
            ):
                return None
        self.add_model(model)
        return model

    def key_values(self, cls, data):
        """Only a direct primary key comparison can hold an opaque application value."""
        lhs = data.get("lhs")
        if (
            not data.keys() <= _KEY_STATE
            or type(lhs) is not Col
            or id(vars(lhs).get("target")) not in self.keys
            or type(bilateral := data.get("bilateral_transforms")) is not list
            or bilateral
            or (guard := LOOKUP_GUARDS.get(cls)) is None
            or not guard.unchanged()
        ):
            return False
        rhs = data.get("rhs")
        values = rhs if cls in (In, RelatedIn) else (rhs,)
        return type(values) in (list, tuple) and all(
            getattr_static(value, "as_sql", _MISSING) is _MISSING
            and getattr_static(value, "resolve_expression", _MISSING) is _MISSING
            for value in values
        )

    def _parts(self, node):
        """Read only the operands whose column metadata can be masked."""
        cls = type(node)
        if type(cls) is not type or cls not in _READ_ONLY:
            return None
        data = object.__getattribute__(node, "__dict__")
        if type(data) is not dict:
            raise _InvalidTree
        if cls is Col:
            field = data.get("target")
            if id(field) not in self.fields or data.get("output_field") is not field:
                return None
            self.used = True
            return data, None, ()
        if cls in _KEY_TESTS:
            if not self.keys or not self.key_values(cls, data):
                return None
            self.bindings.add(id(node))
            return data, "lhs", (data["lhs"],)
        if cls is Ref:
            return data, "source", (data.get("source"),)
        if cls is IsNull or cls is KeyTransformIsNull:
            if (
                type(data.get("rhs")) is not bool
                or type(bilateral := data.get("bilateral_transforms")) is not list
                or bilateral
            ):
                return None
            return data, "lhs", (data.get("lhs"),)
        name = "children" if cls is WhereNode else "source_expressions"
        if type(children := data.get(name)) is not list:
            raise _InvalidTree
        return data, name, children

    def _without_bindings(self, data):
        """Keep original siblings for the SQL preview, dropping empty groups."""
        children = []
        for child in data["children"]:
            if id(child) in self.bindings:
                continue
            if type(child) is WhereNode:
                child = self.unbound[id(child)]
                if not vars(child)["children"]:
                    continue
            children.append(child)
        result = object.__new__(WhereNode)
        vars(result).update(data, children=children)
        return result

    def check(self, root):
        # Finish children before their parent. A pending entry is an active
        # ancestor, while a finished entry can be reused by another branch.
        stack = [(root, None)]
        while stack:
            node, parts = stack.pop()
            key = id(node)
            if parts is None:
                if key in self.seen:
                    if self.seen[key] is _MISSING:
                        raise _InvalidTree
                    continue
                parts = self._parts(node)
                if parts is None:
                    continue
                _, _, children = parts
                if children:
                    self.seen[key] = _MISSING
                    stack.append((node, parts))
                    stack.extend((child, None) for child in reversed(children))
                    continue
            data, name, children = parts
            result = object.__new__(type(node))
            attrs = vars(result)
            attrs.update(data)
            if name is None:
                # Keep the rest of the Col intact for SQL hook checks.
                attrs["target"] = attrs["output_field"] = None
            elif name in ("lhs", "source"):
                child = children[0]
                attrs[name] = self.seen.get(id(child), child)
                if key in self.bindings:
                    attrs["rhs"] = None
            else:
                attrs[name] = [self.seen.get(id(child), child) for child in children]
                if name == "children" and self.keys:
                    self.unbound[key] = self._without_bindings(data)
            if id(data.get("output_field")) in self.fields:
                # A previously compiled transform caches its source field.
                attrs["output_field"] = None
            self.seen[key] = result
        return self.seen.get(id(root), root)

    def path(self, query, name):
        """Resolve an exact forward path without constructing joins or transforms."""
        parts = name.split("__")
        if name in query.annotations or parts[0] in query.annotations:
            return False
        model = query.model
        for index, part in enumerate(parts):
            if (names := self.names.get(id(model))) is None:
                return False
            cache = vars(model._meta).get("_forward_fields_map", _MISSING)
            if cache is _MISSING and index and not _model(model, False, set(), sql_only=True):
                # Building a related model's first field map reads every
                # field's name and attname, including unselected columns.
                return False
            if (field := names.get(part)) is not None:
                # Django prefers this cache over local_fields. A stale or
                # replaced entry could otherwise redirect get_col().
                if cache is not _MISSING and (type(cache) is not dict or cache.get(part) is not field):
                    return False
                if type(field) not in _FORWARD:
                    return index + 1 == len(parts) or (
                        type(field) is models.JSONField and _orm_resolved_json.ordering(field, parts[index + 1 :])
                    )
            else:
                field = _column(model._meta, part)
            if index + 1 == len(parts) or (model := self.related(field)) is None:
                return False
        return False

    def paths(self, query, terms, *, ordering=False):
        for term in terms:
            if type(term) is str:
                checked = self.path(query, term.removeprefix("-") if ordering else term)
            else:
                checked = (
                    ordering
                    and (type(term) is models.F or type(term) is OrderBy)
                    and _ORDER_HOOKS.unchanged()
                    and (name := _order_path(term)) is not None
                    and self.path(query, name)
                    and (refs := _order_references(term, query.model))
                    and safe_value(term, sql_only=True, _order_refs=refs)
                )
            if checked:
                self.used = True
            else:
                yield term


def _key_query(query, columns):
    """Preflight the SELECT before a stock lookup calls an application field's adapter."""
    if (
        query.annotations
        or query.group_by is not None
        or query.distinct
        or (where := columns.unbound.get(id(query.where))) is None
        or any(type(term) is not str for term in query.order_by)
        or any(type(col) is not Col for col in query.select)
    ):
        return None
    # No key parameter is prepared during the preview. Once it succeeds,
    # Rust renders the real predicate using the worker's original connection.
    shape = copy(query)
    shape.where = where
    source = copy(query)
    source._bolt_projections = _Projections(shape)
    return source


def worker_query(compiler):
    query = compiler.query
    if (
        type(query.model) is not ModelBase
        or type(query.alias_map) is not dict
        or type(query.distinct_fields) is not tuple
        or type(query.select) is not tuple
        or type(query.order_by) not in (tuple, list)
        or type(query.annotations) is not dict
        or query.combinator is not None
        or query.select_for_update
        or query.subquery
        or query.explain_info is not None
        or query.extra
        or query.extra_order_by
    ):
        return None
    if not _ACCESS.unchanged() or not _JOIN_ACCESS.unchanged():
        return None
    columns = _Columns(query.model)
    for join in query.alias_map.values():
        if type(join) is Join:
            columns.related(vars(join).get("join_field"))
    keys = columns.keys
    if keys and query.select_related is not False:
        return None
    ordering = query.order_by
    if not ordering and query.default_ordering is not False and id(query.model) in columns.names:
        default = vars(query.model._meta).get("ordering")
        if type(default) in (tuple, list):
            ordering = default
    if not columns.fields and not ordering and not query.distinct_fields:
        return None
    trusted = copy(compiler)
    preview = trusted.query = copy(query)
    if keys:
        if type(query.alias_refcount) is not dict:
            return None
        # Django leaves the trimmed side of a ForeignKey lookup in alias_map.
        preview.alias_map = query.alias_map.copy()
        for alias, join in query.alias_map.items():
            if type(join) is Join and id(vars(join).get("join_field")) in keys:
                if type(count := query.alias_refcount.get(alias)) is not int or count:
                    return None
                del preview.alias_map[alias]
    try:
        preview.select = tuple(columns.check(expr) for expr in query.select)
        preview.where = columns.check(query.where)
        preview.annotations = {alias: columns.check(expr) for alias, expr in query.annotations.items()}
        if (cache := vars(query).get("_annotation_select_cache")) is not None:
            if type(cache) is not dict:
                return None
            preview._annotation_select_cache = {alias: columns.check(expr) for alias, expr in cache.items()}
        if type(query.group_by) is tuple:
            preview.group_by = tuple(columns.check(expr) for expr in query.group_by)
    except _InvalidTree:
        return None
    preview.distinct_fields = tuple(columns.paths(query, query.distinct_fields))
    preview.order_by = tuple(columns.paths(query, ordering, ordering=True))
    if ordering and not preview.order_by:
        preview.default_ordering = False
    if (columns.used or keys) and can_compile(trusted, worker_keys=bool(keys)):
        return _key_query(query, columns) if columns.bindings else query
    return None
