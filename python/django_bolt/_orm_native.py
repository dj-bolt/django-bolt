"""Build immutable reads before Django allocates a SQL Query.

The public object is still a QuerySet. Its first request for a Django Query
replays the validated operations. An untouched concrete Query can also
serve as the source of a new native branch without replacing the original.
"""

from __future__ import annotations

import sys
from asyncio.events import _get_running_loop
from functools import lru_cache, wraps
from types import FunctionType
from typing import NamedTuple

import django
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import connections
from django.db.models import DecimalField, FloatField, IntegerField, Q, QuerySet, sql
from django.db.models import query as django_query
from django.db.models.expressions import Col, CombinedExpression, Value
from django.db.models.query import ModelIterable
from django.db.models.sql import query as sql_query
from django.db.models.sql.query import Query
from django.db.models.sql.where import WhereNode

from . import (
    _core,
    _orm_aggregates,
    _orm_combined,
    _orm_correlated,
    _orm_expressions,
    _orm_ordering,
    _orm_postgres,
    _orm_projection,
    _orm_relations,
    _orm_reuse,
    _orm_root,
    _orm_runtime,
    _orm_schema,
    _orm_subqueries,
    _orm_summary,
    _orm_temporal,
    _orm_terminal,
)
from ._orm_hooks import Q_HOOKS, constants, django_hooks, stock
from ._orm_queryset import add_local_lookup, standard_queryset
from ._orm_rows import ProjectedRows, native_shape, native_supported, related_shape, with_converters
from ._worker_loop import WorkerLoop

SETTING = "BOLT_ASYNC_ORM_NATIVE"
enabled = False
resolved_only = False

_init = QuerySet.__init__
_clone = QuerySet._clone
_query = vars(QuerySet).get("query")
_combined = QuerySet._not_support_combined_queries
_combinator_query = QuerySet._combinator_query
_combine_query = vars(Query).get("combine")
_clear_combined = vars(QuerySet).get("_clear_ordering_in_combined_queries")
_union = QuerySet.union
_intersection = QuerySet.intersection
_difference = QuerySet.difference
_inplace = QuerySet._filter_or_exclude_inplace
_filter = QuerySet._filter_or_exclude
_order_by = QuerySet.order_by
_distinct = QuerySet.distinct
_only = QuerySet.only
_defer = QuerySet.defer
_select_related = QuerySet.select_related
_reverse = QuerySet.reverse
_values = QuerySet._values
_annotate = QuerySet._annotate
_getitem = QuerySet.__getitem__
# Keep these references live. A manager or instrumentation library can
# replace a method after the server starts.
# A plan can only start and grow under these construction methods.
# Replaying its history must not run methods installed after the fact.
_QUERY_METHODS = django_hooks(
    (Query,),
    (
        "__init__",
        "__new__",
        "chain",
        "clone",
        "add_q",
        "_add_q",
        "build_filter",
        "_get_col",
        "build_lookup",
        "resolve_lookup_value",
        "resolve_expression",
        "split_exclude",
        "set_values",
        "add_fields",
        "clear_limits",
        "add_ordering",
        "clear_ordering",
        "add_distinct_fields",
        "add_select_related",
        "add_annotation",
        "set_limits",
    ),
)


_resolve_expression = vars(Query).get("resolve_expression")


def _resolve_subquery(self, *args, **kwargs):
    # split_exclude() builds an EXISTS operand using self.__class__.
    # Once Django resolves its aliases, the nested query must be public too.
    query = _resolve_expression(self, *args, **kwargs)
    query.__class__ = Query
    return query


# Django clones query operands using the original class. Keep construction
# hooks on the private class until the complete query tree is rebuilt.
_ReplayQuery = type(
    "_ReplayQuery",
    (Query,),
    dict(_QUERY_METHODS[Query][2], base_table=_orm_root.BASE_TABLE, resolve_expression=_resolve_subquery),
)
_WHERE_CONSTRUCTOR = (
    constants(vars(sql_query), WhereNode=WhereNode),
    constants(WhereNode, ("__init__", "__new__")),
)
_stock_where = _core._OrmGuard(_WHERE_CONSTRUCTOR).unchanged
_stock_construction = _core._OrmGuard(
    (*_QUERY_METHODS.values(), constants(Query, base_table=_orm_root.BASE_TABLE), *_WHERE_CONSTRUCTOR)
).unchanged


class _ReplayScope(dict):
    def __missing__(self, name):
        return vars(sql_query)[name]


@lru_cache(maxsize=1)
def _where_replay_query():
    # Only an actual WhereNode replacement needs isolated globals. These
    # methods call WhereNode() directly. Django's create() bypasses a
    # subclass initializer. Keep all other module lookups live.
    scope = _ReplayScope(WhereNode=_orm_root.CREATE_WHERE)
    methods = {}
    for name in ("__init__", "_add_q", "build_filter"):
        if (method := vars(_ReplayQuery).get(name)) is not None:
            local = FunctionType(method.__code__, scope, name, method.__defaults__, method.__closure__)
            local.__kwdefaults__ = method.__kwdefaults__
            methods[name] = local
    return type("_ReplayWhereQuery", (_ReplayQuery,), methods)


_BASE = (
    *_orm_root.QUERYSET_HOOKS,
    *django_hooks(
        (QuerySet,),
        (
            "_chain",
            "filter",
            "exclude",
            "_combinator_query",
            "_clear_ordering_in_combined_queries",
        ),
    ).values(),
    *_QUERY_METHODS.values(),
)
_originals = _core._OrmGuard(_BASE)


def _unpickle(query):
    return query


def _restore_lookups(query, condition, changed, reuse, negated=False, required=True):
    """Django binds lookup classes when filter() runs. Keep that choice on replay."""
    opts = query.get_meta()
    negated ^= condition.negated
    required = required and reuse is not None and not condition.negated and condition.connector == Q.AND
    for i, child in enumerate(condition.children):
        if type(child) is Q:
            _restore_lookups(query, child, changed, reuse, negated, required)
            continue
        if type(child) is not tuple:
            # A snapshot of Exists() has its own resolved lookups.
            continue
        key, value = child
        suffix, parts, expression = query.solve_lookup_type(key)
        lookup = suffix[0] if suffix else "exact"
        if not parts:
            condition.children[i] = _orm_expressions.annotation_lookup(expression, lookup, value)
            continue
        _, field, _, _ = query.names_to_path(parts, opts)
        if field not in changed:
            continue
        # An explicit Lookup in a Q bypasses the current registry. Include
        # Django's extra null test when negating a nullable column.
        classes = changed[field]
        # Annotations can reuse any existing join. A filter can only reuse multivalued joins in its own scope.
        column = query.resolve_ref("__".join(parts), reuse=reuse)
        if field.is_relation:
            column = column.target.get_col(column.alias, field)
        lhs = column
        for pos, name in enumerate(suffix):
            if name not in _orm_schema.TRANSFORM_LOOKUPS:
                break
            lhs = classes[name](lhs)
            classes = _orm_schema.TRANSFORM_LOOKUPS[name]
            lookup = suffix[pos + 1] if pos + 1 < len(suffix) else "exact"
        if value is None:
            expression = classes["isnull"](lhs, True)
        else:
            expression = classes[lookup](lhs, value)
            # An explicit expression bypasses build_filter's join votes. A
            # required non-null comparison needs every join leading to it.
            if required and lookup != "isnull" and column.alias != query.base_table:
                alias = column.alias
                joins = []
                while alias != query.base_table:
                    joins.append(alias)
                    alias = query.alias_map[alias].parent_alias
                query.demote_joins(joins)
            nullable = field.null or query.alias_map[column.alias].join_type == "LEFT OUTER JOIN"
            if negated and nullable and lookup != "isnull":
                if django.VERSION >= (6, 1) and lookup == "in" and None in value:
                    expression = Q(expression) | Q(classes["isnull"](column, True))
                else:
                    expression = Q(expression) & Q(classes["isnull"](column, False))
        condition.children[i] = expression


