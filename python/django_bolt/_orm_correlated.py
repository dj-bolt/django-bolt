"""Read the Query of a subquery into a native operand.

Django resolves a subquery against its outer query: it gives each table an
alias and turns each OuterRef() into a column of the outer query. Read both
states, because a caller can also give a new Exists() to filter().
"""

from __future__ import annotations

from itertools import islice

from django.db.models import BooleanField, FloatField, IntegerField, Q, Value
from django.db.models.base import ModelBase
from django.db.models.expressions import (
    BaseExpression,
    Col,
    CombinedExpression,
    Exists,
    NegatedExpression,
    ResolvedOuterRef,
    Subquery,
)
from django.db.models.fields.related_lookups import RelatedIn
from django.db.models.lookups import Exact, In
from django.db.models.sql.datastructures import BaseTable, Join
from django.db.models.sql.query import Query
from django.db.models.sql.where import WhereNode
from django.utils.functional import cached_property

from . import _core, _orm_expressions, _orm_relations, _orm_root, _orm_schema
from ._orm_aggregates import _FIELD_HOOKS, _attributes
from ._orm_eligibility import _COMPILERS, _ORDER_HOOKS, _SQL, standard_compiler
from ._orm_hooks import constants, original, stock

_PREFIXES = "UVWX"
_CLASSES = (Exists, Subquery, NegatedExpression, Query, _COMPILERS[Query], WhereNode, Col, Join, Value)
_TEMPLATE = "EXISTS(%(subquery)s)"
_SCALAR = "(%(subquery)s)"
_template = vars(Exists).get("template")
if type(_template) is not str or _template != _TEMPLATE:
    _template = object()
_scalar = vars(Subquery).get("template")
if type(_scalar) is not str or _scalar != _SCALAR:
    _scalar = object()
_OUTPUT = vars(Exists).get("output_field")
# Django calls these methods when it copies, resolves or converts a subquery.
_METHODS = (
    "_convert_value_noop",
    "_identity",
    "_output_field_or_none",
    "bump_prefix",
    "conditional",
    "contains_aggregate",
    "contains_over_clause",
    "convert_value",
    "copy",
    "get_db_converters",
    "output_field",
)


def _function(value):
    cls = type(value)
    if cls is property:
        return value.fget
    if cls is cached_property:
        return value.func
    return value.__func__ if cls is staticmethod or cls is classmethod else value


def _methods(classes, names):
    """Keep each definition of these names. Reject one that an application installed before Bolt."""
    for base in {base for cls in classes for base in cls.__mro__[:-1]}:
        attrs = vars(base)
        present = {name: attrs[name] for name in names if name in attrs}
        for name, value in present.items():
            if type(value) is not bool and value is not _OUTPUT and not stock(name, _function(value)):
                present[name] = object()
        yield constants(base, set(names).difference(present), **present)


_GUARD = _core._OrmGuard(
    (
        constants(Exists, template=_template, output_field=_OUTPUT),
        constants(Subquery, template=_scalar),
        constants(ResolvedOuterRef, resolve_expression=original(ResolvedOuterRef, "resolve_expression")),
        *_methods((Exists, Subquery, NegatedExpression, Query, Value, Col), _METHODS),
        *_methods((WhereNode,), ("_resolve_leaf", "_resolve_node")),
    )
)
_COLUMN = _orm_expressions._RESOLVED[Col] | {"is_summary"}
_CONSTANT = _orm_expressions._RESOLVED[Value]
_EXISTS = _orm_expressions._STATE | {"query", "extra", "template", "is_summary", "convert_value"}
_NEGATED = _orm_expressions._STATE | {"expression", "is_summary", "convert_value"}
_REFERENCE = frozenset(("name", "_constructor_args", "possibly_multivalued"))
_SUBQUERY = _EXISTS
SUBQUERIES = (Exists, NegatedExpression, Subquery, Query)
_NOOP = vars(BaseExpression).get("_convert_value_noop")
_COMPARISONS = ("exact", "gt", "gte", "lt", "lte", "isnull", "in")
_AGGREGATE_FLAGS = ("contains_aggregate", "contains_over_clause")


def is_subquery(value):
    return type(cls := type(value)) is type and cls in SUBQUERIES


