"""Read the Query of a subquery into a native operand.

Django resolves a subquery against its outer query: it gives each table an
alias and turns each OuterRef() into a column of the outer query. Read both
states, because a caller can also give a new Exists() to filter().
"""

from __future__ import annotations

from django.db.models import BooleanField, FloatField, IntegerField, Q, Value
from django.db.models.base import ModelBase
from django.db.models.expressions import Col, CombinedExpression, Exists, NegatedExpression, ResolvedOuterRef, Subquery
from django.db.models.lookups import Exact
from django.db.models.sql.datastructures import BaseTable, Join
from django.db.models.sql.query import Query
from django.db.models.sql.where import WhereNode

from . import _core, _orm_expressions, _orm_relations, _orm_root, _orm_schema
from ._orm_aggregates import _FIELD_HOOKS, _attributes
from ._orm_eligibility import _COMPILERS, _ORDER_HOOKS, _SQL, standard_compiler
from ._orm_hooks import constants, original

_PREFIXES = "UVWX"
_CLASSES = (Exists, Subquery, NegatedExpression, Query, _COMPILERS[Query], WhereNode, Col, Join, Value)
_TEMPLATE = "EXISTS(%(subquery)s)"
_template = vars(Exists).get("template")
if type(_template) is not str or _template != _TEMPLATE:
    _template = object()
_OUTPUT = vars(Exists).get("output_field")
_GUARD = _core._OrmGuard(
    (
        constants(Exists, template=_template, output_field=_OUTPUT),
        constants(ResolvedOuterRef, resolve_expression=original(ResolvedOuterRef, "resolve_expression")),
    )
)
_COLUMN = _orm_expressions._RESOLVED[Col] | {"is_summary"}
_CONSTANT = _orm_expressions._RESOLVED[Value]
_EXISTS = _orm_expressions._STATE | {"query", "extra", "template", "is_summary", "convert_value"}
_NEGATED = _orm_expressions._STATE | {"expression", "is_summary", "convert_value"}
_REFERENCE = frozenset(("name", "_constructor_args", "possibly_multivalued"))
_AGGREGATE_FLAGS = ("contains_aggregate", "contains_over_clause")


def standard():
    """Check the Django methods that render a subquery."""
    return standard_compiler() and _GUARD.unchanged() and all(_SQL[cls].unchanged() for cls in _CLASSES)


def resolves_path(nodes):
    """Tell if a filter names a column. Exists() alone adds no table to a query."""
    for node in nodes:
        if type(node) is WhereNode:
            if resolves_path(vars(node).get("children", ())):
                return True
        elif type(node) is not Exact or type(vars(node).get("lhs")) not in (Exists, NegatedExpression):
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

    def snapshot(self, expr):
        """Read a new Exists(). Replay a copy, because the caller can keep the expression."""
        cls = type(expr)
        if (cls is not Exists and cls is not NegatedExpression) or not standard():
            return None
        if cls is NegatedExpression:
            if type(data := vars(expr)) is not dict or type(inner := data.get("expression")) is not Exists:
                return None
            clone = expr.copy()
            clone.expression = inner.copy()
        else:
            clone = expr.copy()
        return self.exists(clone, clone)

    def __call__(self, node, lookup, negated):
        """Read one operand of a resolved lookup, or a lookup without a column."""
        if not lookup:
            data = _attributes(node)
            if type(node) is not Exact or type(flag := data["rhs"]) is not bool:
                return None
            return self.exists(data["lhs"], None, flag)
        if type(node) is Query:
            if lookup not in ("in", "exact"):
                return None
            return self.operand(node, lookup, None)
        tree = self.tree(node, negated)
        # A plan without an outer reference has its own rules for F().
        return None if tree is None or (self.parent is None) else _core._OrmOperand(tree)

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

    def operand(self, query, form, snapshot):
        """Build the plan of a nested query, and record it for the checks before each read."""
        if self.depth >= len(_PREFIXES) - 1 or len(self.operands) >= 64 or not standard():
            return None
        exists = form in ("exists", "not exists")
        if type(query) is not Query or type(vars(query)) is not dict or type(vars(query).get("model")) is not ModelBase:
            return None
        data = _orm_root.read_state(query, query.model, filtered=True, nested=True)
        if (
            data is None
            or (base := _orm_schema.schema_for(query.model)) is None
            or not base.resolves_fields()
            or (names := _aliases(data, base)) is None
        ):
            return None
        prefix, aliased, resolved = names
        if not self._selects(data, exists) or (graph := _graph(data, base)) is None:
            return None
        schema, sources, bindings, joins = graph
        plan = schema.plan
        if aliased and (plan := plan.aliased(prefix)) is None:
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
            if data.get("order_by") or (data.get("default_ordering", True) and base._ordering):
                # Django caches this name for ORDER BY. All clones share the operand.
                _ = query.base_table
            self.operands.append((query.model, schema, plan, data.get("_db")))
        return operand

    @staticmethod
    def _selects(data, exists):
        """Check the state that Exists() or a lookup leaves on its query."""
        annotations = data["annotations"]
        mask = data.get("annotation_select_mask")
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
        if "output_field" in data:
            # The operands are resolved if Django found their output type.
            probe = object.__new__(CombinedExpression)
            vars(probe).update(lhs=data["lhs"], rhs=data["rhs"], connector=connector)
            if not _orm_expressions._cached_output(data, probe):
                return None
        return connector, lhs, rhs