def _apply_ordering(query, fields):
    query.clear_ordering(force=True, clear_default=False)
    query.add_ordering(*fields)


def _clear_base_table(query):
    # Query.clone() invalidates this cached property even on nested operands.
    state = vars(query)
    state.pop("base_table", None)
    for operand in state.get("combined_queries", ()):
        _clear_base_table(operand)


class _CombinedOperand(NamedTuple):
    """Only the query participates in Django's combinator rules."""

    query: Query

    def _chain(self):
        # These operands are private, with no sticky filters or deferred state.
        # Building real QuerySets now would invoke newly installed hooks.
        return _CombinedOperand(self.query.chain())

    if type(_clear_combined) is FunctionType:
        # Django 6.1 clears ordering on the remaining operands.
        _clear_ordering_in_combined_queries = _clear_combined


def _copy_where(where):
    """Copy the original WHERE structure without running newly installed clone hooks."""
    children = [_copy_where(child) if type(child) is WhereNode else child for child in where.children]
    return _orm_root.CREATE_WHERE(children, where.connector, where.negated)


def _lookup_state(where):
    """Track only the leaves shared by WhereNode.clone(), never its mutable structure."""
    checks = []
    pending = [where]
    while pending:
        node = pending.pop()
        if type(node) is WhereNode:
            pending.extend(node.children)
            continue
        data = vars(node)
        if type(lhs := data.get("lhs")) is not Col or type(data.get("bilateral_transforms")) is not list:
            return None
        rhs = data.get("rhs")
        values = tuple(rhs) if type(rhs) is list or type(rhs) is tuple else (rhs,)
        if any(
            type(type(value)) is not type or type(value) not in (bool, int, float, str, bytes, type(None))
            for value in values
        ):
            return None
        checks.append((node, type(node), data.copy(), lhs, vars(lhs).copy(), values))
    return checks


def _same_attrs(obj, original, *, expression=False, output=None):
    current = object.__getattribute__(obj, "__dict__")
    if type(current) is not dict or len(current) < len(original):
        return False
    remaining = len(original)
    for name, value in current.items():
        if type(name) is not str:
            return False
        if name in original:
            if original[name] is not value:
                return False
            remaining -= 1
        # Django may cache these properties while compiling a sibling.
        elif expression and name == "identity" or output is not None and name in ("output_field", "convert_value"):
            continue
        elif name not in ("contains_aggregate", "contains_over_clause") or value is not False:
            return False
    return remaining == 0 and (output is None or _orm_expressions.stock_output(current, output))


def _same_lookup_state(checks):
    if checks is None:
        return False
    for lookup, cls, attrs, lhs, column, values in checks:
        if type(lookup) is not cls or type(lhs) is not Col:
            return False
        # All queries share the Col of a field. Django caches its identity on first use.
        if not _same_attrs(lookup, attrs) or not _same_attrs(lhs, column, expression=True):
            return False
        if attrs.get("bilateral_transforms"):
            return False
        rhs = attrs.get("rhs")
        if type(rhs) is list and (
            len(rhs) != len(values) or any(a is not b for a, b in zip(rhs, values, strict=False))
        ):
            return False
    return True


_OUTPUT_FIELDS = {"int": IntegerField, "float": FloatField, "decimal": DecimalField}


def _annotation_state(annotations, plan):
    """Track Django's shallow annotation clones, including nested scalar operands."""
    checks = []
    names, casts = plan.annotation_shape()
    # _OUTPUT_FIELDS has no entry for a function. The loop rejects each function.
    outputs = {id(annotations[names[i]]): _OUTPUT_FIELDS.get(kind) for i, kind in casts if names[i] in annotations}
    pending = list(annotations.values())
    seen = set()
    while pending:
        node = pending.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        cls = type(node)
        if cls is CombinedExpression:
            pending.extend((node.lhs, node.rhs))
        elif cls is not Value and cls is not Col:
            return None
        attrs = _orm_aggregates._attributes(node)
        if attrs is None:
            return None
        if cls is not Col and (field := attrs.get("output_field")) is not None:
            if (state := _orm_aggregates._attributes(field)) is None:
                return None
            checks.append((field, type(field), state, None))
        checks.append((node, cls, attrs, outputs.get(id(node))))
    return checks


class _SharedExpressions(NamedTuple):
    """Django copies the containers but shares their resolved expressions across clones."""

    where: WhereNode
    lookups: list | None
    annotations: dict | None
    checks: list | None

    def unchanged(self):
        if not _same_lookup_state(self.lookups):
            return False
        if not self.annotations:
            return True
        return self.checks is not None and all(
            type(node) is cls and _same_attrs(node, attrs, expression=True, output=output)
            for node, cls, attrs, output in self.checks
        )

    def bind(self, query):
        query.where = _copy_where(self.where)
        if self.annotations:
            query.annotations = self.annotations.copy()
            query._annotation_select_cache = None


class _Sharing:
    """Django shares set operands until clone(), and lookup and annotation instances after it."""

    __slots__ = ("cloned", "connector", "parts", "resolved")

    def __init__(self, parts=(), *, cloned=False, connector=None):
        self.connector = connector
        self.parts = parts
        self.cloned = cloned
        self.resolved = {}

    def exposed(self):
        # A caller may have edited any query or lookup that escaped.
        if self.resolved and (None in self.resolved or not self.resolved[WhereNode].unchanged()):
            return True
        if not self.parts:
            return False
        if len(self.parts) == 1:
            return self.parts[0].sharing.exposed()
        return any(part.sharing.exposed() for part in self.parts)

    @property
    def current(self):
        return self.resolved[None][0]

    def local(self, state):
        return (
            not state.combinator
            and self.connector is None
            and not state.subqueries
            and (not state.plan.has_annotations or not (state.plan.has_aggregates or state.plan.has_predicates))
            and type(state.schema) is _orm_schema.Schema
        )

    def bind_expressions(self, query, *, plan=None):
        # Keep the first set of lookups and annotations across concurrent or reentrant
        # inspection. Query structure belongs to each branch separately.
        shared = self.resolved.get(WhereNode)
        if shared is None:
            annotations = query.annotations.copy() if query.annotations else None
            checks = None
            if annotations and plan is not None and _orm_expressions._SCALAR_HOOKS.unchanged():
                checks = _annotation_state(annotations, plan)
            snapshot = _SharedExpressions(
                _copy_where(query.where), None if plan is None else _lookup_state(query.where), annotations, checks
            )
            shared = self.resolved.setdefault(WhereNode, snapshot)
            if shared is snapshot:
                return
        shared.bind(query)

    def branch(self, state):
        """Share existing lookups and annotations while keeping the containers private."""
        if self.cloned and not state.combinator:
            (source,) = self.parts
            return source.sharing.branch(source)
        if not self.local(state):
            return self.operand(state)
        query = state.resolve(_ReplayQuery if _stock_where() else _where_replay_query())
        self.bind_expressions(query, plan=state.plan)
        return query

    def operand(self, state):
        if self.cloned and not state.combinator:
            (source,) = self.parts
            return source.sharing.operand(source)
        if None not in self.resolved:
            state.resolve()
        original = self.resolved[None][1]
        return self.branch(state) if original is None else original.clone()

    def publish(self, query, original):
        # Publish the pair together. Concurrent or reentrant readers must
        # observe the same Django query and the same original lookup tree.
        return self.resolved.setdefault(None, (query, original))[0]


def _share(qs):
    source = qs._query
    if source.sharing is None:
        qs._query = source = _Pending(
            source.model, source.schema, source.plan, source.chained, source.combinator, source.subqueries, _Sharing()
        )
    return source


