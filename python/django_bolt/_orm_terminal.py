"""Build a single-use plan from the current state of an existing QuerySet.

Django can share lookups between clones. Read the live operands, ordering
and limits for each operation, without attaching anything to the caller's
Query. On a miss, Django still constructs the query and result metadata.
"""

from __future__ import annotations

import sys

from django.db.models import ForeignKey, ForeignObject, OneToOneField, Q, expressions
from django.db.models.expressions import Col, Exists
from django.db.models.fields.related_lookups import RelatedIn
from django.db.models.lookups import In
from django.db.models.options import Options
from django.db.models.sql import query as sql_query
from django.db.models.sql import where
from django.db.models.sql.compiler import PositionRef
from django.db.models.sql.datastructures import BaseTable, Join
from django.db.models.sql.query import Query
from django.db.models.sql.where import NothingNode, WhereNode
from django.utils.functional import cached_property

from . import _core, _orm_expressions, _orm_projection, _orm_relations, _orm_root, _orm_schema
from ._orm_eligibility import _COMPILERS, _ORDER_HOOKS, _SQL, standard_compiler
from ._orm_hooks import constants, django_hooks, original

_COMPILER = _COMPILERS[Query]
_HOOKS = _core._OrmGuard(
    (
        constants(vars(expressions), Col=Col),
        constants(vars(sql_query), Query=Query),
        constants(vars(where), WhereNode=WhereNode),
        *django_hooks((_COMPILER,), ("collapse_group_by",)).values(),
        *django_hooks((NothingNode,), ("as_sql", "__getattribute__")).values(),
        *(
            constants(owner, ("query", "connection", "quote_cache", "select", "elide_empty"))
            for owner in _COMPILER.__mro__[:-1]
        ),
        *django_hooks((Col, PositionRef), ("__init__", "__eq__", "__setattr__")).values(),
        constants(
            ForeignObject,
            foreign_related_fields=original(ForeignObject, "foreign_related_fields", cached_property),
        ),
        *(constants(owner, ("foreign_related_fields",)) for owner in (ForeignKey, OneToOneField)),
        constants(
            Options,
            ("db_table", "model", "ordering", "local_fields", "pk"),
            label=original(Options, "label", property),
            concrete_fields=original(Options, "concrete_fields", cached_property),
        ),
    )
)


_JOIN_HOOKS = _core._OrmGuard(
    (
        constants(
            Join,
            (
                "join_field",
                "join_type",
                "parent_alias",
                "table_alias",
                "table_name",
                "join_fields",
                "join_cols",
                "nullable",
                "filtered_relation",
            ),
            identity=original(Join, "identity", property),
        ),
        *django_hooks((Join,), ("__eq__", "__hash__", "promote", "demote")).values(),
    )
)


def _edge(field, parent):
    """Return the name, the target table and the two columns of a relation of ``parent``."""
    cls = type(field)
    if cls in _orm_relations._REVERSE:
        # The foreign key belongs to the joined table.
        key = field.field
        if type(key) not in _orm_relations._FORWARD or (table := _orm_relations._table(key.model)) is None:
            return None
        i, name = table._checks.position(key), field.name
        if i not in table._targets or type(name) is not str or key.remote_field is not field:
            return None
        if (live := _orm_schema._target(key)) is None or live[0] is not table._targets[i][1]:
            return None
        if live[1]["model"] is not parent._model or (j := parent._checks.position(live[0])) is None:
            return None
        return name, table, (live[0], key), (parent._fields[j][2][2], table._fields[i][2][2])
    if (i := parent._checks.position(field)) not in parent._targets:
        return None
    column = parent._fields[i][2]
    if (live := _orm_schema._target(field)) is None or live[0] is not parent._targets[i][1]:
        return None
    if (table := _orm_relations._table(live[1]["model"])) is None or (j := table._checks.position(live[0])) is None:
        return None
    return column[0], table, (field, live[0]), (column[2], table._fields[j][2][2])