def standard():
    """Check the Django methods that render a subquery, and the lookup that compares EXISTS with True."""
    return (
        standard_compiler()
        and _GUARD.unchanged()
        and all(_SQL[cls].unchanged() for cls in _CLASSES)
        and (exact := _orm_schema._LOOKUP_CLASSES[Exact]) is not None
        and exact.unchanged()
        and _orm_schema._registered(_OUTPUT, "exact") is Exact
    )


def _member(expr, name):
    return data.get(name) if type(data := vars(expr)) is dict else None


def may_lower(children, annotations):
    """Reject an inner query with a lock, a group or a set operation before the other checks."""
    for expr in (*children, *annotations.values()):
        if type(expr) is Exact:
            expr = _member(expr, "lhs")
        elif type(expr) is In or type(expr) is RelatedIn:
            expr = _member(expr, "rhs")
        if type(expr) is Exists or type(expr) is Subquery:
            expr = _member(expr, "query")
        if type(expr) is Query and (
            type(data := vars(expr)) is not dict
            or any(type(key) is not str or key not in _orm_root._NESTED for key in data)
        ):
            return False
    return True


def resolves_path(nodes):
    """Tell if a filter has a keyword. Django also accepts these comparisons without one, and then stores no joins."""
    for node in nodes:
        if type(node) is WhereNode:
            if resolves_path(vars(node).get("children", ())):
                return True
        elif type(node) not in _orm_expressions._COMPARISONS:
            return True
    return False


def _column(expr, sources):
    """Return the path and the column of a Col on one of these tables."""
    data = _attributes(expr)
    if (
        data is None
        or not data.keys() <= _COLUMN
        or any(data.get(flag, False) is not False for flag in _AGGREGATE_FLAGS)
        or type(alias := data.get("alias")) is not str
        or (source := sources.get(alias)) is None
    ):
        return None
    prefix, table = source
    if (i := table._checks.position(data.get("target"))) is None:
        return None
    field, _, column, _ = table._fields[i]
    # ForeignKey.get_col() can give the target field to a Col.
    target = table._targets.get(i)
    output = data.get("output_field")
    if output is not field and (target is None or output is not target[1]):
        return None
    return prefix, column


def _boolean(field):
    return (
        type(field) is BooleanField
        and (data := _attributes(field)) is not None
        and _FIELD_HOOKS.isdisjoint(data)
        and not data.get("instance_lookups")
    )


def _same_value(data):
    """Tell if Django gives the value of the driver to the caller."""
    return "convert_value" not in data or (
        type(_NOOP) is staticmethod and data["convert_value"] is _NOOP.__func__ and _orm_expressions.standard_scalars()
    )


def _result(data, sources, output, converters):
    """Return the field and the lookups of the one column of a query."""
    field = vars(data["select"][0])["target"]
    prefix, table = sources[vars(data["select"][0])["alias"]]
    i = table._checks.position(field)
    column = table._fields[i][2]
    if table.conversions and column[1] in table.conversions:
        return None
    if output is not None and output is not field and type(output) is not type(field):
        return None
    for source in (field, output):
        if source is not None and not _orm_expressions.stock_output({"output_field": source}, type(source)):
            return None
    for attrs in converters:
        if "convert_value" in attrs and not (
            _same_value(attrs)
            or _orm_expressions.stock_output(
                {"output_field": field, "convert_value": attrs["convert_value"]}, type(field)
            )
        ):
            return None
    result = field, table._fields[i][3]
    return result if stock_result(result) else None


def stock_result(result):
    """Check the lookups that a filter on this annotation can use."""
    field, allowed = result
    return type(field) in _orm_schema._REGISTRIES and all(
        name in allowed and _orm_schema._registered(field, name) is allowed[name] for name in _COMPARISONS
    )


def _constant(annotations):
    """Exists() replaces the selection of its query with the number one."""
    if len(annotations) != 1 or type(value := annotations.get("a")) is not Value:
        return False
    data = _attributes(value)
    return (
        data is not None
        and data.keys() <= _CONSTANT
        and type(number := data.get("value")) is int
        and number == 1
        and data.get("for_save") is False
        and _orm_expressions.stock_output(data, IntegerField)
    )


def retain(annotations):
    """Leave the state of Django's compiler on each Exists() that a public query selects."""
    for expr in annotations.values():
        if type(expr) is NegatedExpression:
            expr = expr.expression
        if type(expr) is Exists:
            query = expr.query
            _ = query.annotation_select
            if not query.alias_map:
                counts = query.alias_refcount.copy()
                query.get_initial_alias()
                query.reset_refcounts(counts)


