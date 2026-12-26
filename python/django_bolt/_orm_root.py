"""Recognize a fresh query root or a filtered query for a single operation.

Only an exact, unmodified SELECT is interchangeable with a fresh one. Check
both instance and inherited state on every use. The caller may keep the
original Query and mutate it between any two operations.
"""

from __future__ import annotations

from collections import Counter

from django.db.models import QuerySet
from django.db.models import query as queryset_module
from django.db.models.sql import query as sql_query
from django.db.models.sql.datastructures import BaseTable, Join
from django.db.models.sql.query import JoinPromoter, Query
from django.db.models.sql.where import WhereNode
from django.utils import tree
from django.utils.functional import cached_property

from . import _core, _orm_aggregates
from ._orm_eligibility import _PREDICATE_FLAGS, _QUERY_GUARDS
from ._orm_hooks import Q_CONSTRUCTION_HOOKS, Q_HOOKS, constants, django_hooks, original

_TABLES = ("alias_refcount", "alias_map", "table_map")
_MAPS = (*_TABLES, "external_aliases", "annotations", "extra", "_filtered_relations")
_MEMBERS = (*_MAPS, "model", "where", "alias_cols", "used_aliases")
# Query.clone() and Query.chain() can add two explicit defaults.
_ALLOWED = frozenset((*_MEMBERS, "_annotation_select_cache", "filter_is_sticky"))
_FILTERED = _ALLOWED | {
    "deferred_loading",
    "distinct",
    "distinct_fields",
    "select_related",
    "base_table",
    "_lookup_joins",
    "order_by",
    "extra_order_by",
    "default_ordering",
    "standard_ordering",
    "low_mark",
    "high_mark",
    # The prefixes of the subqueries in a filter. They do not change the SQL.
    "subq_aliases",
}
_PROJECTED = _FILTERED | {
    "select",
    "values_select",
    "selected",
    "default_cols",
    "annotation_select_mask",
    "extra_select_mask",
    "_extra_select_cache",
}
_ANNOTATED = _PROJECTED | {"group_by"}
_COMBINED = _ANNOTATED | {"combinator", "combinator_all", "combined_queries"}
# Query.resolve_expression() adds these keys to a nested query. An outer
# query keeps the alias prefixes of the subqueries in its filters.
_NESTED = _PROJECTED | {
    "subquery",
    "alias_prefix",
    "_db",
    "contains_aggregate",
    "contains_over_clause",
    "contains_subquery",
    "convert_value",
}
_GROUPED = _NESTED | {"group_by"}
_PREDICATE = ("children", "connector", "negated")


def _deferred():
    value = vars(Query).get("deferred_loading")
    if type(value) is tuple and len(value) == 2 and type(value[0]) is frozenset and not value[0] and value[1] is True:
        return value
    return object()


# Check attributes before reading QuerySet state. Django itself doesn't
# read the parent's result cache when it builds a filtered child.
_STATE = (
    "model",
    "_query",
    "_result_cache",
    "_iterable_class",
    "_fields",
    "_sticky_filter",
    "_defer_next_filter",
    "_deferred_filter",
    "_for_write",
    "_db",
    "_hints",
    "_known_related_objects",
    "_prefetch_related_lookups",
    "_cloning_enabled",
    "_fetch_mode",
)
_ACCESS = ("__getattribute__", "__getattr__", "__setattr__", "__new__")
QUERYSET_HOOKS = (
    *django_hooks((QuerySet,), _ACCESS).values(),
    *(constants(base, _STATE) for base in QuerySet.__mro__[:-1]),
)

# The Query constructor builds the root predicate. A custom initializer
# can restrict the rows before the first filter is added.
_node_create = original(tree.Node, "create", classmethod)
# Bind only Django's factory, even if an app already modified WhereNode.
CREATE_WHERE = _node_create.__get__(None, WhereNode) if type(_node_create) is classmethod else None
INIT_HOOKS = (
    constants(vars(sql_query), WhereNode=WhereNode),
    *django_hooks((Query, WhereNode), _ACCESS).values(),
    constants(vars(tree), Node=tree.Node),
    constants(
        tree.Node,
        _PREDICATE,
        create=_node_create,
        __init__=original(tree.Node, "__init__"),
    ),
    constants(WhereNode, (*_PREDICATE, "create", "__init__"), default="AND"),
)

# Both fresh plans and resumed queries skip Query.chain(), which may
# call _setup_query and clones even an empty WHERE.
CHAIN_HOOKS = (
    *INIT_HOOKS,
    *django_hooks((WhereNode,), ("clone",)).values(),
    *django_hooks((Query,), ("can_filter", "clear_ordering")).values(),
    *(constants(base, ("_setup_query",)) for base in Query.__mro__[:-1]),
    constants(Query, is_sliced=original(Query, "is_sliced", property)),
)