def _graph(data, base):
    """Return the schema, its tables by alias, and the state of each join."""
    aliases, refs = data["alias_map"], data["alias_refcount"]
    if not aliases:
        return base, {}, {}, None
    sources, bindings, optional = {}, {}, {}
    paths, joins = [], []
    if len(aliases) > 65 or len(refs) != len(aliases) or any(type(key) is not str for key in refs):
        return None
    for alias, entry in aliases.items():
        attrs = _attributes(entry)
        if attrs is None or attrs.get("table_alias") != alias or type(count := refs.get(alias)) is not int:
            return None
        if not sources:
            if type(entry) is not BaseTable or len(attrs) != 2 or attrs.get("table_name") != base._table:
                return None
            if count < 0 or (not count and len(aliases) > 1):
                return None
            sources[alias] = ("", base)
            optional[alias] = False
            bindings[alias] = ("", base._checks, base._targets, False)
            continue
        if (
            type(entry) is not Join
            or len(attrs) != 9
            or attrs.get("filtered_relation", False) is not None
            or type(parent := attrs.get("parent_alias")) is not str
            or parent not in sources
            or type(kind := attrs.get("join_type")) is not str
            or kind not in ("INNER JOIN", "LEFT OUTER JOIN")
            or type(nullable := attrs.get("nullable")) is not bool
            or count < 0
        ):
            return None
        prefix, source = sources[parent]
        if (found := _orm_relations.edge(attrs.get("join_field"), source)) is None:
            return None
        name, table, pair, columns = found
        if (
            table._table != attrs.get("table_name")
            or not _orm_relations.single_pair(attrs.get("join_fields"), *pair)
            or not _orm_relations.single_pair(attrs.get("join_cols"), *columns)
        ):
            return None
        path = prefix + name
        paths.append(path)
        joins.append((count > 0, kind == "INNER JOIN"))
        optional[alias] = nullable or optional[parent]
        sources[alias] = (path + "__", table)
        bindings[alias] = (path + "__", table._checks, table._targets, optional[alias])
    if not any(active for active, _ in joins):
        # A trimmed join takes an alias, but no clause names it.
        return base, sources, bindings, None
    schema = _orm_relations.existing(base, tuple(paths), None)
    if schema is None or not schema.resolves_fields():
        return None
    if any(source is not schema.tables[i] for i, (_, source) in enumerate(sources.values())):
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
