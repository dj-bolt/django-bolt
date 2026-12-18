"""Compile PostgreSQL statements from already resolved Django query trees.

The QuerySet builder covers operations created on the loop. This entry point
also accepts statements constructed earlier, including by a synchronous
manager. SQL generation and select metadata are a single operation. A decline
leaves the original query and compiler available for Django's normal path.
"""

from __future__ import annotations

from asyncio.events import _get_running_loop
from copy import copy
from functools import lru_cache, partial
from types import FunctionType

import django
from django.core.exceptions import EmptyResultSet, FieldError, FullResultSet
from django.db import DatabaseError, NotSupportedError, connections
from django.db.backends.postgresql import compiler as pg
from django.db.models import (
    BinaryField,
    CharField,
    DateField,
    DateTimeField,
    F,
    ForeignKey,
    ForeignObject,
    Lookup,
    OneToOneField,
    Q,
    QuerySet,
    TextField,
    TimeField,
    Value,
)
from django.db.models.expressions import Col, ColPairs, Exists, NegatedExpression, RawSQL, Ref
from django.db.models.fields.composite import unnest
from django.db.models.fields.reverse_related import ForeignObjectRel, ManyToOneRel, OneToOneRel
from django.db.models.functions import Cast, Random
from django.db.models.lookups import In
from django.db.models.query_utils import select_related_descend
from django.db.models.sql.compiler import PositionRef
from django.db.models.sql.query import Query
from django.db.models.sql.where import WhereNode
from django.db.transaction import TransactionManagementError
from django.utils import tree
from django.utils.functional import cached_property

from . import (
    _core,
    _orm_bulk_expressions,
    _orm_extensions,
    _orm_native,
    _orm_native_writes,
    _orm_nested,
    _orm_write_extensions,
)
from ._orm_contrib import postgres_defaults, resolved_kind, standard
from ._orm_eligibility import (
    _COMPILERS,
    _FIELD_FORMATS,
    _NODES,
    _QUERY_GUARDS,
    can_compile,
    generic_join,
    safe_filters,
)
from ._orm_functions import defaults
from ._orm_generic import DeferredContentTypes
from ._orm_hooks import check_cached, constants, django_hooks, original, stock
from ._orm_parent_writes import joined_where
from ._orm_postgres import default_backend, default_connection, supports_combinations
from ._orm_ranges import date_rhs
from ._orm_relations import loaded_assignment
from ._orm_resolved_json import JSON_LOOKUPS, json_guard, json_path, warn_json_none
from ._orm_resolved_lookups import LOOKUP_GUARDS, LOOKUPS, SCALAR_LOOKUPS, ordinary, tuple_columns
from ._orm_select_params import parameter_formats
from ._orm_temporal import resolved_temporal, year_source