def _joined(base, aliases, fields):
    """Replay Django's existing joins in alias order, before implicit joins."""
    if len(aliases) > 65 or not _SQL[Join].unchanged() or not _JOIN_HOOKS.unchanged():
        return None
    # The alias map follows WHERE construction, whereas select_related()
    # follows model field order. Don't infer one ordering from the other.
    sources = {base._table: ("", base)}
    nullable = {base._table: False}
    bindings = {}
    paths = []
    kinds = []
    for alias, entry in aliases.items():
        if alias is base._table:
            continue
        if (
            type(entry) is not Join
            or type(attrs := vars(entry)) is not dict
            or len(attrs) != 9
            or any(type(key) is not str for key in attrs)
            or attrs.get("table_alias") is not alias
            or attrs.get("table_name") is not alias
            or type(parent := attrs.get("parent_alias")) is not str
            or parent not in sources
            or type(kind := attrs.get("join_type")) is not str
            or kind not in ("INNER JOIN", "LEFT OUTER JOIN")
            or type(optional := attrs.get("nullable")) is not bool
            or attrs.get("filtered_relation", False) is not None
        ):
            return None
        prefix, source = sources[parent]
        if parent is not source._table or (edge := _edge(attrs.get("join_field"), source)) is None:
            return None
        name, table, pair, columns = edge
        if (
            table._table is not alias
            or not _orm_relations.single_pair(attrs.get("join_fields"), *pair)
            or not _orm_relations.single_pair(attrs.get("join_cols"), *columns)
        ):
            return None
        path = prefix + name
        paths.append(path)
        kinds.append(kind == "INNER JOIN")
        nullable[alias] = optional or nullable[parent]
        sources[alias] = (path + "__", table)
        bindings[alias] = (path + "__", table._checks, table._targets, nullable[alias])

    schema = _orm_relations.existing(base, tuple(paths), fields)
    if schema is None or not schema.resolves_fields():
        return None
    # A second lookup can produce a different table schema after a
    # metadata change or cache eviction. Bind only these same columns.
    if any(source is not schema.tables[i] for i, (_, source) in enumerate(sources.values())):
        return None
    return schema, bindings, sources, kinds


def _tables(data, table, filtered):
    """Count active joins. A local FK predicate can leave trimmed aliases."""
    aliases, refs, tables = data["alias_map"], data["alias_refcount"], data["table_map"]
    if not aliases:
        # A SELECT can specify ordering, joins or limits before it needs
        # any aliases. Its first reference to the table belongs to the clone.
        if (
            not filtered
            and not refs
            and not tables
            and not data["used_aliases"]
            and "_lookup_joins" not in data
            and "base_table" not in data
        ):
            return 0
        return None
    if (
        not len(aliases) == len(refs) == len(tables)
        or next(iter(aliases), None) is not table
        or data.get("base_table", table) is not table
    ):
        return None
    for mapping in (refs, tables, aliases):
        for key in mapping:
            if type(key) is not str:
                return None
    for key in data["used_aliases"]:
        if key is not table and (type(key) is not str or key not in aliases):
            return None
    # A lookup on an annotation resolves no path.
    if "_lookup_joins" in data or (filtered and not data["annotations"]):
        if type(path := data.get("_lookup_joins")) is not list or next(iter(path), None) is not table:
            return None
        for key in path:
            if type(key) is not str or key not in aliases:
                return None
    active = 0
    for key, entry in aliases.items():
        if (
            type(count := refs.get(key)) is not int
            or type(names := tables.get(key)) is not list
            or len(names) != 1
            or next(iter(names), None) is not key
        ):
            return None
        if key is table:
            if (
                type(entry) is not BaseTable
                or count <= 0
                or type(attrs := vars(entry)) is not dict
                or len(attrs) != 2
                or any(type(attr) is not str for attr in attrs)
                or attrs.get("table_name") is not table
                or attrs.get("table_alias") is not table
            ):
                return None
        elif type(entry) is not Join or count < 0:
            return None
        elif count:
            active += 1
        elif key in data["used_aliases"]:
            return None
    # A trimmed alias can be reused during join resolution. select_related()
    # does so in the order of the alias map.
    if active and active != len(aliases) - 1:
        return None
    return active