def _share_operand(qs):
    """A set operation refers to the query of its operand, which all() copied from another QuerySet."""
    state = _share(qs)
    if state.sharing.cloned and not state.combinator:
        qs._query = state = state._replace(sharing=_Sharing(state.sharing.parts))
    return state


class _Pending(NamedTuple):
    """Immutable operations, with an optional reference to shared operands."""

    model: type
    schema: _orm_schema.Schema | _orm_relations.RelatedSchema
    plan: _core._OrmQuery
    chained: bool = False
    combinator: str | None = None
    subqueries: tuple = ()
    sharing: _Sharing | None = None

    def resolve(self, query_class=Query):
        # Replay into one fresh Django query. Each operation starts with its
        # own aliases, as it would after Query.chain().
        sharing = self.sharing
        if query_class is Query and (sharing is not None or not _stock_construction()):
            if sharing is not None:
                if None in sharing.resolved:
                    return sharing.current
                if sharing.cloned and not self.combinator:
                    # A plain all() clone can share immutable plan metadata
                    # with its siblings. Each one still gets its own Query.
                    (source,) = sharing.parts
                    query = source.sharing.branch(source)
                    query.used_aliases.clear()
                    query.__class__ = Query
                    return query
            replay = _ReplayQuery if _stock_where() else _where_replay_query()
            query = self.resolve(replay)
            if sharing is not None:
                if sharing.local(self):
                    sharing.bind_expressions(query)
                    original = None
                else:
                    original = query.clone()
            pending = [query]
            while pending:
                part = pending.pop()
                if isinstance(part, _ReplayQuery):
                    part.__class__ = Query
                    pending.extend(part.combined_queries)
            if sharing is not None:
                if self.combinator and sharing.parts and not sharing.cloned:
                    # Django 6.1 clones the right operands to clear ordering.
                    # Older versions and the left operand keep the actual Query.
                    query.combined_queries = tuple(
                        state.sharing.current if not i or django.VERSION < (6, 1) else operand
                        for i, (state, operand) in enumerate(zip(sharing.parts, query.combined_queries, strict=True))
                    )
                return sharing.publish(query, original)
            return query
        replaying = query_class is not Query and issubclass(query_class, _ReplayQuery)
        prefix = ()
        if replaying and sharing is not None and sharing.parts and not self.combinator:
            source = sharing.parts[0]
            query = source.sharing.branch(source)
            query.used_aliases.clear()
            if sharing.connector is not None:
                # Query.combine() owns the right operand's alias changes.
                right = sharing.parts[1]
                _combine_query(query, right.sharing.operand(right), sharing.connector)
                return query
            # The parent already resolved its predicates and annotations.
            prefix = source.plan.steps(Q)
        elif replaying:
            query = object.__new__(query_class)
            query_class.__init__(query, self.model)
        else:
            query = query_class(self.model)
        if self.plan is self.schema.plan:
            return query
        changed = self.schema.changed_lookups(self.plan.lookups())
        changed_expressions = self.plan.has_annotations and not _orm_expressions.unchanged(self.plan)
        steps = self.plan.steps(Q)
        projected = False
        if prefix:
            projected = any(operation == "values" for operation, _, _ in prefix)
            steps = steps[len(prefix) :]
        for operation, args, kwargs in steps:
            query.used_aliases.clear()
            _clear_base_table(query)
            if operation == "combine":
                combinator, include_all, plans = args
                # Use Django's own version-specific combination rules when a
                # caller explicitly asks for a Query. Each operand is private.
                if sharing is not None:
                    parts = [_CombinedOperand(part.sharing.operand(part)) for part in sharing.parts]
                else:
                    parts = [
                        _CombinedOperand(
                            _Pending(self.model, self.schema, p, subqueries=self.subqueries).resolve(query_class)
                        )
                        for p in plans
                    ]
                query = _combinator_query(parts[0], combinator, *parts[1:], all=include_all).query
            elif operation == "slice":
                query.set_limits(*args)
            elif operation == "reverse":
                query.standard_ordering = not query.standard_ordering
            elif operation == "order_by":
                _apply_ordering(query, args)
            elif operation == "distinct":
                query.add_distinct_fields(*args)
            elif operation == "only":
                query.add_immediate_loading(args)
            elif operation == "defer":
                query.add_deferred_loading(args)
            elif operation == "values":
                query.set_values(args)
                projected = True
            elif operation in ("annotate", "alias"):
                _orm_expressions.replay(
                    query,
                    args,
                    operation == "annotate",
                    projected,
                    lambda condition, query=query: (
                        _restore_lookups(query, condition, changed, None) if changed else None
                    ),
                )
            elif operation == "compare":
                _orm_expressions.replay_comparison(query, kwargs, changed or changed_expressions)
            elif operation == "select_related":
                if args == (None,):
                    query.select_related = False
                elif args:
                    query.add_select_related(args)
                else:
                    query.select_related = True
            else:
                if operation == "expression":
                    kwargs = {key: _orm_expressions.restore(tree) for key, tree in kwargs.items()}
                if (
                    operation == "filter"
                    and not args
                    and not changed
                    and not query.annotations
                    and not self.subqueries
                    and (conditions := _local_conditions(self.model._meta, kwargs)) is not None
                    and _originals.unchanged()
                ):
                    for field, value, lookup in conditions:
                        add_local_lookup(query, field, value, lookup)
                    continue
                # This step already used Django's standard Q semantics. Rebuild
                # its children directly if an application replaced the constructor.
                condition = Q.create(
                    children=[*args, *sorted(kwargs.items())], negated=operation in ("exclude", "exclude_expression")
                )
                if operation in ("filter_expression", "exclude_expression"):
                    _orm_expressions.restore_filter(condition, _orm_expressions.restore_operand)
                if changed or changed_expressions:
                    _restore_lookups(query, condition, changed, query.used_aliases)
                query.add_q(condition)
        if self.chained or (query_class is not Query and not replaying):
            query.used_aliases.clear()
            _clear_base_table(query)
        return query

    def __deepcopy__(self, memo):
        if self.sharing is not None and not self.combinator:
            query = self.sharing.branch(self)
            query.__class__ = Query
            return query
        query = self.resolve()
        return query if self.sharing is None else query.clone()

    def __reduce__(self):
        return _unpickle, (self.resolve(),)


def _local_conditions(opts, kwargs):
    """Resolve lookups on plain columns in Django's order. A relation or Q can require its join and negation rules."""
    conditions = []
    for key, value in sorted(kwargs.items()):
        name, _, lookup = key.partition("__")
        field = opts.pk if name == "pk" else opts.get_field(name)
        if field.is_relation:
            return None
        conditions.append((field, value, lookup))
    return conditions


def _get_query(self):
    if type(pending := self._query) is _Pending:
        self._query = pending.resolve()
    return _query.fget(self)


_resolve = _query.getter(_get_query) if type(_query) is property else None


@lru_cache(maxsize=128)
def _empty(model, schema):
    """Share the empty read only. No hints, database, filters or results belong to it."""
    return _Pending(model, schema, schema.plan)


# QuerySet.__init__ calls sql.Query(), and Query.__init__ creates the
# initial WhereNode. A replacement can attach predicates immediately.
_constructor = _core._OrmGuard(
    (
        constants(QuerySet, query=_resolve),
        constants(vars(django_query), sql=sql),
        constants(vars(sql), Query=Query),
        *_orm_root.QUERYSET_HOOKS,
        *_orm_root.INIT_HOOKS,
        *django_hooks((Query,), ("__init__",)).values(),
    )
)