_VERSION = django.VERSION[:2]
GROUPING_HOOK = "allows_group_by_selected_pks_on_model"
READ_COMPILERS = (pg.SQLCompiler, pg.SQLAggregateCompiler)
_RELATIONS = (ForeignKey, OneToOneField, ForeignObject, ForeignObjectRel, ManyToOneRel, OneToOneRel)
_KINDS = {cls: cls.__name__ for cls in (*_NODES, *_COMPILERS, *_COMPILERS.values(), *_RELATIONS, PositionRef)}
_KINDS.update(dict.fromkeys(LOOKUPS, "lookup"))
_KINDS.update(dict.fromkeys(JSON_LOOKUPS, "json_lookup"))
_KINDS.update(json_guard=json_guard, json_path=json_path, warn_json_none=warn_json_none)
_KINDS.update(_orm_bulk_expressions.KINDS)
_KINDS["lookup_guards"] = LOOKUP_GUARDS | {_orm_bulk_expressions._PreparedIn: _orm_bulk_expressions.IN_GUARD}
_KINDS["supports_combinations"] = supports_combinations
_KINDS["year_source"] = year_source
_KINDS["contrib"] = resolved_kind
_KINDS[_orm_extensions.Predicate] = "UserPredicate"
_KINDS["range_date"] = date_rhs
_KINDS[BinaryField] = "BinaryField"
_KINDS[QuerySet] = "QuerySet"
_KINDS["automatic_dates"] = (DateField, DateTimeField, TimeField)
_KINDS["Lookup"] = Lookup
_KINDS["text_fields"] = (CharField, TextField)
_KINDS["fixed_select"] = (ColPairs, Lookup, WhereNode, Exists, NegatedExpression)
_KINDS["field_formats"] = _FIELD_FORMATS
_KINDS["select_params"] = parameter_formats(_NODES)
_KINDS["literal_functions"], _KINDS["literal_aggregates"] = defaults(_NODES)
_KINDS["postgres_defaults"] = postgres_defaults
_KINDS["DatabaseError"] = DatabaseError
_KINDS["EmptyResultSet"] = EmptyResultSet
_KINDS["FieldError"] = FieldError
_KINDS["FullResultSet"] = FullResultSet
_KINDS["TransactionManagementError"] = TransactionManagementError
_KINDS["NotSupportedError"] = NotSupportedError
_KINDS["Random"] = Random
_KINDS["Cast"] = Cast
_KINDS["Ref"] = Ref
_KINDS["tuple_columns"] = tuple_columns
_KINDS["Exists"] = Exists
_KINDS["Q"] = Q
_KINDS["Query"] = Query
_KINDS["safe_filters"] = safe_filters
_KINDS["scalar_lookups"] = SCALAR_LOOKUPS
_KINDS["loaded_assignment"] = loaded_assignment
_KINDS["joined_update"] = joined_where
_KINDS["assignment_snapshot"] = _orm_native_writes.assignment_snapshot
_KINDS["generic_join"] = generic_join
# Some 5.2 and 6.0 patch releases override the PostgreSQL SELECT compiler's
# alias quoting. Earlier releases re-export Django's generic compiler.
_pg_quote = original(pg.SQLCompiler, "quote_name_unless_alias")
_KINDS["pg_alias_check"] = type(_pg_quote) is FunctionType and _pg_quote.__globals__ is vars(pg)
_KINDS.update(
    Col=Col,
    F=F,
    RawSQL=RawSQL,
    temporal=resolved_temporal,
    Value=Value,
    select_related_descend=select_related_descend,
    unnest=unnest,
)

_BINARY = _core._OrmGuard(
    (
        *django_hooks(
            (BinaryField,),
            ("get_placeholder", "get_placeholder_sql", "get_db_prep_value", "get_db_prep_save"),
        ).values(),
    )
)


def _copy_related(selection):
    """Isolate worker callbacks without recursively copying a deep join path."""
    result = {}
    # Keep shared siblings shared in the copy. A mapping still on the
    # stack is an ancestor, so revisiting it would create a cycle.
    copies = {id(selection): None}
    stack = [(id(selection), result, iter(selection.items()))]
    while stack:
        identity, output, items = stack[-1]
        item = next(items, None)
        if item is None:
            copies[identity] = output
            stack.pop()
            continue
        name, child = item
        if type(name) is not str or type(child) is not dict:
            return None
        key = id(child)
        if key in copies:
            branch = copies[key]
            if branch is None:
                return None
        else:
            branch = {}
            copies[key] = None
            stack.append((key, branch, iter(child.items())))
        output[name] = branch
    return result


def _clone_related(query, isolate=False):
    """Clone mutable SQL state while keeping deep select_related paths usable.

    Django deep-copies this nested mapping for a mutable QuerySet clone.
    Normal compilation only reads it. Worker extensions can run application
    code, so keep a private copy there. Mask it on a shell so Query.clone()
    still handles every other mutable SQL attribute.
    """
    if type(query) is not Query:
        return query.clone()
    selection = _copy_related(query.select_related) if isolate else query.select_related
    if selection is None:
        return None
    shell = object.__new__(Query)
    shell.__dict__ = vars(query).copy()
    shell.select_related = False
    private = shell.clone()
    private.select_related = selection
    return private


_KINDS["clone_related"] = _clone_related


def _binary_placeholder(connection):
    return (
        _BINARY.unchanged()
        and "binary_placeholder_sql" not in vars(connection.ops)
        and standard(
            vars(connection.Database).get("Binary"),
            "dbapi20",
            ("Binary",),
            ("__new__", "__init__", "__getattribute__", "__setattr__", "obj"),
            package="psycopg.",
        )
    )