def _ordered_columns(schema):
    for field, _, _, _ in schema._fields:
        col = field.__dict__.get("cached_col")
        if col is not None and not _orm_projection.ordered_column(col, schema._table, field):
            return False
    return True


def _selection(tree):
    if tree is True:
        return ()
    if type(tree) is not dict or not tree:
        return None
    # Query.add_select_related() splits each path into a nested dict.
    # Read the live selection without interpreting application keys.
    fields = []
    pending = [("", tree)]
    count = 0
    while pending:
        prefix, node = pending.pop()
        count += len(node)
        if count > 64:
            return None
        for name, child in node.items():
            if type(name) is not str or not name or "__" in name or type(child) is not dict:
                return None
            path = f"{prefix}__{name}" if prefix else name
            if child:
                pending.append((path, child))
            else:
                fields.append(path)
    return tuple(fields)


def _annotate(plan, inputs, group, mask, fields):
    """Add annotations in Django's order. The keys of GROUP BY come before the aggregates."""
    scalars = [item for item in inputs if item[1] is None]
    aggregates = tuple(inputs[len(scalars) :])
    if any(item[1] is None for item in aggregates) or bool(aggregates) != (group is not None):
        return None
    # A values() list replaces the selection later. Model rows keep it.
    for item in scalars:
        if (plan := plan.annotate(Q, (item,), fields is not None or mask is None or item[0] in mask)) is None:
            return None
    if fields is not None and group is not None and (plan := plan.project(group)) is None:
        return None
    for item in aggregates:
        if (plan := plan.annotate(Q, (item,), fields is not None or mask is None or item[0] in mask)) is None:
            return None
    return plan


def _selected_annotations(data):
    """Check Django's cached selection of annotations against the live state."""
    mask = data.get("annotation_select_mask")
    if mask is not None and (type(mask) is not set or any(type(name) is not str for name in mask)):
        return False
    if (cache := data.get("_annotation_select_cache")) is None:
        return True
    annotations = data["annotations"]
    return (
        type(cache) is dict
        and mask is not None
        and all(type(name) is str and name in mask and expr is annotations.get(name) for name, expr in cache.items())
        and len(cache) == sum(name in mask for name in annotations)
    )


def empty(qs):
    """Tell if none() made this query. Django compiles each part that can fail or call user code."""
    # Most queries end here, before the complete check of the state.
    where = vars(qs._query).get("where")
    if (
        type(where) is not WhereNode
        or type(nodes := vars(where).get("children")) is not list
        or not any(type(node) is NothingNode for node in nodes)
    ):
        return False
    data = _orm_root.read_state(qs._query, qs.model, filtered=True, projected=qs._fields is not None)
    if (
        data is None
        or data.get("select_related", False) is not False
        or type(extra := data.get("extra_order_by", ())) is not tuple
        or extra
    ):
        return False
    # Django validates these names even for no rows.
    if qs._fields is None and "deferred_loading" in data:
        return False
    children = vars(data["where"])["children"]
    if (
        not any(type(child) is NothingNode for child in children)
        or type(order := data.get("order_by", ())) is not tuple
        or any(type(key) is not str for key in order)
        or not standard_compiler()
        or not _HOOKS.unchanged()
        or not _SQL[WhereNode].unchanged()
        or (base := _orm_schema.schema_for(qs.model)) is None
        or not base.accepts(())
    ):
        return False
    comparisons = _orm_schema.TERMINAL_COMPARISONS
    return all(
        type(child) is NothingNode
        or (type(cls := type(child)) is type and (rule := comparisons.get(cls)) is not None and rule[1].unchanged())
        for child in children
    )