# Check the methods an operation skips only when constructing that
# operation. A later, unrelated step must not replay an earlier filter.
_PATH = (
    "get_meta",
    "get_initial_alias",
    "table_alias",
    "names_to_path",
    "setup_joins",
    "trim_joins",
    "join",
    "try_transform",
)
_FILTER = (
    *_PATH,
    "solve_lookup_type",
    "resolve_lookup_value",
    "check_filterable",
    "check_related_objects",
    "check_query_object_type",
    "promote_joins",
    "demote_joins",
)
_TREE = ("add", "__bool__", "__len__", "negate")
_TREE_HOOKS = (
    constants(WhereNode, _TREE),
    constants(tree.Node, **{name: original(tree.Node, name) for name in _TREE}),
)
standard_filter = _core._OrmGuard(
    (*Q_CONSTRUCTION_HOOKS, *django_hooks((Query,), _FILTER).values(), *_TREE_HOOKS)
).unchanged
_PROJECT = (
    *_PATH,
    "clear_deferred_loading",
    "clear_select_fields",
    "add_fields",
    "set_annotation_mask",
    "set_extra_mask",
    "set_group_by",
    "check_alias",
)
standard_projection = _core._OrmGuard(tuple(django_hooks((Query,), _PROJECT).values())).unchanged
standard_path = _core._OrmGuard(tuple(django_hooks((Query,), _PATH).values())).unchanged
standard_order = _core._OrmGuard(tuple(django_hooks((Query,), ("names_to_path", "get_meta")).values())).unchanged

_FIRST = _core._OrmGuard(
    (
        *django_hooks((QuerySet,), ("_check_ordering_first_last_queryset_aggregation",)).values(),
        constants(QuerySet, ordered=original(QuerySet, "ordered", property)),
        *django_hooks((Query,), ("names_to_path", "get_meta")).values(),
    )
)
_EXISTS = _core._OrmGuard(
    tuple(
        django_hooks(
            (Query,),
            ("clear_select_clause", "set_annotation_mask", "set_extra_mask", "add_annotation"),
        ).values()
    )
)
_TERMINALS = {
    "first": _FIRST.unchanged,
    "last": _FIRST.unchanged,
    "exists": _EXISTS.unchanged,
    "count": _orm_aggregates.standard_count,
}


def standard_terminal(terminal):
    check = _TERMINALS.get(terminal)
    return check is None or check()


_FILTER_METHODS = frozenset(
    (*_FILTER, "clone", "chain", "_setup_query", "add_q", "_add_q", "build_filter", "_get_col", "build_lookup")
)
_WHERE_METHODS = frozenset((*_TREE, "clone", "create"))


def ordinary_filter_target(query):
    """Reject unknown instance keys before hashing or comparing them."""
    if type(query) is not Query or type(data := vars(query)) is not dict:
        return False
    for key in data:
        if type(key) is not str or key in _FILTER_METHODS:
            return False
    if type(where := data.get("where")) is not WhereNode or type(attrs := vars(where)) is not dict:
        return False
    return all(type(key) is str and key not in _WHERE_METHODS for key in attrs)


# The inplace filter receives the result of Django's own _chain(). Check
# only the Q wrapper, temporary WHERE and join votes we would skip.
_BLOCKED = vars(queryset_module).get("PROHIBITED_FILTER_KWARGS")
_SINGLE = frozenset(("add_q", "_add_q", "build_filter", "promote_joins", "demote_joins"))
_SINGLE_FILTER = _core._OrmGuard(
    (
        *Q_HOOKS,
        *Q_CONSTRUCTION_HOOKS,
        *INIT_HOOKS,
        *_TREE_HOOKS,
        constants(vars(queryset_module), PROHIBITED_FILTER_KWARGS=_BLOCKED),
        constants(vars(sql_query), JoinPromoter=JoinPromoter, Counter=Counter, AND="AND"),
        constants(BaseTable, join_type=None),
        constants(QuerySet, ("_query",)),
        constants(Query, ("where", "alias_map", "used_aliases")),
        *django_hooks((BaseTable, QuerySet), ("__getattribute__", "__getattr__")).values(),
        *django_hooks(
            (JoinPromoter,),
            (
                "__init__",
                "add_votes",
                "update_join_types",
                *_ACCESS,
                "votes",
                "connector",
                "effective_connector",
                "negated",
                "num_children",
            ),
        ).values(),
        *django_hooks((Query,), _SINGLE).values(),
    )
).unchanged