def _aliases(data, base):
    """Return the alias prefix of a query, and tell if its tables use that prefix."""
    aliases = data["alias_map"]
    prefix = data.get("alias_prefix", "T")
    used = data.get("subq_aliases", frozenset("T"))
    if type(prefix) is not str or type(used) is not frozenset or any(type(item) is not str for item in used):
        return None
    root = next(iter(aliases), None)
    if any(type(alias) is not str for alias in aliases):
        return None
    if prefix == "T":
        # Query.bump_prefix() takes the first letter that no nested query has.
        prefix = next((name for name in _PREFIXES if name not in used), None)
        return None if prefix is None or (aliases and root != base._table) else (prefix, bool(aliases), False)
    if prefix not in _PREFIXES or len(prefix) != 1:
        return None
    if root is None or (root == base._table and len(aliases) == 1):
        return prefix, False, True
    if any(alias != f"{prefix}{i}" for i, alias in enumerate(aliases)):
        return None
    return prefix, True, True


class Scope:
    """The tables of one query, by alias. A subquery can refer to them."""

    __slots__ = ("depth", "missing", "operands", "parent", "resolved", "sources")

    def __init__(self, sources, operands, parent=None, resolved=True):
        self.sources = sources
        self.operands = operands
        self.parent = parent
        self.resolved = resolved
        self.depth = 0 if parent is None else parent.depth + 1
        self.missing = []

    @classmethod
    def outer(cls, schema):
        """Describe a deferred plan. It has paths, but no aliases yet."""
        return cls(dict(enumerate(_orm_relations.forward_tables(schema))), [], None, False)

    def snapshot(self, expr, *, annotation=False):
        """Read a new Exists(). Replay a copy, because the caller can keep the expression."""
        cls = type(expr)
        if cls is not Exists and cls is not NegatedExpression and not (annotation and cls is Subquery):
            return None
        if not standard():
            return None
        if cls is NegatedExpression:
            if type(data := vars(expr)) is not dict or type(inner := data.get("expression")) is not Exists:
                return None
            clone = expr.copy()
            clone.expression = inner.copy()
        else:
            clone = expr.copy()
        return self.annotation(clone, clone) if annotation else self.exists(clone, clone)

    def annotation(self, expr, snapshot=None):
        """Read a subquery that gives a column to the outer query."""
        cls = type(expr)
        if cls is Exists or cls is NegatedExpression:
            data = _attributes(expr)
            if data is None or not _same_value(data):
                return None
            return self.exists(expr, snapshot)
        if cls is Query and snapshot is None:
            # Django 6.0 replaces a resolved Subquery() with its query.
            return self.operand(expr, "scalar", None)
        if (
            cls is not Subquery
            or (data := _attributes(expr)) is None
            or not data.keys() <= _SUBQUERY
            or any(data.get(name, False) is not False for name in _AGGREGATE_FLAGS)
            or type(extra := data.get("extra")) is not dict
            or extra
            or type(template := data.get("template", _SCALAR)) is not str
            or template != _SCALAR
        ):
            return None
        return self.operand(data.get("query"), "scalar", snapshot, data)

    def annotations(self, items):
        """Replace each subquery with its operand. The other annotations stay the same."""
        result = {}
        for alias, expr in items.items():
            if is_subquery(expr) and (expr := self.annotation(expr)) is None:
                return None
            result[alias] = expr
        return result

    def __call__(self, node, lookup, negated):
        """Read one operand of a resolved lookup, or a lookup without a column."""
        if not lookup:
            if (
                type(node) is Exact
                and (data := _attributes(node)) is not None
                and type(flag := data.get("rhs")) is bool
            ):
                return self.exists(data.get("lhs"), None, flag)
            if self.parent is not None:
                return None
            base = next(iter(self.sources.values()))[1]
            tree = _orm_expressions.condition(node, self.sources, base)
            return None if tree is None else _core._OrmOperand(tree)
        if type(node) is Query:
            if lookup not in ("in", "exact"):
                return None
            return self.operand(node, lookup, None)
        if self.parent is None:
            return self._local(node, negated)
        tree = self.tree(node, negated)
        return None if tree is None else _core._OrmOperand(tree)

    def _local(self, node, negated):
        """Read the right side of a comparison in a query without an outer query."""
        cls = type(node)
        # Django adds a null test for a nullable column below NOT.
        if type(cls) is not type or cls is Value or (cls is Col and negated):
            return None
        base = next(iter(self.sources.values()))[1]
        tree = _orm_expressions.operand(node, self.sources, base)
        return None if tree is None else _core._OrmOperand(tree)

    def exists(self, expr, snapshot, flag=True):
        negated = False
        if type(expr) is NegatedExpression:
            data = _attributes(expr)
            if (
                data is None
                or not data.keys() <= _NEGATED
                or any(data.get(name, False) is not False for name in _AGGREGATE_FLAGS)
                or not _boolean(data.get("output_field"))
            ):
                return None
            expr, negated = data["expression"], True
        if type(expr) is not Exists or (negated and not flag) or not _boolean(_OUTPUT):
            return None
        data = _attributes(expr)
        if (
            data is None
            or not data.keys() <= _EXISTS
            or any(data.get(name, False) is not False for name in _AGGREGATE_FLAGS)
            or type(extra := data.get("extra")) is not dict
            or extra
            or type(template := data.get("template", _TEMPLATE)) is not str
            or template != _TEMPLATE
            or data.get("output_field", _OUTPUT) is not _OUTPUT
        ):
            return None
        return self.operand(data.get("query"), "exists" if flag and not negated else "not exists", snapshot)

    def operand(self, query, form, snapshot, wrapper=None):
        """Build the plan of a nested query, and record it for the checks before each read."""
        if self.depth >= len(_PREFIXES) - 1 or len(self.operands) >= 64 or not standard():
            return None
        exists = form in ("exists", "not exists")
        scalar = form == "scalar"
        if type(query) is not Query or type(vars(query)) is not dict or type(vars(query).get("model")) is not ModelBase:
            return None
        data = _orm_root.read_state(query, query.model, filtered=True, nested=True)
        if (
            data is None
            or (base := _orm_schema.schema_for(query.model)) is None
            or not base.resolves_fields()
            or (names := _aliases(data, base)) is None
            or any(data.get(name, False) is not False for name in _AGGREGATE_FLAGS)
            or type(data.get("contains_subquery", False)) is not bool
            or ("convert_value" in data and not scalar)
        ):
            return None
        prefix, aliased, resolved = names
        start = _trimmed(data) if exists and aliased else 0
        if start and (base := _excluded(data, start)) is None:
            return None
        if not self._selects(data, exists) or (graph := _graph(data, base, start)) is None:
            return None
        schema, sources, bindings, joins = graph
        plan = schema.plan
        if aliased and (plan := plan.aliased(prefix, start)) is None:
            return None
        if (plan := _shape(plan, data, base, exists)) is None:
            return None
        if children := vars(data["where"])["children"]:
            inner = Scope(sources, self.operands, self, resolved)
            plan = plan.filter_resolved(
                Q,
                base._checks,
                children,
                _orm_schema.TERMINAL_COMPARISONS,
                base._targets,
                bindings,
                nested=inner,
                scoped=True,
            )
            if plan is None:
                return None
        if not exists and (plan := _project(plan, data, base, sources)) is None:
            return None
        if joins and not plan.matches_joins(joins):
            return None
        low, high = data.get("low_mark", 0), data.get("high_mark")
        if type(low) is not int or low < 0 or (high is not None and (type(high) is not int or high <= low)):
            return None
        if exists and high != low + 1:
            return None
        # EXISTS always reads one row.
        if (low or (high is not None and not exists)) and (plan := plan.slice(low, high)) is None:
            return None
        operand = plan.as_subquery(snapshot, form, _PREFIXES.index(prefix))
        if operand is not None:
            if not scalar and (data.get("order_by") or (data.get("default_ordering", True) and base._ordering)):
                # Django caches this name for ORDER BY. All clones share the operand.
                _ = query.base_table
            output = None
            if scalar:
                explicit = None if wrapper is None else wrapper.get("output_field")
                output = _result(data, sources, explicit, (data, wrapper or {}))
                if output is None:
                    return None
            self.operands.append((query.model, schema, plan, data.get("_db"), output))
        return operand

    @staticmethod
    def _selects(data, exists):
        """Check the state that Exists() or a lookup leaves on its query."""
        annotations = data["annotations"]
        mask = data.get("annotation_select_mask")
        # The compiler caches the selected annotations of a query in SELECT.
        cache = data.get("_annotation_select_cache")
        if cache is not None and (
            type(cache) is not dict
            or cache.keys() != annotations.keys()
            or any(cache[name] is not value for name, value in annotations.items())
        ):
            return False
        if data.get("select_related", False) is not False or type(data.get("select", ())) is not tuple:
            return False
        if not exists:
            return not annotations and not mask and data.get("default_cols") is False and len(data["select"]) == 1
        return (
            _constant(annotations)
            and type(mask) is set
            and len(mask) == 1
            and data.get("default_cols") is False
            and not data["select"]
            and data.get("selected") is None
        )

    def named(self, name):
        """Find an unresolved outer reference on the tables of this query."""
        path, _, leaf = name.rpartition("__")
        prefix = path and path + "__"
        for source, table in self.sources.values():
            if source == prefix:
                for field, _, column, _ in table._fields:
                    if leaf in column[:2] or (leaf == "pk" and field is table._pk):
                        return prefix, column
        if self.parent is None and not self.resolved:
            self.missing.append(name)
        return None

    def tree(self, expr, negated=False, depth=0):
        """Describe the right side of a comparison."""
        cls = type(expr)
        if depth > 12:
            return None
        if cls is Col:
            if (found := _column(expr, self.sources)) is not None:
                # Django adds its own null test for a nullable column below NOT.
                return None if negated and not depth else ("F", found[0] + found[1][1])
            scope, level = self.parent, 0
            while scope is not None:
                if (found := _column(expr, scope.sources)) is not None:
                    return "O", found[0] + found[1][1], level, found[1][3]
                scope, level = scope.parent, level + 1
            return None
        if cls is ResolvedOuterRef:
            # A resolved query keeps only the references to the query above its outer query.
            level = int(self.resolved)
            scope = self.parent.parent if self.resolved and self.parent is not None else self.parent
            data = _attributes(expr)
            if (
                scope is None
                or data is None
                or not data.keys() <= _REFERENCE
                or type(name := data.get("name")) is not str
                or (found := scope.named(name)) is None
            ):
                return None
            return "O", found[0] + found[1][1], level, found[1][3]
        data = _attributes(expr) if cls is Value or cls is CombinedExpression else None
        if (
            data is None
            or not data.keys() <= _orm_expressions._RESOLVED[cls]
            or any(data.get(flag, False) is not False for flag in _AGGREGATE_FLAGS)
        ):
            return None
        if cls is Value:
            value = data.get("value")
            output = IntegerField if type(value) is int else FloatField if type(value) is float else None
            if output is None or data.get("for_save") is not False or not _orm_expressions.stock_output(data, output):
                return None
            return "V", value
        connector = data.get("connector")
        if (
            type(connector) is not str
            or connector not in _orm_expressions._OPERATORS
            or (lhs := self.tree(data.get("lhs"), negated, depth + 1)) is None
            or (rhs := self.tree(data.get("rhs"), negated, depth + 1)) is None
        ):
            return None
        # The operands are resolved if Django found their output type.
        if "output_field" in data and not _orm_expressions._cached_output(data, expr):
            return None
        return connector, lhs, rhs