@wraps(_init)
def _start(self, model=None, query=None, using=None, hints=None):
    if (
        query is None
        and (loop := _get_running_loop()) is not None
        and (type(loop) is WorkerLoop or _orm_runtime.installed)
        and _constructor.unchanged()
        and (type(self) is QuerySet or standard_queryset(self))
        and (schema := _orm_schema.schema_for(model) or _orm_relations.ordered_schema_for(model)) is not None
    ):
        query = _empty(model, schema)
    _init(self, model, query, using, hints)


def is_plan(qs):
    return enabled and (type(qs) is QuerySet or standard_queryset(qs)) and type(qs._query) is _Pending


def _accepted(state):
    return (
        state.schema.accepts(state.plan.lookups())
        and (not state.plan.has_annotations or _orm_expressions.unchanged(state.plan))
        and all(_accepted(part) for part in (state.sharing.parts if state.combinator else ()))
    )


def direct(qs, rows):
    """Check a sync_to_async call before it leaves the Django executor path."""
    state = pending(qs)
    if state is None or not _accepted(state):
        return False
    if state.subqueries and _orm_subqueries.lookups(state.subqueries) is None:
        return False
    if state.plan.has_annotations:
        # Django can call a property setter when assigning an annotation.
        return not rows or _orm_expressions.row_shape(qs, state.schema, state.plan) is not None
    if not rows:
        return True
    schema = state.schema
    if qs._fields is None and type(schema) is _orm_relations.RelatedSchema and schema.children:
        children = _orm_projection.loaded_children(state.plan, schema)
        return related_shape(qs, state.plan.loaded or schema.names, children) is not None
    return native_supported(qs, qs._fields or state.plan.loaded or schema.names)


def pending(qs):
    """Return an existing native plan. Never convert an explicit Django Query."""
    if (
        (type(qs) is QuerySet or standard_queryset(qs))
        and type(current := qs._query) is _Pending
        and (current.sharing is None or not current.sharing.exposed())
        and _active.unchanged()
        and current.model is qs.model
        and not qs._sticky_filter
        and not qs._defer_next_filter
        and qs._deferred_filter is None
        and type(qs._for_write) is bool
        and not qs._known_related_objects
        and type(qs._prefetch_related_lookups) is tuple
        and getattr(qs, "_cloning_enabled", True)
        and (type(qs) is not QuerySet or standard_queryset(qs))
    ):
        return current
    return None


def plain_read(qs, *, terminal=None):
    """Check the QuerySet state before branching or reading a private terminal clone."""
    return (
        type(qs) is QuerySet
        and _root_active.unchanged()
        and standard_queryset(qs)
        # Django evaluates these reads on a clone. afirst() has already
        # returned from the cache unless it must add primary-key ordering.
        and (
            qs._result_cache is None
            or terminal in ("get", "first", "last", "earliest", "latest", "aggregate")
            and type(qs._result_cache) is list
        )
        and (
            qs._iterable_class is ModelIterable
            and qs._fields is None
            or terminal not in (None, "write")
            and type(qs._fields) is tuple
            and qs._iterable_class is not ModelIterable
        )
        and qs._sticky_filter is False
        and qs._defer_next_filter is False
        and qs._deferred_filter is None
        and type(qs._for_write) is bool
        and (qs._db is None or type(qs._db) is str)
        and type(qs._hints) is dict
        and type(qs._known_related_objects) is dict
        and not qs._known_related_objects
        and type(qs._prefetch_related_lookups) is tuple
        and getattr(qs, "_cloning_enabled", True) is True
    )


def can_branch(qs):
    """The caller is deriving a new child, never replacing the parent's query."""
    return (
        enabled
        and type(qs) is QuerySet
        and (loop := _get_running_loop()) is not None
        and (type(loop) is WorkerLoop or _orm_runtime.installed)
        and plain_read(qs)
        and _orm_root.untouched(qs._query, qs.model)
    )


def can_derive(qs, warm, terminal):
    """Try a read which Django evaluates on a private clone.

    A warm pool checks the query once, at compilation. Don't connect a
    cold pool just to decline a query. Recheck after a connection wait.
    """
    if not enabled or (type(qs) is not QuerySet and not standard_queryset(qs)):
        return False
    query = qs._query
    return type(query) is _Pending or (
        type(qs) is QuerySet
        and _orm_root.possible_root(query, filtered=warm)
        and (_annotations_lower(query, terminal) if warm else can_branch(qs))
    )


def _branch(qs):
    # Only methods which return a new QuerySet may resume a concrete
    # query. The caller, direct execution and Django's _clone keep it.
    if type(qs) is QuerySet and type(query := qs._query) is Query:
        if (
            _orm_root.possible_root(query)
            and can_branch(qs)
            and (schema := _orm_schema.schema_for(qs.model) or _orm_relations.ordered_schema_for(qs.model)) is not None
        ):
            return _empty(qs.model, schema) if schema.resolves_fields() else None
        return None
    state = pending(qs)
    return state if state is not None and state.schema.resolves_fields() else None


def _copy(qs, state, plan, sharing=None):
    # Query.chain() shares preexisting Lookup objects. The parent may have a
    # smaller schema than the child after a new join or a subquery.
    if (
        sharing is None
        and state.sharing is None
        and state.plan is not state.schema.plan
        and type(parent := qs._query) is _Pending
        and (parent.sharing is not None or parent.plan.has_predicates)
    ):
        parent = _share(qs)
        if plan is None:
            state = parent
        else:
            sharing = _Sharing((parent,))
    if plan is None:
        # Shared operands need a real clone. A standalone replay already
        # gives this child a fresh private query.
        if state.sharing is None:
            query = state.resolve()
        elif state.combinator:
            query = state.resolve().chain()
        else:
            query = state.sharing.branch(state)
            query.__class__ = Query
        query.used_aliases.clear()
    elif (
        plan is state.plan
        and (state.chained or plan is state.schema.plan)
        and (state.sharing is None or (state.sharing.cloned and not state.combinator))
    ):
        # An empty plan has no aliases. A chained plan already clears them on replay.
        query = state
    else:
        if sharing is None and state.sharing is not None:
            sharing = _Sharing(state.sharing.parts, cloned=True) if state.combinator else _Sharing((state,))
        query = _Pending(qs.model, state.schema, plan, plan is state.plan, state.combinator, state.subqueries, sharing)
    if type(qs) is QuerySet and plan is not None:
        clone = QuerySet(qs.model, query, qs._db, qs._hints)
    else:
        clone = type(qs)(model=qs.model, query=query, using=qs._db, hints=qs._hints)
    # A reused writer must still ask the primary router, including for reads.
    clone._for_write = qs._for_write
    clone._fields = qs._fields
    clone._iterable_class = qs._iterable_class
    clone._known_related_objects = qs._known_related_objects
    # pending() requires an exact tuple.
    clone._prefetch_related_lookups = qs._prefetch_related_lookups
    if hasattr(qs, "_fetch_mode"):
        clone._fetch_mode = qs._fetch_mode
    return clone


@wraps(_clone)
def _clone_plan(self):
    state = pending(self)
    if state is not None:
        if not state.combinator and state.plan is not state.schema.plan and not state.chained:
            source = _share(self)
            return _copy(self, source, source.plan, _Sharing((source,), cloned=True))
        return _copy(self, state, state.plan)
    return _clone(self)


@wraps(_combined)
def _check_combined(self, operation_name):
    if not is_plan(self) or self._query.combinator:
        _combined(self, operation_name)


_operator_guard = _core._OrmGuard(
    (
        *django_hooks(
            (QuerySet,), ("_check_operator_queryset", "_merge_sanity_check", "_merge_known_related_objects")
        ).values(),
        *django_hooks((Query,), ("combine", "can_filter", "is_empty")).values(),
    )
)