def single_filter(qs, pair):
    """Keep Django's predicate, join resolution and RHS preparation on a concrete query."""
    key, value = pair
    if (
        type(key) is not str
        or not key
        or key.startswith("_")
        or "__" in key
        or (type(value) is not int and type(value) is not str)
        or not _SINGLE_FILTER()
        or type(_BLOCKED) is not frozenset
        or key in _BLOCKED
        or not ordinary_filter_target(query := qs._query)
        or type(aliases := vars(query).get("alias_map")) is not dict
        or len(aliases) != 1
        or type(next(iter(aliases), None)) is not str
        or type(base := next(iter(aliases.values()), None)) is not BaseTable
        or type(attrs := vars(base)) is not dict
        or "join_type" in attrs
    ):
        return False
    # Query.add_q() has no existing inner joins to restore on a single
    # base table. For one positive AND term, JoinPromoter demotes exactly
    # the joins returned by build_filter(), including any trimmed joins.
    clause, joins = query.build_filter(pair, can_reuse=query.used_aliases)
    query.demote_joins(joins)
    if clause:
        query.where.add(clause, "AND")
    return True


# The other flags live on Query itself until a queryset changes them.
BASE_TABLE = original(Query, "base_table", cached_property)
QUERY_HOOKS = (
    *CHAIN_HOOKS,
    *(constants(base, _MEMBERS) for base in Query.__mro__[1:-1]),
    constants(
        Query,
        _MEMBERS,
        compiler="SQLCompiler",
        base_table_class=BaseTable,
        join_class=Join,
        base_table=BASE_TABLE,
        annotation_select=original(Query, "annotation_select", property),
        extra_select=original(Query, "extra_select", property),
        default_cols=True,
        default_ordering=True,
        standard_ordering=True,
        filter_is_sticky=False,
        select=(),
        order_by=(),
        group_by=None,
        distinct=False,
        distinct_fields=(),
        selected=None,
        low_mark=0,
        high_mark=None,
        select_for_update=False,
        select_related=False,
        values_select=(),
        deferred_loading=_deferred(),
        annotation_select_mask=None,
        _annotation_select_cache=None,
        extra_select_mask=None,
        _extra_select_cache=None,
        extra_tables=(),
        extra_order_by=(),
        subquery=False,
        explain_info=None,
        combinator=None,
        combinator_all=False,
        combined_queries=(),
    ),
)
_ORIGINAL = _core._OrmGuard(QUERY_HOOKS)


def possible_root(query, *, filtered=False):
    """Reject an expanded query cheaply. Never authorize a read from its size."""
    return (
        type(query) is Query
        and type(data := object.__getattribute__(query, "__dict__")) is dict
        and len(data) <= len(_ANNOTATED if filtered else _ALLOWED)
    )


def read_state(
    query, model, *, filtered=False, projected=False, sticky=False, annotated=False, combined=False, nested=False
):
    """Recognize only stock SELECT state and a plain AND root.

    A caller that sets ``annotated`` checks the annotation state itself.
    A caller that sets ``combined`` checks the operands and the projection.
    A caller that sets ``nested`` also checks the aliases of a subquery.
    """
    if type(query) is not Query or model is None or not _ORIGINAL.unchanged():
        return None
    data = vars(query)
    plain = _PROJECTED if projected else _FILTERED if filtered else _ALLOWED
    allowed = _COMBINED if combined else _GROUPED if nested else _ANNOTATED if annotated else plain
    if type(data) is not dict or len(data) > len(allowed):
        return None
    for key in data:
        if type(key) is not str or key not in allowed:
            return None
    if annotated and not combined and not data.get("annotations"):
        if not data.keys() <= plain:
            return None
        annotated = False
    if (
        data.get("model") is not model
        or data.get("alias_cols") is not True
        or (data.get("_annotation_select_cache") is not None and not annotated and not nested)
        or data.get("filter_is_sticky", False) is not sticky
        or type(data.get("used_aliases")) is not set
        or type(where := data.get("where")) is not WhereNode
    ):
        return None
    for name in _MAPS:
        if type(mapping := data.get(name)) is not dict or (
            mapping
            and (not filtered or name not in _TABLES)
            and not (annotated and name == "annotations")
            and not (nested and name in ("annotations", "external_aliases"))
        ):
            return None
    attrs = vars(where)
    if type(attrs) is not dict:
        return None
    for key in attrs:
        if type(key) is not str:
            return None
    if (
        type(connector := attrs.get("connector")) is not str
        or connector != "AND"
        or attrs.get("negated") is not False
        or type(attrs.get("children")) is not list
        or not _QUERY_GUARDS[Query].unchanged()
    ):
        return None
    # A previous SQL inspection can leave false HAVING/QUALIFY flags.
    if len(attrs) != len(_PREDICATE) and (
        not filtered
        or any(
            key not in _PREDICATE
            and (key not in _PREDICATE_FLAGS or value is not False)
            and not ((annotated or nested) and key == "contains_aggregate" and value is True)
            for key, value in attrs.items()
        )
    ):
        return None
    return data


def untouched(query, model, *, sticky=False):
    data = read_state(query, model, sticky=sticky)
    return data is not None and not data["used_aliases"] and not vars(data["where"])["children"]