def _trimmed(data):
    """Count the leading tables that Django removed from the subquery of an exclude()."""
    refs = data["alias_refcount"]
    return next((i for i, alias in enumerate(data["alias_map"]) if refs.get(alias) != 0), 0)


def _key(data):
    """Return the column that links the subquery of an exclude() to its outer query."""
    children = vars(data["where"])["children"]
    column = _member(children[-1], "lhs") if children else None
    return _member(column, "target") if type(column) is Col else None


def _excluded(data, start):
    """Find the table of an exclude() that Django selects. The last condition names its model."""
    entry = tuple(data["alias_map"].values())[start]
    field = _key(data)
    model = None if field is None else vars(field).get("model")
    if type(entry) is not BaseTable or type(model) is not ModelBase:
        return None
    base = _orm_schema.schema_for(model)
    return base if base is not None and base._table == entry.table_name and base.resolves_fields() else None


def _graph(data, base, start=0):
    """Return the schema, its tables by alias, and the state of each join."""
    aliases, refs = data["alias_map"], data["alias_refcount"]
    if not aliases:
        return base, {}, {}, None
    sources, tables, bindings, optional = {}, {}, {}, {}
    links = _orm_relations.Links()
    paths, joins = [], []
    if len(aliases) > 65 or len(refs) != len(aliases) or any(type(key) is not str for key in refs):
        return None
    for alias, entry in islice(aliases.items(), start, None):
        attrs = _attributes(entry)
        if attrs is None or attrs.get("table_alias") != alias or type(count := refs.get(alias)) is not int:
            return None
        if not sources:
            if type(entry) is not BaseTable or len(attrs) != 2 or attrs.get("table_name") != base._table:
                return None
            if count < 0 or (not count and len(aliases) > 1):
                return None
            sources[alias] = tables[alias] = ("", base)
            optional[alias] = False
            bindings[alias] = ("", base._checks, base._targets, False)
            if start and (relation := _key(data)) is not None:
                bindings[alias] += (None, vars(relation).get("remote_field"))
            continue
        if (
            type(entry) is not Join
            or len(attrs) != 9
            or attrs.get("filtered_relation", False) is not None
            or type(parent := attrs.get("parent_alias")) is not str
            or parent not in tables
            or type(kind := attrs.get("join_type")) is not str
            or kind not in ("INNER JOIN", "LEFT OUTER JOIN")
            or type(nullable := attrs.get("nullable")) is not bool
            or count < 0
        ):
            return None
        prefix, source = tables[parent]
        if (found := _orm_relations.edge(attrs.get("join_field"), source)) is None:
            return None
        name, table, pair, columns = found
        if (
            table._table != attrs.get("table_name")
            or not _orm_relations.single_pair(attrs.get("join_fields"), *pair)
            or not _orm_relations.single_pair(attrs.get("join_cols"), *columns)
        ):
            return None
        path = links.path(alias, field := attrs["join_field"], parent, prefix, name, source, table)
        if path is None:
            return None
        joins.append((count > 0, kind == "INNER JOIN"))
        optional[alias] = nullable or optional[parent]
        tables[alias] = (path + "__", table)
        bindings[alias] = links.binding(alias, field, path, table, optional[alias])
        if path:
            paths.append(path)
            sources[alias] = tables[alias]
    if not any(active for active, _ in joins):
        # A trimmed join takes an alias, but no clause names it.
        return base, sources, bindings, None
    schema = _orm_relations.existing(base, tuple(paths), None)
    if schema is None or not schema.resolves_fields():
        return None
    if len(tables) > len(schema.tables) or any(
        source is not schema.tables[i] for i, (_, source) in enumerate(tables.values())
    ):
        return None
    return schema, sources, bindings, joins