_KINDS["binary_placeholder"] = _binary_placeholder


def _worker_version(connection, *, owner=False):
    """Only a real compilation on the owning thread can open a cold connection."""
    if connection is default_connection:
        connection = default_backend()
        if connection is None:
            return False
        if "pg_version" in vars(connection):
            return True
    if _get_running_loop() is not None or vars(connection.features).get("connection") is not connection:
        return False
    raw = vars(connection).get("connection")
    if raw is not None:
        return type(raw) is vars(connection.Database).get("Connection") and not raw.closed
    # Django's pg_version opens a temporary connection. Leave that lazy
    # until the first expression whose SQL depends on the server version.
    if not owner:
        return False
    version = vars(type(connection)).get("pg_version")
    return (
        type(version) is cached_property
        and stock("pg_version", version.func)
        and type(connection.alias) is str
        and connection.alias in connections
        and connections[connection.alias] is connection
    )


_KINDS["worker_version"] = _worker_version
_OWNER_KINDS = _KINDS | {"worker_version": partial(_worker_version, owner=True)}

# Retain the actual class dictionaries. Code replacing one of Django's SQL
# hooks after initialization must still see the original operation.
_node_init = vars(tree.Node).get("__init__")
_STANDARD = _core._OrmGuard(
    (
        *django_hooks(
            (pg.SQLCompiler,),
            (
                "as_sql",
                "compile",
                "pre_sql_setup",
                "setup_query",
                "get_default_columns",
                "get_select",
                "get_order_by",
                "_order_by_pairs",
                "find_ordering_name",
                "_setup_joins",
                "get_group_by",
                "get_from_clause",
                "get_distinct",
                "get_combinator_sql",
                "_get_combinator_part_sql",
                "get_qualify_sql",
                "get_related_selections",
                "get_select_for_update_of_arguments",
                "get_extra_select",
                "quote_name",
                "quote_name_unless_alias",
            ),
        ).values(),
        *django_hooks((F,), ("__init__", "resolve_expression")).values(),
        *django_hooks((Ref,), ("__init__", "resolve_expression", "as_sql", "as_postgresql")).values(),
        *django_hooks((Lookup, Ref), ("get_source_expressions", "replace_expressions")).values(),
        *django_hooks((WhereNode,), ("leaves", "replace_expressions", "split_having_qualify")).values(),
        constants(vars(WhereNode), ("__init__",)),
        constants(
            vars(tree.Node),
            __init__=_node_init
            if type(_node_init) is FunctionType
            and _node_init.__globals__ is vars(tree)
            and _node_init.__qualname__ == "Node.__init__"
            else None,
        ),
        *django_hooks((Random, Cast), ("__init__", "resolve_expression", "as_sql", "as_postgresql")).values(),
        *django_hooks((Col, ColPairs), ("relabeled_clone",)).values(),
        *django_hooks((Col,), ("as_sql", "as_postgresql")).values(),
        *django_hooks(_RELATIONS, ("get_extra_restriction", "get_joining_fields")).values(),
    )
)


@lru_cache(maxsize=1)
def _grouping(features):
    # The backend loads the optional PostgreSQL driver. Inspect the live
    # feature class only after Django has created its connection wrapper.
    return _core._OrmGuard(tuple(django_hooks((features,), (GROUPING_HOOK,)).values()))


def worker_grouping(connection):
    """A model-specific grouping policy belongs to the thread that installed it."""
    features = type(connection.features)
    return (
        GROUPING_HOOK in vars(connection.features)
        or type(features) is not type
        or not check_cached(_grouping, features)
    )


def worker_in(connection):
    """A per-connection parameter limit can run application code on each IN predicate."""
    return "max_in_list_size" in vars(connection.ops)


def _without_in(value):
    # Optional contrib types, including ArrayInLookup, are loaded lazily.
    return None if issubclass(type(value), In) else resolved_kind(value)