def _operator_operand(plan):
    """Rebuild a local WHERE from the frozen inputs, without creating a SQL Query."""
    clauses = []
    order = None
    reverse = False
    for operation, args, kwargs in plan.steps(Q):
        if operation in ("filter", "exclude"):
            clauses.append(Q(*args, _negated=operation == "exclude", **kwargs))
        elif operation == "order_by":
            order = args
        elif operation == "reverse":
            reverse = not reverse
        elif operation not in ("values", "distinct"):
            return None
    # Query.combine() treats an unfiltered operand as TRUE. Q() alone
    # disappears from a Q tree, which would give the wrong OR and XOR.
    condition = Q(*clauses) if plan.lookups() else ~Q(pk__in=())
    return condition, order, reverse


def _operator_rows(qs, other, connector):
    left = pending(qs)
    right = pending(other)
    if (
        left is None
        or right is None
        or left.model is not right.model
        or left.combinator is not None
        or right.combinator is not None
        or left.subqueries
        or right.subqueries
        # Query.combine() can allocate or reuse joins differently from Q.
        or type(left.schema) is not _orm_schema.Schema
        or left.schema is not right.schema
        or left.plan.is_sliced
        or right.plan.is_sliced
        or left.plan.has_annotations
        or right.plan.has_annotations
        or qs._fields != other._fields
        or left.plan.distinct_fields != right.plan.distinct_fields
        or not _operator_guard.unchanged()
    ):
        return None
    lhs = _operator_operand(left.plan)
    rhs = _operator_operand(right.plan)
    if lhs is None or rhs is None:
        return None
    condition = Q(lhs[0], rhs[0], _connector=connector)
    plan = left.schema.plan.filter(Q, (condition,), {}, False)
    if plan is None or not left.schema.can_filter(plan.lookups()):
        return None
    # Django keeps the left projection and reverse flag. A nonempty
    # explicit ordering on the right takes precedence over the left.
    if qs._fields is not None and (plan := plan.project(qs._fields)) is None:
        return None
    if (fields := left.plan.distinct_fields) is not None and (plan := plan.distinct(fields)) is None:
        return None
    if (order := rhs[1] or lhs[1]) is not None and (plan := plan.order_by(order)) is None:
        return None
    if lhs[2] and (plan := plan.reverse()) is None:
        return None
    sources = _share(qs), _share(other)
    return _copy(qs, left, plan, _Sharing(sources, connector=connector))


def _operator(original, connector):
    @wraps(original)
    def combine(self, other):
        if (result := _operator_rows(self, other, connector)) is not None:
            return result
        return original(self, other)

    return combine


def _combine(qs, combinator, others, include_all=False):
    # Leave .none() and custom QuerySets to the original methods.
    if not others or type(include_all) is not bool or (state := pending(qs)) is None:
        return None
    parts = [state]
    for other in others:
        if (part := pending(other)) is None:
            return None
        parts.append(part)
    # A slice of no rows is an EmptyQuerySet. Django can return an operand without a set operation.
    if combinator == "union":
        if state.plan.is_empty:
            others = [other for other, part in zip(others, parts[1:], strict=True) if not part.plan.is_empty]
            if len(others) < 2:
                return others[0] if others else qs
            return _combine(others[0], combinator, others[1:], include_all)
    else:
        for operand, part in zip((qs, *others), parts, strict=True):
            if part.plan.is_empty:
                return operand
            if combinator == "difference":
                break
    # Each operand keeps its own schema. The result has the columns of the first operand.
    if (plan := state.plan.combine_queries(combinator, [part.plan for part in parts[1:]], include_all)) is None:
        return None
    subqueries = tuple(operand for part in parts for operand in part.subqueries)
    # Link only successful set operations. Never change the cached empty
    # plan, even when the same queryset appears more than once.
    sources = tuple(_share_operand(operand) for operand in (qs, *others))
    state = state._replace(combinator=combinator, subqueries=subqueries)
    return _copy(qs, state, plan, _Sharing(sources))


@wraps(_union)
def _union_rows(self, *other_qs, all=False):
    if not other_qs and pending(self) is not None:
        return self
    if (result := _combine(self, "union", other_qs, all)) is not None:
        return result
    return _union(self, *other_qs, all=all)


@wraps(_intersection)
def _intersection_rows(self, *other_qs):
    if (result := _combine(self, "intersection", other_qs)) is not None:
        return result
    return _intersection(self, *other_qs)


@wraps(_difference)
def _difference_rows(self, *other_qs):
    if (result := _combine(self, "difference", other_qs)) is not None:
        return result
    return _difference(self, *other_qs)


def _expand(state, schema):
    """Extend the graph only when the current plan couldn't resolve a path."""
    if schema is None or schema is state.schema:
        return None
    plan = state.plan.with_joins(schema.plan)
    if plan is not None:
        # The operands of a set operation keep their own graphs.
        sharing = state.sharing if state.combinator else None
        return _Pending(state.model, schema, plan, False, state.combinator, state.subqueries, sharing)
    return None


def _filter_plan(state, args, kwargs, negate):
    plan = state.plan.filter(Q, args, kwargs, negate)
    if plan is None and not state.plan.is_sliced:
        inputs = _orm_expressions.comparison_inputs(state, kwargs) if not negate and not args else None
        if inputs is not None:
            if (plan := _orm_expressions.compare(state, inputs)) is not None:
                return state, plan
            keys = _orm_expressions.comparison_fields(inputs)
        else:
            keys = _orm_relations.filter_keys(args, kwargs)
        if (extended := _expand(state, _orm_relations.for_fields(state.schema, keys))) is not None:
            state = extended
            plan = (
                _orm_expressions.compare(state, inputs)
                if inputs is not None
                else state.plan.filter(Q, args, kwargs, negate)
            )
        if plan is None and (args or negate) and (operands := _orm_expressions.filter_operands(state, args, kwargs)):
            mapped, fields = operands
            plan = state.plan.filter(Q, *mapped, negate)
            if plan is None and (extended := _expand(state, _orm_relations.for_fields(state.schema, fields))):
                state = extended
                plan = state.plan.filter(Q, *mapped, negate)
        if plan is None and (normalized := _orm_relations.instance_filter(state.schema, args, kwargs)) is not None:
            plan = state.plan.filter(Q, *normalized, negate)
        if plan is None:
            return _orm_subqueries.filter_plan(state, args, kwargs, negate, pending)
    return state, plan


def _order_plan(state, fields):
    keys = args = fields
    plan = state.plan.order_by(fields)
    if plan is None and not state.plan.is_sliced:
        order = "order_by"
        args = (fields,)
        if any(map(_orm_ordering.is_expression, fields)):
            if (described := _orm_ordering.inputs(fields)) is None:
                return state, None
            order = "order_by_expressions"
            args = fields, described, Q
            keys = tuple(_orm_ordering.fields(described))
            plan = state.plan.order_by_expressions(*args)
        if (
            plan is None
            and (extended := _expand(state, _orm_relations.for_fields(state.schema, keys, order=True))) is not None
        ):
            state = extended
            plan = getattr(state.plan, order)(*args)
    return state, plan


@wraps(_inplace)
def _append_filter(self, negate, args, kwargs):
    """Django has already handled cloning, slicing and deferred filters."""
    if (
        type(self) is QuerySet
        and negate is False
        and type(args) is tuple
        and not args
        and type(kwargs) is dict
        and len(kwargs) == 1
        and (loop := _get_running_loop()) is not None
        and (type(loop) is WorkerLoop or _orm_runtime.installed)
        and _orm_root.single_filter(self, next(iter(kwargs.items())))
    ):
        return
    return _inplace(self, negate, args, kwargs)


