"""Build immutable reads before Django allocates a SQL Query.

The public object is still a QuerySet. Its first request for a Django Query
replays the validated operations. All subsequent changes use that Query.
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
from django.db.models import Q, QuerySet
from django.db.models import query as django_query
from django.db.models.query import ModelIterable
from django.db.models.sql.query import Query

from . import _core, _orm_aggregates, _orm_expressions, _orm_postgres, _orm_relations, _orm_runtime, _orm_schema
from ._orm_hooks import Q_HOOKS, constants, django_hooks, stock
from ._orm_queryset import add_local_lookup, standard_queryset
from ._orm_rows import native_shape, native_supported, related_shape, with_converters
from ._worker_loop import WorkerLoop

SETTING = "BOLT_ASYNC_ORM_NATIVE"
enabled = False

_init = QuerySet.__init__
_clone = QuerySet._clone
_query = vars(QuerySet).get("query")
_combined = QuerySet._not_support_combined_queries
_filter = QuerySet._filter_or_exclude
_order_by = QuerySet.order_by
_select_related = QuerySet.select_related
_reverse = QuerySet.reverse
_values = QuerySet._values
_annotate = QuerySet._annotate
_getitem = QuerySet.__getitem__
# Keep these references live. A manager or instrumentation library can
# replace a method after the server starts.
_BASE = (
    *django_hooks((QuerySet,), ("_chain", "filter", "exclude", "_filter_or_exclude_inplace")).values(),
    *django_hooks(
        (Query,),
        (
            "__init__",
            "chain",
            "clone",
            "add_q",
            "_add_q",
            "build_filter",
            "_get_col",
            "build_lookup",
            "set_values",
            "add_ordering",
            "set_limits",
        ),
    ).values(),
)
_originals = _core._OrmGuard(_BASE)


def _unpickle(query):
    return query


def _restore_lookups(query, condition, changed, reuse, negated=False):
    """Django binds lookup classes when filter() runs. Keep that choice on replay."""
    opts = query.get_meta()
    negated ^= condition.negated
    for i, child in enumerate(condition.children):
        if type(child) is Q:
            _restore_lookups(query, child, changed, reuse, negated)
            continue
        key, value = child
        suffix, parts, _ = query.solve_lookup_type(key)
        lookup = suffix[0] if suffix else "exact"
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
        if value is None:
            expression = classes["isnull"](column, True)
        else:
            expression = classes[lookup](column, value)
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


class _Pending(NamedTuple):
    """A read-only snapshot. Resolving it gives the caller a private Django query."""

    model: type
    schema: _orm_schema.Schema | _orm_relations.RelatedSchema
    plan: _core._OrmQuery
    chained: bool = False

    def resolve(self, query_class=Query):
        # Replay into one fresh Django query. Each operation starts with its
        # own aliases, as it would after Query.chain().
        query = query_class(self.model)
        if self.plan is self.schema.plan:
            return query
        changed = self.schema.changed_lookups(self.plan.lookups())
        projected = False
        for operation, args, kwargs in self.plan.steps(Q):
            query.used_aliases.clear()
            if operation == "slice":
                query.set_limits(*args)
            elif operation == "reverse":
                query.standard_ordering = not query.standard_ordering
            elif operation == "order_by":
                _apply_ordering(query, args)
            elif operation == "values":
                query.set_values(args)
                projected = True
            elif operation in ("annotate", "alias"):
                _orm_expressions.replay(
                    query,
                    args,
                    operation == "annotate",
                    projected,
                    lambda condition: _restore_lookups(query, condition, changed, None) if changed else None,
                )
            elif operation == "compare":
                _orm_expressions.replay_comparison(query, kwargs)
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
                if operation == "filter" and not args and len(kwargs) == 1 and not changed:
                    # Use the same local lookup as get(). A relation or Q can
                    # require Django's regular join and negation rules.
                    key, value = next(iter(kwargs.items()))
                    name, _, lookup = key.partition("__")
                    opts = self.model._meta
                    field = opts.pk if name == "pk" else opts.get_field(name)
                    if not field.is_relation and _originals.unchanged():
                        add_local_lookup(query, field, value, lookup)
                        continue
                # This step already used Django's standard Q semantics. Rebuild
                # its children directly if an application replaced the constructor.
                condition = Q.create(children=[*args, *sorted(kwargs.items())], negated=operation == "exclude")
                if changed:
                    _restore_lookups(query, condition, changed, query.used_aliases)
                query.add_q(condition)
        if self.chained or query_class is not Query:
            query.used_aliases.clear()
        return query

    def __deepcopy__(self, memo):
        return self.resolve()

    def __reduce__(self):
        return _unpickle, (self.resolve(),)


def _get_query(self):
    if type(pending := self._query) is _Pending:
        self._query = pending.resolve()
    return _query.fget(self)


_resolve = _query.getter(_get_query) if type(_query) is property else None


@lru_cache(maxsize=128)
def _empty(model, schema):
    """Share the empty read only. No hints, database, filters or results belong to it."""
    return _Pending(model, schema, schema.plan)


@wraps(_init)
def _start(self, model=None, query=None, using=None, hints=None):
    if (
        query is None
        and (loop := _get_running_loop()) is not None
        and (type(loop) is WorkerLoop or _orm_runtime.installed)
        and QuerySet.query is _resolve
        and (type(self) is QuerySet or standard_queryset(self))
        and (schema := _orm_schema.schema_for(model) or _orm_relations.ordered_schema_for(model)) is not None
    ):
        query = _empty(model, schema)
    _init(self, model, query, using, hints)


def is_plan(qs):
    return enabled and (type(qs) is QuerySet or standard_queryset(qs)) and type(qs._query) is _Pending


def direct(qs, rows):
    """Check a sync_to_async call before it leaves the Django executor path."""
    state = pending(qs)
    if state is None or not state.schema.accepts(state.plan.lookups()):
        return False
    if state.plan.has_annotations:
        # Django can call a property setter when assigning an annotation.
        return _orm_expressions.unchanged(state.plan) and (
            not rows or _orm_expressions.row_shape(qs, state.schema, state.plan) is not None
        )
    if not rows:
        return True
    schema = state.schema
    if qs._fields is None and type(schema) is _orm_relations.RelatedSchema and schema.children:
        return related_shape(qs, schema.names, schema.children) is not None
    return native_supported(qs, qs._fields or schema.names)


def pending(qs):
    """An explicit Query or any access to qs.query ends native construction."""
    if (
        (type(qs) is QuerySet or standard_queryset(qs))
        and type(current := qs._query) is _Pending
        and current.model is qs.model
        and not qs._sticky_filter
        and not qs._defer_next_filter
        and qs._deferred_filter is None
        and type(qs._for_write) is bool
        and not qs._known_related_objects
        and type(qs._prefetch_related_lookups) is tuple
        and getattr(qs, "_cloning_enabled", True)
        and (type(qs) is not QuerySet or standard_queryset(qs))
        and _active.unchanged()
    ):
        return current
    return None


def _copy(qs, state, plan):
    # Match QuerySet._clone for a read without sticky filters.
    if plan is None:
        # Materialize just the child. Its private query is already a fresh
        # copy, so no Query.chain() or change to the parent is necessary.
        query = state.resolve()
        query.used_aliases.clear()
    elif plan is state.plan and (state.chained or plan is state.schema.plan):
        # An empty plan has no aliases. A chained plan already clears them on replay.
        query = state
    else:
        query = _Pending(qs.model, state.schema, plan, plan is state.plan)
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
        return _copy(self, state, state.plan)
    return _clone(self)


@wraps(_combined)
def _check_combined(self, operation_name):
    # A combined query always has a Django Query.
    if not is_plan(self):
        _combined(self, operation_name)


def _expand(state, schema):
    """Extend the graph only when the current plan couldn't resolve a path."""
    if schema is None or schema is state.schema:
        return None
    plan = state.plan.with_joins(schema.plan)
    return _Pending(state.model, schema, plan) if plan is not None else None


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
        if plan is None and (normalized := _orm_relations.instance_filter(state.schema, args, kwargs)) is not None:
            plan = state.plan.filter(Q, *normalized, negate)
    return state, plan