def lower(qs, terminal):
    """Read a concrete query once. Public iteration also checks which aliases it retains."""
    if (
        (
            data := _orm_root.read_state(
                qs._query,
                qs.model,
                filtered=True,
                projected=qs._fields is not None,
                annotated=terminal != "write",
            )
        )
        is None
        or not standard_compiler()
        or not _HOOKS.unchanged()
        or not _orm_root.standard_filter()
        or not _SQL[Col].unchanged()
        or not _SQL[WhereNode].unchanged()
        or type(low := data.get("low_mark", 0)) is not int
        or not 0 <= low <= sys.maxsize
        or (
            (high := data.get("high_mark")) is not None
            and (type(high) is not int or not low <= high <= sys.maxsize or (low == high and terminal != "operand"))
        )
        or type(order := data.get("order_by", ())) is not tuple
        or type(extra := data.get("extra_order_by", ())) is not tuple
        or extra
        or type(default := data.get("default_ordering", True)) is not bool
        or type(standard := data.get("standard_ordering", True)) is not bool
        or ((annotations := data["annotations"]) and not _orm_expressions.may_lower(annotations))
    ):
        return None
    sliced = low != 0 or high is not None
    # A summary of a slice or a group needs Django's subquery layout.
    if terminal == "aggregate" and (sliced or data.get("group_by") is not None):
        return None
    # None means ordinary rows. An empty tuple means DISTINCT.
    distinct = None
    if ("distinct" in data or "distinct_fields" in data) and (
        terminal == "write"
        or data.get("distinct") is not True
        or type(distinct := data.get("distinct_fields", ())) is not tuple
        or any(type(key) is not str for key in distinct)
        # A sliced DISTINCT may require a subquery to hide sort columns.
        or (sliced and not distinct and terminal == "count")
    ):
        return None
    fields = None
    if (selection := data.get("select_related", False)) is not False and (
        terminal == "write" or qs._fields is not None or (fields := _selection(selection)) is None
    ):
        return None
    loading = data.get("deferred_loading")
    if loading is not None:
        if (
            type(loading) is not tuple
            or len(loading) != 2
            or type(loading[0]) not in (set, frozenset)
            or type(loading[1]) is not bool
            or (loading[0] and terminal == "write")
        ):
            return None
        if not loading[0]:
            loading = None
    # The other statements select no column of the model, except for distinct rows.
    rows = distinct is not None or terminal not in ("count", "exists", "aggregate")
    if (
        rows
        and loading is not None
        and (qs._fields is not None or annotations or distinct is not None or fields is not None)
    ):
        return None
    children = vars(data["where"])["children"]
    # A combined query must still render an operand that has no rows.
    none = terminal == "operand" and any(type(child) is NothingNode for child in children)
    if none:
        children = [child for child in children if type(child) is not NothingNode]
    if (
        terminal != "operand"
        and not children
        and loading is None
        and qs._fields is None
        and distinct is None
        and not annotations
        and (terminal == "write" or (fields is None and not order and default and standard and not sliced))
    ):
        return None
    # Aggregation discards select_related on both queries. An existence
    # test keeps the original columns only to slice distinct rows.
    if terminal in ("count", "aggregate") or (terminal == "exists" and (distinct is None or not sliced)):
        fields = None
    # Only a compiler can render a subquery.
    for child in children:
        if (cls := type(child)) is Exists or (
            (cls is In or cls is RelatedIn) and type(vars(child).get("rhs")) is Query
        ):
            return None
    base = _orm_schema.schema_for(qs.model)
    graph = None
    if base is None:
        # Meta.ordering can follow a relation.
        if terminal == "write" or (graph := _orm_relations.ordered_schema_for(qs.model)) is None:
            return None
        base = graph.base
        # A set operation restores this ordering for its result.
        if terminal != "operand" and (order or not default or data.get("group_by") is not None):
            graph = None
        elif annotations or fields is not None or len(data["alias_map"]) > 1:
            return None
    if (
        (not qs._fields and not base.names)
        or (active := _tables(data, base._table, children)) is None
        or not base.resolves_fields()
    ):
        return None
    # Django can give a distinct annotation its own subquery.
    if annotations and (distinct is not None or data.get("select_related", False) is not False):
        return None
    schema = graph or base
    bindings = kinds = None
    sources = {base._table: ("", base)}
    if active or (fields is not None and len(data["alias_map"]) > 1):
        if terminal == "write" or (joined := _joined(base, data["alias_map"], fields)) is None:
            return None
        schema, bindings, sources, kinds = joined
    elif fields is not None:
        schema = _orm_relations.select_related(base, fields)
        if schema is None or not schema.resolves_fields():
            return None
    ordered = order or base._ordering or terminal in ("first", "last", "earliest", "latest")
    if ordered and not _ORDER_HOOKS.unchanged():
        return None
    plan = schema.plan
    names = None
    if annotations:
        group = data.get("group_by")
        inputs = _orm_expressions.resolved(annotations, sources, base, ordered or group is not None)
        if inputs is None or not _selected_annotations(data):
            return None
        if group is not None:
            if qs._fields is None:
                if group is not True or not _ordered_columns(base):
                    return None
            elif (group := _orm_expressions.group_names(group, annotations, sources)) is None:
                return None
            else:
                names = group + tuple(item[0] for item in inputs if item[1] is not None)
        plan = _annotate(plan, inputs, group, data.get("annotation_select_mask"), qs._fields)
        if plan is None:
            return None
    if order and not default and terminal == "operand" and (plan := plan.order_by(())) is None:
        return None
    if order or not default:
        if any(type(key) is not str for key in order):
            return None
        # Resolve the ordering against the same graph as a fresh query.
        # A concrete query with existing joins may reuse a different alias.
        if (plan := plan.order_by(order)) is None:
            if annotations or terminal == "write" or len(data["alias_map"]) > 1:
                return None
            graph = _orm_relations.for_fields(schema, order, order=True)
            if (
                type(graph) is not _orm_relations.RelatedSchema
                or graph is schema
                or not graph.resolves_fields()
                or (plan := graph.plan.order_by(order)) is None
            ):
                return None
            schema = graph
    if (qs._fields is None and schema.conversions) or not schema.accepts(()):
        return None
    # DISTINCT ON can request joins before ORDER BY. Let Django
    # assign aliases if several related paths are also selected.
    if distinct is not None and (
        (distinct and (fields is not None or active) and len(schema.tables) > 2)
        or (plan := plan.distinct(distinct)) is None
    ):
        return None
    if fields is not None and (plan := plan.select_related(fields)) is None:
        return None
    if children:
        # Read live operands on the table that supplied each lookup, even
        # if a new lookup registration now overrides its original class.
        plan = plan.filter_resolved(
            Q, base._checks, children, _orm_schema.TERMINAL_COMPARISONS, base._targets, bindings, annotations or None
        )
        if plan is None:
            return None
    if qs._fields is not None:
        hashed = ordered or data.get("group_by") is not None
        if (selected := _orm_projection.matches(qs, data, base, hashed, sources)) is None:
            return None
        if names != selected and (plan := plan.project(selected)) is None:
            return None
    elif ordered and not _ordered_columns(base):
        return None
    if kinds and not plan.matches_joins([(bool(active), inner) for inner in kinds]):
        return None
    if rows and loading is not None:
        attributes = _orm_projection.loaded_attributes(base, *loading) if schema is base else None
        if attributes is None or (plan := plan.load(tuple(sorted(loading[0])), loading[1], attributes)) is None:
            return None
    if ordered and schema is not base and not all(_ordered_columns(table) for table in schema.tables[1:]):
        return None
    if not standard and (plan := plan.reverse()) is None:
        return None
    if sliced and (plan := plan.slice(low, high)) is None:
        return None
    return schema, plan.none() if none else plan