@wraps(_filter)
def filter_rows(self, negate, args, kwargs):
    state = _branch(self)
    if state is not None and type(args) is tuple and type(kwargs) is dict and _orm_root.standard_filter():
        if args or kwargs:
            state, plan = _filter_plan(state, args, kwargs, negate)
        else:
            plan = state.plan
        if (
            plan is not None
            and state.schema.can_filter(plan.lookups(True))
            and (not plan.has_annotations or _orm_expressions.unchanged(plan))
            # Django chooses the lookup of an annotation when filter() runs.
            and (not state.subqueries or _orm_subqueries.lookups(state.subqueries) is not None)
        ):
            return _copy(self, state, plan)
        if not state.plan.is_sliced:
            clone = _copy(self, state, None)
            clone._filter_or_exclude_inplace(negate, args, kwargs)
            return clone
    if type(current := self._query) is _Pending:
        # Django's complex_filter({}) writes directly to _query.
        self._query = current.resolve()
    return _filter(self, negate, args, kwargs)


@wraps(_order_by)
def order_rows(self, *field_names):
    state = _branch(self)
    if state is None or state.plan.is_sliced or not _orm_root.standard_order():
        return _order_by(self, *field_names)
    state, plan = _order_plan(state, field_names)
    clone = _copy(self, state, plan)
    if plan is None:
        _apply_ordering(clone.query, field_names)
    return clone


@wraps(_distinct)
def _distinct_rows(self, *field_names):
    state = _branch(self)
    if state is not None and state.combinator is None and not state.plan.is_sliced:
        plan = state.plan.distinct(field_names)
        if (
            plan is None
            and (extended := _expand(state, _orm_relations.for_fields(state.schema, field_names))) is not None
        ):
            state = extended
            plan = state.plan.distinct(field_names)
        if plan is not None:
            return _copy(self, state, plan)
    return _distinct(self, *field_names)


def _load_rows(qs, fields, defer):
    state = _branch(qs)
    if state is None or qs._fields is not None or not fields:
        return None
    plan = _orm_projection.load(state.plan, state.schema, fields, defer)
    return None if plan is None else _copy(qs, state, plan)


@wraps(_only)
def _only_rows(self, *fields):
    clone = _load_rows(self, fields, False)
    return _only(self, *fields) if clone is None else clone


@wraps(_defer)
def _defer_rows(self, *fields):
    clone = _load_rows(self, fields, True)
    return _defer(self, *fields) if clone is None else clone


def _select_plan(state, fields):
    plan = state.plan.select_related(fields)
    if plan is None or (loading := plan.loading) is None:
        return plan
    attributes = _orm_projection.loaded_attributes(state.schema, *loading)
    return None if attributes is None or attributes[1] is None else plan.load_related(attributes[1])


@wraps(_select_related)
def _related(self, *fields):
    state = _branch(self)
    if state is not None and self._fields is None:
        schema = _orm_relations.select_related(state.schema, fields)
        if schema is not state.schema:
            state = _expand(state, schema)
        if state is not None and (plan := _select_plan(state, fields)) is not None:
            if not fields and django.VERSION >= (6, 1):
                django_query.warn_about_external_use(
                    "Calling select_related() with no arguments is deprecated. Specify the fields to fetch instead.",
                    category=django_query.RemovedInDjango2028Warning,
                    skip_name_prefixes=("django.db.models", __name__),
                )
            return _copy(self, state, plan)
    return _select_related(self, *fields)


@wraps(_reverse)
def _reverse_rows(self):
    state = _branch(self)
    if state is not None and (plan := state.plan.reverse()) is not None:
        return _copy(self, state, plan)
    return _reverse(self)


def _annotation_plan(state, args, kwargs, select):
    if not _orm_root.standard_path():
        return state, None
    original = state
    if type(kwargs) is dict:
        state, kwargs = _orm_subqueries.annotations(state, kwargs)
    inputs = _orm_expressions.bindings(state, args, kwargs, select)
    if inputs is None:
        return original, None
    plan = _orm_expressions.plan_for(state, inputs, select)
    if plan is None:
        schema = _orm_relations.for_fields(state.schema, _orm_expressions.fields(inputs))
        if (extended := _expand(state, schema)) is not None:
            state = extended
            plan = _orm_expressions.plan_for(state, inputs, select)
    return (state, plan) if plan is not None else (original, None)


@wraps(_annotate)
def _annotate_rows(self, args, kwargs, select=True):
    state = _branch(self)
    if state is not None:
        state, plan = _annotation_plan(state, args, kwargs, select)
        if plan is not None:
            return _copy(self, state, plan)
    return _annotate(self, args, kwargs, select=select)


@wraps(_values)
def _project(self, *fields, **expressions):
    # Django validates flat, named, duplicate aliases and expressions before _values().
    state = _branch(self)
    if state is not None and (fields or state.schema.names) and _orm_root.standard_projection():
        initial = state.plan
        if expressions:
            state, initial = _annotation_plan(state, (), expressions, True)
            if initial is None:
                return _values(self, *fields, **expressions)
        plan = initial.project(fields)
        if plan is None:
            source = state._replace(plan=initial, chained=False) if expressions else state
            if (extended := _expand(source, _orm_relations.for_fields(state.schema, fields))) is not None:
                state = extended
                plan = state.plan.project(fields)
        if plan is not None:
            clone = _copy(self, state, plan)
            clone._fields = fields
            return clone
    return _values(self, *fields, **expressions)


def slice_plan(qs, start, stop):
    """Clone the pending plan without resolving a Django query on a miss."""
    if (
        (start is None or type(start) is int and 0 <= start <= sys.maxsize)
        and (stop is None or type(stop) is int and 0 <= stop <= sys.maxsize)
        and qs._result_cache is None
        and (state := _branch(qs)) is not None
        and (plan := state.plan.slice(start or 0, stop)) is not None
    ):
        return _copy(qs, state, plan)
    return None


@wraps(_getitem)
def _slice(self, k):
    if type(k) is slice and k.step is None and (clone := slice_plan(self, k.start, k.stop)) is not None:
        return clone
    return _getitem(self, k)


# These reads of none() need no columns. aggregate() returns its defaults.
_EMPTY_TERMINALS = frozenset(("aggregate", "all", "count", "exists"))


def filtered_plan(qs, terminal):
    """Use a concrete query for one terminal operation and leave it attached to its owner."""
    if not plain_read(qs, terminal=terminal) or (qs._for_write and terminal != "write"):
        return None
    return _lowered(qs, terminal) if terminal == "write" else _orm_reuse.read(qs, terminal, _lowered)


def _lowered(qs, terminal, repeated=False):
    if _orm_combined.is_combined(qs._query):
        lowered = _orm_combined.lower(qs, terminal)
        return None if lowered is None else _combined_state(qs.model, lowered)
    lowered = _orm_terminal.lower(qs, terminal, repeated)
    if lowered is None:
        return None
    schema, plan, operands = lowered
    return _Pending(qs.model, schema, plan, subqueries=_orm_subqueries.nested(operands) if operands else ())


def _combined_state(model, lowered):
    schema, plan, operands, combinator, parts = lowered
    if combinator is None:
        return _Pending(model, schema, plan, subqueries=_orm_subqueries.nested(operands) if operands else ())
    sharing = _Sharing(tuple(_combined_state(None, part) for part in parts))
    return _Pending(model, schema, plan, combinator=combinator, sharing=sharing)


def _scalar_keywords(kwargs):
    if type(kwargs) is not dict:
        return False
    for key, value in kwargs.items():
        if type(key) is not str:
            return False
        cls = type(value)
        if cls is not int and cls is not str and cls is not bool and cls is not float and value is not None:
            return False
    return True


def _annotations_lower(query, terminal):
    """Reject an expression that only a compiler can render, before the other checks of the state."""
    data = object.__getattribute__(query, "__dict__")
    for key in data:
        if type(key) is not str:
            return False
    annotations = data.get("annotations")
    return type(annotations) is dict and (
        not annotations
        or _orm_expressions.may_lower(annotations)
        or (_orm_expressions.may_lower(annotations, True) and _orm_reuse.repeated(query, terminal))
    )