def _order_plan(state, fields):
    plan = state.plan.order_by(fields)
    if (
        plan is None
        and not state.plan.is_sliced
        and (extended := _expand(state, _orm_relations.for_fields(state.schema, fields, order=True))) is not None
    ):
        state = extended
        plan = state.plan.order_by(fields)
    return state, plan


@wraps(_filter)
def filter_rows(self, negate, args, kwargs):
    state = pending(self)
    if state is not None and type(args) is tuple and type(kwargs) is dict:
        if args or kwargs:
            state, plan = _filter_plan(state, args, kwargs, negate)
        else:
            plan = state.plan
        if (
            plan is not None
            and state.schema.can_filter(plan.lookups(True))
            and (not plan.has_annotations or _orm_expressions.unchanged(plan))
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
    state = pending(self)
    if state is None or state.plan.is_sliced:
        return _order_by(self, *field_names)
    state, plan = _order_plan(state, field_names)
    clone = _copy(self, state, plan)
    if plan is None:
        _apply_ordering(clone.query, field_names)
    return clone


@wraps(_select_related)
def _related(self, *fields):
    state = pending(self)
    if state is not None and self._fields is None:
        schema = _orm_relations.select_related(state.schema, fields)
        if schema is not state.schema:
            state = _expand(state, schema)
        if state is not None and (plan := state.plan.select_related(fields)) is not None:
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
    state = pending(self)
    if state is not None and (plan := state.plan.reverse()) is not None:
        return _copy(self, state, plan)
    return _reverse(self)


def _annotation_plan(state, args, kwargs, select):
    inputs = _orm_expressions.bindings(state, args, kwargs, select)
    if inputs is None:
        return state, None
    plan = _orm_expressions.plan_for(state, inputs, select)
    if plan is None:
        schema = _orm_relations.for_fields(state.schema, _orm_expressions.fields(inputs))
        if (extended := _expand(state, schema)) is not None:
            state = extended
            plan = _orm_expressions.plan_for(state, inputs, select)
    return state, plan


@wraps(_annotate)
def _annotate_rows(self, args, kwargs, select=True):
    state = pending(self)
    if state is not None:
        state, plan = _annotation_plan(state, args, kwargs, select)
        if plan is not None:
            return _copy(self, state, plan)
    return _annotate(self, args, kwargs, select=select)


@wraps(_values)
def _project(self, *fields, **expressions):
    # Django validates flat, named, duplicate aliases and expressions before _values().
    state = pending(self)
    if state is not None and (fields or state.schema.names):
        initial = state.plan
        if expressions:
            state, initial = _annotation_plan(state, (), expressions, True)
            if initial is None:
                return _values(self, *fields, **expressions)
        plan = initial.project(fields)
        if plan is None:
            source = _Pending(self.model, state.schema, initial) if expressions else state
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
        and (state := pending(qs)) is not None
        and (plan := state.plan.slice(start or 0, stop)) is not None
    ):
        return _copy(qs, state, plan)
    return None