def _shape(plan, data, base, exists):
    """Add the ordering and the DISTINCT flag of a live query."""
    order = data.get("order_by", ())
    default = data.get("default_ordering", True)
    if type(order) is not tuple or any(type(key) is not str for key in order) or type(default) is not bool:
        return None
    if data.get("extra_order_by", ()) != () or type(standard := data.get("standard_ordering", True)) is not bool:
        return None
    if order or not default:
        plan = plan.order_by(order)
    if exists:
        if order or default:
            return None
    elif (order or (default and base._ordering)) and not _ORDER_HOOKS.unchanged():
        return None
    if plan is not None and not standard:
        plan = plan.reverse()
    if "distinct" in data or "distinct_fields" in data:
        if plan is None or data.get("distinct") is not True or data.get("distinct_fields", ()) != ():
            return None
        plan = plan.distinct(())
    return plan


def _project(plan, data, base, sources):
    """Select the one column of an operand. Django gives no name to the default primary key."""
    if (found := _column(data["select"][0], sources)) is None:
        return None
    prefix, column = found
    selected = data.get("selected")
    if selected is None:
        return plan if not prefix and column is base._fields[base._checks.position(base._pk)][2] else None
    if type(selected) is not dict or len(selected) != 1:
        return None
    name, index = next(iter(selected.items()))
    if type(name) is not str or type(index) is not int or index != 0:
        return None
    if name not in (prefix + column[0], prefix + column[1]) and not (
        name == "pk" and not prefix and column is base._fields[base._checks.position(base._pk)][2]
    ):
        return None
    return plan.project((name,))