def can_iterate(qs, warm):
    """Cheap rejection only. The terminal still validates the live query and every shared lookup."""
    if not enabled or (type(qs) is not QuerySet and not standard_queryset(qs)):
        return False
    if type(query := qs._query) is _Pending:
        return True
    if not warm or type(qs) is not QuerySet or not _orm_root.possible_root(query, filtered=True):
        return False
    return _annotations_lower(query, "all")


def _stable_rows(qs, schema):
    # Public iteration retains this Query. _retain() adds the joins of
    # select_related(). Ordering by a foreign key's attname can add another
    # alias, with a final reference count of zero.
    data = vars(qs._query)
    paths = ()
    if type(schema) is _orm_relations.RelatedSchema:
        # _retain() adds these joins to a query that selects model rows.
        # Django adds the sort columns of a set operation to its first operand.
        paths = schema.paths if qs._fields is None and not data.get("combinator") else ()
        schema = schema.base
    # With a local plan, lower() has already proved that all non-base
    # aliases are trimmed. No local column below can reactivate them.
    if not schema.names:
        return False
    order = data.get("order_by", ())
    if not order and data.get("default_ordering", True):
        if data.get("group_by") is None:
            order = schema._ordering
        elif _orm_schema.schema_for(qs.model) is None:
            # Django does not sort a group by Meta.ordering, but it adds the joins.
            return False
    if any(map(_orm_ordering.is_expression, order)):
        # Django resolves a condition against the Query of the caller.
        if (described := _orm_ordering.inputs(order)) is None or _orm_ordering.conditional(described):
            return False
        order = tuple(_orm_ordering.fields(described))
    for key in order:
        name = key.removeprefix("-")
        if name in data["annotations"]:
            continue
        if qs._fields is not None and name not in qs._fields:
            return False
        if name == "pk":
            name = schema._pk.attname
        if name.rpartition("__")[0] in paths:
            continue
        if name not in schema.names or schema.names.index(name) in schema._targets:
            return False
    return True


def _retain(qs, schema=None):
    """Fill the caches that Django's compiler leaves on a public query."""
    query = qs._query
    if qs._fields is None:
        aliases = query.alias_map
        joined = type(schema) is _orm_relations.RelatedSchema and any(
            table._table not in aliases for table in schema.tables
        )
        if joined or not aliases:
            # The compiler adds the aliases that it needs, then restores the reference counts.
            counts = query.alias_refcount.copy()
            alias = query.get_initial_alias()
            if joined:
                for path in schema.paths:
                    query.setup_joins(path.split("__"), qs.model._meta, alias)
            query.reset_refcounts(counts)
    # DISTINCT ON and an unused Meta.ordering of a group resolve their names from the base table.
    if qs._fields is None or (
        query.combinator is None
        and (
            query.distinct_fields
            or (
                query.group_by is not None and not query.order_by and query.default_ordering and qs.model._meta.ordering
            )
        )
    ):
        _ = query.base_table
    if query.annotations:
        _orm_correlated.retain(query.annotation_select)
        _orm_expressions.retain(query)
    # The resolved compiler copies the WHERE container but shares its
    # simple leaves and keeps the model selection's base alias.
    _retain_lookups(query)


def _retain_lookups(query):
    for lookup in query.where.children:
        _ = lookup.contains_aggregate, lookup.contains_over_clause
    for part in query.combined_queries:
        _retain_lookups(part)


def _stable_operands(qs, state):
    """Check the query of a set operation and each operand that Django compiles in place."""
    return _stable_rows(qs, state.schema) and (
        not state.combinator
        # The plan of an operand has the joins of a related Meta.ordering, even if Django does not add them.
        or _orm_schema.schema_for(qs.model) is not None
        and all(
            # Django compiles the operands of a nested intersection or difference only up to an empty one.
            part.combinator in (None, "union") and _stable_operands(view, part)
            for view, part in _live_operands(qs, state)
        )
    )


def _live_operands(qs, state):
    # values() on the result applies to a clone of an operand without its own columns.
    for view, part in zip(_orm_combined.operands(qs._query), state.sharing.parts, strict=True):
        if not qs._fields or view._fields:
            yield view, part


def _retain_operands(qs, state, sql):
    if state.combinator in ("intersection", "difference") and not sql:
        # Django stopped at an empty operand. It did not prepare the others.
        return False
    _retain(qs, state.schema)
    if state.combinator:
        for view, part in _live_operands(qs, state):
            _retain_operands(view, part, True)
    return True


def _adapters(state, plan, wrapper, checked=None, summary=None):
    """Check the live lookups, fields and backend of a plan. Return the adapters and the expression lookups."""
    schema = state.schema
    if plan.loaded is not None and not _orm_projection.standard_loading():
        return None
    if plan is not checked and not _orm_ordering.unchanged(plan):
        return None
    lookups = plan.lookups()
    expressions = plan.expression_lookups() if plan.has_annotations else None
    checks = lookups
    operands = ()
    if state.combinator:
        operands = [_adapters(part, part.plan, wrapper, part.plan if checked else None) for part in state.sharing.parts]
        if None in operands:
            return None
    elif state.subqueries:
        nested = _orm_subqueries.lookups(state.subqueries, wrapper)
        if nested is None:
            return None
        checks += nested
    if expressions:
        checks += tuple((0, name) for _, name in expressions)
    if summary is not None:
        checks += summary.lookups + tuple((0, name) for _, name in summary.expression_lookups)
    if expressions is not None or summary is not None or state.combinator:
        needs = plan.needs if summary is None else plan.needs | summary.needs
        if needs and (zone := _orm_temporal.zone_lookups(needs, wrapper.ops)) is None:
            return None
        checks += zone if needs else ()
    adapters = _orm_postgres.integer_adapters(wrapper, checks, read=True)
    # A different plan or a pending QuerySet needs the full schema check.
    if adapters is None or (plan is not checked and not schema.accepts(lookups)):
        return None
    # A terminal operation can add a join after lowering a concrete Query.
    # Subquery operands retain their own graphs, even on a local outer query.
    joined = type(schema) is _orm_relations.RelatedSchema
    nested_join = state.subqueries and any(
        type(inner.schema) is _orm_relations.RelatedSchema and inner.schema.paths for inner, *_ in state.subqueries
    )
    if ((joined and schema.paths) or nested_join) and not _orm_postgres.supports_joins(wrapper):
        return None
    if state.combinator and not _orm_postgres.supports_combinations(wrapper):
        return None
    if expressions is not None and not _orm_expressions.backend_ok(plan, wrapper, expressions):
        return None
    # Only the operand that uses a time zone or a year asks for the longer tuple.
    return max((adapters, *(found for found, _ in operands)), key=len), expressions


def _summary_plan(state, columns):
    summary = _orm_summary.resolve(state.schema, state.plan, columns)
    if summary is None:
        schema = _orm_relations.for_fields(state.schema, _orm_summary.paths(columns))
        if (extended := _expand(state, schema)) is not None:
            state = extended
            summary = _orm_summary.resolve(state.schema, state.plan, columns)
    return state, summary


def _compile_summary(plan, summary, columns, wrapper, adapters):
    if not _orm_summary.supported(plan, summary, columns, wrapper):
        return None
    statement = plan.compile_summary(summary, adapters)
    # Django sends a statement if an expression has no value for an empty result.
    if statement is None or not (statement[0] or summary.known_empty):
        return None
    return *statement, summary