@wraps(_getitem)
def _slice(self, k):
    if type(k) is slice and k.step is None and (clone := slice_plan(self, k.start, k.stop)) is not None:
        return clone
    return _getitem(self, k)


def compile_select(qs, wrapper, terminal, args=(), kwargs=None):
    """Return SQL, fresh parameters and result metadata. A miss leaves the query untouched."""
    state = pending(qs)
    if state is None or not enabled:
        return None
    plan = state.plan
    if terminal in ("earliest", "latest"):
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
        terminal = "first" if terminal == "earliest" else "last"
    elif terminal == "get" and (args or kwargs):
        state, plan = _filter_plan(state, args, kwargs, False)
        if plan is None:
            return None
    schema = state.schema
    lookups = plan.lookups()
    expressions = plan.expression_lookups() if plan.has_annotations else None
    checks = lookups
    if expressions:
        checks += tuple((0, name) for _, name in expressions)
    adapters = _orm_postgres.integer_adapters(wrapper, checks)
    if adapters is None or not schema.accepts(lookups):
        return None
    if expressions is not None:
        if terminal == "aggregate" or not _orm_expressions.backend_ok(plan, wrapper, expressions):
            return None
        shape = None
        if terminal not in ("count", "exists"):
            shape = _orm_expressions.row_shape(qs, schema, plan)
            if shape is None:
                return None
        statement = plan.compile(terminal, adapters)
        return (*statement, shape) if statement is not None else None
    if terminal == "aggregate":
        if plan.is_sliced:
            return None
        columns = _orm_aggregates.native_summary(qs.model, args, kwargs)
        return plan.compile_summary(columns, adapters) if columns is not None else None
    names = None
    related = False
    if terminal not in ("count", "exists"):
        names = qs._fields or schema.names
        if (qs._fields is None) != (qs._iterable_class is ModelIterable):
            return None
        # related_shape checks the root model and each child together.
        related = qs._fields is None and type(schema) is _orm_relations.RelatedSchema and schema.children
        if not related and not native_supported(qs, names):
            return None
    statement = plan.compile(terminal, adapters)
    if statement is None:
        return None
    if related:
        shape = related_shape(qs, names, schema.children)
        names = schema.related_names
        if shape is None:
            return None
    else:
        shape = native_shape(qs, names) if names is not None else None
    if names is not None and schema.conversions:
        shape = with_converters(shape, names, schema.conversions)
    return *statement, shape


_HOOKS = (
    ("__init__", _init, _start),
    ("_clone", _clone, _clone_plan),
    ("_not_support_combined_queries", _combined, _check_combined),
    ("_filter_or_exclude", _filter, filter_rows),
    ("order_by", _order_by, order_rows),
    ("select_related", _select_related, _related),
    ("reverse", _reverse, _reverse_rows),
    ("_values", _values, _project),
    ("_annotate", _annotate, _annotate_rows),
    ("__getitem__", _getitem, _slice),
)


_active = _core._OrmGuard(
    (
        *_BASE,
        *Q_HOOKS,
        constants(vars(QuerySet), ("__new__",), query=_resolve, **{name: native for name, _, native in _HOOKS}),
    )
)


def configure(reads: bool) -> None:
    """Keep third-party QuerySet methods in control."""
    global enabled
    setting = getattr(settings, SETTING, True)
    if type(setting) is not bool:
        raise ImproperlyConfigured(f"{SETTING} must be a bool, got {type(setting).__name__} {setting!r}.")
    _empty.cache_clear()
    _orm_schema.clear()
    _orm_relations.clear()
    _orm_postgres.clear()
    enabled = (
        reads
        and setting
        and any(db.get("ENGINE") == "django.db.backends.postgresql" for db in connections.settings.values())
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
    if enabled:
        # Leave the passive getter in place for queries built before a setting change.
        QuerySet.query = _resolve
    for name, original, native in _HOOKS:
        if enabled:
            setattr(QuerySet, name, native)
        elif vars(QuerySet).get(name) is native:
            setattr(QuerySet, name, original)