def _worker_kinds():
    # IN can occur outside a WHERE leaf, e.g. in a CASE or an ORDER BY.
    # Decline these during preview, before running any application hooks.
    kinds = _KINDS.copy()
    for cls in LOOKUP_GUARDS:
        if issubclass(cls, In):
            del kinds[cls]
    kinds["contrib"] = _without_in
    return kinds


def enabled():
    """Custom compiler hooks keep Django's compilation and cache semantics."""
    return _orm_native.enabled and _VERSION in ((5, 2), (6, 0), (6, 1)) and _STANDARD.unchanged()


def compile_statement(compiler, *, checked=False, leased=False, extensions=False, in_transaction=False, owner=False):
    """Return native SQL before dispatch, with application predicates confined to their worker."""
    if not enabled():
        return None
    source = None
    custom_in = False
    write = type(compiler) in (pg.SQLInsertCompiler, pg.SQLDeleteCompiler, pg.SQLUpdateCompiler)
    if extensions:
        if _get_running_loop() is not None:
            return None
        if write:
            source = _orm_write_extensions.worker_query(compiler)
        elif type(compiler) in READ_COMPILERS:
            custom_in = worker_in(compiler.connection)
            source = _orm_extensions.worker_query(compiler, worker_in=custom_in)
        if source is None:
            return None
    elif not checked and not can_compile(compiler, leased=leased or in_transaction):
        return None
    connection = compiler.connection
    if connection is default_connection:
        connection = default_backend()
        if connection is None:
            return None
    # Rust delegates this decision to the backend. Never run a replacement
    # hook on a borrowed connection or during an extension preview.
    if worker_grouping(connection) and (extensions or _get_running_loop() is not None):
        return None
    if not ordinary(connection, worker_in=custom_in):
        return None
    if write and not extensions and not _orm_native_writes.resolved_supported(compiler):
        return None
    if extensions:
        kinds = _worker_kinds() if custom_in else _KINDS
        if type(source) is DeferredContentTypes:
            # These joins have an owning connection. Ask its backend for
            # the real transaction state if any SELECT requests a lock.
            if source.fields:
                kinds = kinds | {"generic_join": source.join}
            try:
                statement = _core._orm_compile_resolved(compiler, kinds, _VERSION, EmptyResultSet, None, False)
            except (EmptyResultSet, TransactionManagementError):
                source.resolve()
                raise
            return source.bind(compiler, statement)
        with _orm_nested.on_worker(compiler, _embedded):
            return _core._orm_compile_resolved(compiler, kinds, _VERSION, EmptyResultSet, source)
    # Only an active loop lease can skip Django's autocommit check.
    # A normal worker owns the connection and must still validate it.
    transaction = in_transaction if leased or in_transaction else None
    kinds = _OWNER_KINDS if owner else _KINDS
    return _core._orm_compile_resolved(compiler, kinds, _VERSION, EmptyResultSet, None, transaction)


def _embedded(query, connection, *, using=None):
    # A hook may construct a fresh subquery or change its fields. Verify
    # the live query before creating the inner compiler on this connection.
    if (
        not _QUERY_GUARDS[Query].unchanged()
        or "get_compiler" in vars(query)
        or not ordinary(connection, worker_in=worker_in(connection))
    ):
        return None
    child = query.get_compiler(using=using, connection=connection)
    if type(child) is pg.SQLCompiler:
        if worker_in(connection) or not can_compile(child, leased=True):
            result = compile_statement(child, extensions=True)
        else:
            result = compile_statement(child, checked=True, leased=True)
        if result is not None:
            return result
    # Use the same compiler once, including if an application supplied it.
    return child.as_sql()


def expose_transaction(compiler):
    # Django also validates locks in subqueries. Expose the lease's BEGIN
    # only to this compiler, never to the shared loop wrapper.
    compiler.connection = copy(compiler.connection)
    compiler.connection.get_autocommit = lambda: False


def render(compiler, *, in_transaction=False):
    """Use native SQL where supported, preserving the compiler's return type."""
    statement = compile_statement(compiler, in_transaction=in_transaction)
    if statement is not None:
        return statement
    if in_transaction:
        expose_transaction(compiler)
    return compiler.as_sql()