def compile_select(qs, wrapper, terminal, args=(), kwargs=None, *, private=False):
    """Return SQL, fresh parameters and result metadata. A miss leaves the query untouched."""
    if not enabled or not _orm_root.standard_terminal(terminal):
        return None
    summary = None
    if terminal == "aggregate" and (columns := _orm_summary.inputs(qs.model, args, kwargs)) is None:
        return None
    checked = concrete_schema = None
    state = pending(qs) if terminal == "all" else _branch(qs)
    if state is None:
        if type(qs) is not QuerySet or type(qs._query) is not Query:
            return None
        public = terminal == "all" and not private
        if terminal in _EMPTY_TERMINALS and plain_read(qs, terminal=terminal) and _orm_terminal.empty(qs):
            if public:
                if not _stable_rows(qs, _orm_schema.schema_for(qs.model)):
                    return None
                _retain(qs)
            if terminal == "aggregate" and (summary := _orm_summary.empty(qs, columns)) is None:
                return None
            return "", (), summary
        state = filtered_plan(qs, terminal)
        if state is None or (public and not _stable_operands(qs, state)):
            return None
        checked = state.plan
        concrete_schema = state.schema
    plan = state.plan
    if terminal in ("earliest", "latest"):
        if not _orm_root.standard_order():
            return None
        fields = args or qs.model._meta.get_latest_by
        if type(fields) is str:
            fields = (fields,)
        elif type(fields) is list:
            fields = tuple(fields)
        if type(fields) is not tuple or not fields:
            return None
        state, plan = _order_plan(state, fields)
        if plan is None:
            return None
        # Explicit names accepted by this same plan use the columns
        # checked above. Recheck a new join or Meta.get_latest_by.
        if args and state.plan is checked:
            checked = plan
        terminal = "first" if terminal == "earliest" else "last"
    elif terminal == "get":
        if not _orm_root.standard_filter():
            return None
        if args or kwargs:
            state, plan = _filter_plan(state, args, kwargs, False)
            if plan is None:
                return None
            # A scalar filter on the same table cannot run an expression
            # hook. Validate the new lookups against the live registry.
            if state.plan is checked and not args and _scalar_keywords(kwargs):
                if not state.schema.can_filter(plan.lookups(True)):
                    return None
                checked = plan
    elif terminal == "aggregate":
        state, summary = _summary_plan(state, columns)
        if summary is None:
            return None
        plan = state.plan
    schema = state.schema
    # A terminal filter or ordering can reuse a trimmed join with its own
    # ON clause. Let Django resolve any new paths against existing aliases.
    if concrete_schema is not None and schema is not concrete_schema and len(qs._query.alias_map) > 1:
        return None
    if (ready := _adapters(state, plan, wrapper, checked, summary)) is None:
        return None
    adapters, expressions = ready
    joined = type(schema) is _orm_relations.RelatedSchema
    # Django's ValuesListIterable exposes extra combined ORDER BY columns.
    # Models and dictionaries take only their own columns from those same rows.
    hidden = state.combinator is not None and qs._iterable_class in (ModelIterable, django_query.ValuesIterable)
    if expressions is not None:
        if summary is not None:
            return _compile_summary(plan, summary, columns, wrapper, adapters)
        shape = None
        if terminal not in ("count", "exists"):
            shape = _orm_expressions.row_shape(qs, schema, plan, hidden)
            if shape is None:
                return None
        statement = plan.compile(terminal, adapters)
        if statement is None:
            return None
        if terminal == "all" and checked is not None and not private and not _retain_operands(qs, state, statement[0]):
            return None
        return *statement, shape
    if summary is not None:
        return _compile_summary(plan, summary, columns, wrapper, adapters)
    names = None
    related = False
    if terminal not in ("count", "exists"):
        names = qs._fields or plan.loaded or schema.names
        if (qs._fields is None) != (qs._iterable_class is ModelIterable):
            return None
        # related_shape checks the root model and each child together.
        related = qs._fields is None and joined and schema.children
        if not related and not native_supported(qs, names):
            return None
    statement = plan.compile(terminal, adapters)
    if statement is None:
        return None
    if related:
        related = _orm_projection.loaded_children(plan, schema)
        shape = related_shape(qs, names, related)
        if shape is None:
            return None
    else:
        shape = native_shape(qs, names) if names is not None else None
    if names is not None and (hidden or plan.distinct_fields == ()):
        shape = ProjectedRows(shape, names, related or ())
    if names is not None and schema.conversions:
        shape = with_converters(shape, schema.related_names if related else names, schema.conversions)
    if terminal == "all" and checked is not None and not private and not _retain_operands(qs, state, statement[0]):
        return None
    return *statement, shape


_HOOKS = (
    ("__init__", _init, _start),
    ("_clone", _clone, _clone_plan),
    ("_not_support_combined_queries", _combined, _check_combined),
    ("__and__", QuerySet.__and__, _operator(QuerySet.__and__, Q.AND)),
    ("__or__", QuerySet.__or__, _operator(QuerySet.__or__, Q.OR)),
    ("__xor__", QuerySet.__xor__, _operator(QuerySet.__xor__, Q.XOR)),
    ("union", _union, _union_rows),
    ("intersection", _intersection, _intersection_rows),
    ("difference", _difference, _difference_rows),
    ("_filter_or_exclude", _filter, filter_rows),
    ("_filter_or_exclude_inplace", _inplace, _append_filter),
    ("order_by", _order_by, order_rows),
    ("distinct", _distinct, _distinct_rows),
    ("only", _only, _only_rows),
    ("defer", _defer, _defer_rows),
    ("select_related", _select_related, _related),
    ("reverse", _reverse, _reverse_rows),
    ("_values", _values, _project),
    ("_annotate", _annotate, _annotate_rows),
    ("__getitem__", _getitem, _slice),
)


_ACTIVE = (
    *_BASE,
    *Q_HOOKS,
    constants(QuerySet, ("__new__",), query=_resolve, **{name: native for name, _, native in _HOOKS}),
)
# Concrete roots already check QUERY_HOOKS in untouched().
_root_active = _core._OrmGuard(_ACTIVE)
_active = _core._OrmGuard((*_ACTIVE, *_orm_root.QUERY_HOOKS))


def configure(reads: bool) -> None:
    """Keep third-party QuerySet methods in control."""
    global enabled, resolved_only
    setting = getattr(settings, SETTING, True)
    if type(setting) is not bool:
        raise ImproperlyConfigured(f"{SETTING} must be a bool, got {type(setting).__name__} {setting!r}.")
    _empty.cache_clear()
    _orm_schema.clear()
    _orm_relations.clear()
    _orm_postgres.clear()
    _orm_reuse.clear()
    supported = (
        reads
        and setting
        and any(db.get("ENGINE") in _orm_postgres.READ_ENGINES for db in connections.settings.values())
        and _originals.unchanged()
        and _resolve is not None
        and stock("query", _query.fget)
        and stock("query", _query.fset)
        and (vars(QuerySet).get("query") is _query or vars(QuerySet).get("query") is _resolve)
        and all(
            type(original) is FunctionType
            and stock(name, original)
            and original.__qualname__ == f"QuerySet.{name}"
            and (vars(QuerySet).get(name) is original or vars(QuerySet).get(name) is native)
            for name, original, native in _HOOKS
        )
    )
    # PostGIS can compile resolved reads. Keep Django's QuerySet methods
    # for query construction when there are no plain PostgreSQL aliases.
    enabled = supported and any(
        db.get("ENGINE") == "django.db.backends.postgresql" for db in connections.settings.values()
    )
    resolved_only = supported and not enabled
    if enabled:
        # Leave the passive getter in place for queries built before a setting change.
        QuerySet.query = _resolve
    for name, original, native in _HOOKS:
        if enabled:
            setattr(QuerySet, name, native)
        elif vars(QuerySet).get(name) is native:
            setattr(QuerySet, name, original)
