"""Keep application ForeignObject join restrictions on their Django worker."""

from __future__ import annotations

from copy import copy
from inspect import getattr_static
from types import FunctionType

from django.core.exceptions import FieldDoesNotExist
from django.db.models import ForeignObject, ForeignObjectRel, ManyToManyField
from django.db.models.expressions import Col
from django.db.models.fields.related_lookups import RelatedExact, RelatedIn
from django.db.models.fields.reverse_related import ManyToManyRel, ManyToOneRel, OneToOneRel
from django.db.models.query_utils import PathInfo
from django.db.models.sql.datastructures import Join
from django.db.models.sql.where import WhereNode

from . import _core
from ._orm_eligibility import (
    _FIELD_HOOKS,
    _RELATIONS,
    _REVERSE_HOOKS,
    _column,
    _field,
    _model,
    can_compile,
    ordinary_options,
    safe_value,
)
from ._orm_generic import DeferredContentTypes
from ._orm_hooks import CLASS_METADATA, django_hooks


class Restriction:
    """An extra ON condition whose owner controls its SQL and bound parameters."""

    __slots__ = ("join",)

    def __init__(self, join):
        self.join = join

    def resolve(self):
        join = self.join
        relation = join.join_field
        condition = relation.get_extra_restriction(join.table_alias, join.parent_alias)
        if condition:
            return condition, safe_value(condition, sql_only=True)
        if not join.join_fields:
            field = getattr(relation, "field", relation)
            raise ValueError(
                f"Join generated an empty ON clause. {field.__class__} did not yield either "
                "joining columns or extra restrictions."
            )
        return None

    @staticmethod
    def render(compiler, condition):
        # Match Django's backend-specific dispatch for a user expression.
        hook = getattr(condition, "as_postgresql", None) or condition.as_sql
        sql, params = hook(compiler, compiler.connection)
        return sql, tuple(params)


def _custom(relation):
    cls = type(relation)
    if type(cls) is not type:
        return False
    if issubclass(cls, ForeignObjectRel):
        cls = type(getattr_static(relation, "field", None))
    if type(cls) is not type or not issubclass(cls, ForeignObject):
        return False
    module = vars(cls).get("__module__")
    return type(module) is str and not module.startswith("django.")


def _target_key(lookup, restrictions):
    """A related equality/IN lookup prepares the key against target_field."""
    lhs = vars(lookup).get("lhs")
    if type(lhs) is not Col or type(lhs.alias) is not str or lhs.alias not in restrictions:
        return lookup
    relation = restrictions[lhs.alias].join.join_field
    if lhs.output_field is not relation:
        return lookup
    methods = ("__getattribute__", "__getattr__", "target_field", "path_infos", "get_internal_type")
    checks = django_hooks((type(relation),), methods)
    if not _core._OrmGuard(tuple(checks.values())).unchanged():
        return lookup
    data = vars(relation)
    if (
        "get_internal_type" in data
        or "target_field" in data
        or type(paths := data.get("path_infos")) is not list
        or not paths
        or type(path := paths[-1]) is not PathInfo
        or type(path.target_fields) is not tuple
        or len(path.target_fields) != 1
        or path.target_fields[0] is not lhs.target
    ):
        return lookup
    # Compare the resolved key directly. Leave the original tree untouched
    # for application hooks inspecting compiler.where or reusing the Query.
    result = copy(lookup)
    result.lhs = copy(lhs)
    result.lhs.output_field = lhs.target
    return result


def _standard_path(field):
    """Require stock path resolution, joining pairs, and related column access."""
    if not _custom(field) or ForeignObject not in type(field).__mro__:
        return False
    for base in type(field).__mro__:
        if base is ForeignObject:
            break
        for key, value in vars(base).items():
            if key in CLASS_METADATA:
                continue
            if key == "requires_unique_target" and type(value) is bool:
                continue
            if (
                key not in ("get_extra_restriction", "get_extra_descriptor_filter", "contribute_to_class")
                or type(value) is not FunctionType
            ):
                return False
    data = vars(field)
    if (
        not _FIELD_HOOKS.isdisjoint(data)
        or type(remote := data.get("remote_field")) is not ForeignObjectRel
        or vars(remote).get("field") is not field
        or not _model(remote.model, False, set(), sql_only=True)
        or type(left := data.get("from_fields")) not in (tuple, list)
        or type(right := data.get("to_fields")) not in (tuple, list)
        or not left
        or len(left) != len(right)
    ):
        return False
    for opts, names in ((field.model._meta, left), (remote.model._meta, right)):
        if any(type(name) is not str or not _field(_column(opts, name)) for name in names):
            return False
    return True


def _selected_restriction(model, requested):
    """Match joins that are allocated later, during select_related expansion."""
    if not ordinary_options(model._meta):
        return None
    selected = []
    for name, nested in requested.items():
        if type(name) is not str or type(nested) is not dict or nested:
            return None
        try:
            field = model._meta.get_field(name)
        except FieldDoesNotExist:
            return None
        if not _standard_path(field):
            return None
        selected.append(field)

    def match(join):
        if any(join.join_field is field for field in selected):
            return Restriction(join)
        return None

    return match


def _reachable(model, requested, filtered=()):
    """Identify real joins for eligibility without following invalid paths."""
    seen = set()
    if type(requested) is not dict or not _model(model, False, seen, sql_only=True):
        return None
    # A shared subpath can participate in two independent joins. Reject
    # only a cycle in the current branch, even for repeated self-joins.
    active = {id(requested)}
    root = {}
    stack = [(model._meta, requested, root, iter(requested.items()))]
    pruned = False
    while stack:
        opts, selection, checked, items = stack[-1]
        item = next(items, None)
        if item is None:
            pruned |= len(selection) != len(checked)
            active.remove(id(selection))
            stack.pop()
            continue
        name, nested = item
        if type(name) is not str or type(nested) is not dict or id(nested) in active:
            return None
        if selection is requested and name in filtered:
            checked[name] = nested
            continue
        try:
            field = opts.get_field(name)
        except FieldDoesNotExist:
            continue
        cls = type(field)
        if type(cls) is not type:
            return None
        if cls in (ManyToManyField, ManyToManyRel) or any(f is field for f in opts.private_fields):
            continue
        if cls in (OneToOneRel, ManyToOneRel, ForeignObjectRel):
            if not _field(field.field):
                return None
            if not field.field.unique:
                continue
            target = field.field.model
        elif cls in _RELATIONS:
            if not _field(field):
                return None
            if field.name != name:
                continue
            target = field.remote_field.model
        elif _field(field):
            continue
        else:
            return None
        if not _model(target, False, seen, sql_only=True):
            return None
        branch = {}
        checked[name] = branch
        active.add(id(nested))
        stack.append((target._meta, nested, branch, iter(nested.items())))
    # Comparing deeply nested dicts for equality would recurse again.
    return root if pruned else requested


def _validation_query(compiler):
    # Error messages list forward, reverse and filtered relations in model
    # order. Resolve those names on the worker only. Validate every reachable
    # join on a private copy, then let Rust visit the original paths in order.
    query = compiler.query
    if (
        type(query.select_related) is not dict
        or type(query._filtered_relations) is not dict
        or not _REVERSE_HOOKS.unchanged()
    ):
        return None
    checked = _reachable(query.model, query.select_related, query._filtered_relations)
    if checked is None or checked is query.select_related:
        return None
    trusted = copy(compiler)
    trusted.query = copy(query)
    trusted.query.select_related = checked or False
    if can_compile(trusted):
        return query
    return None


def worker_query(compiler):
    """Keep cold generic discriminators and application join hooks on their owner."""
    bindings = DeferredContentTypes()
    if bindings.accepts(compiler):
        return bindings
    # Only accept resolved, nonfiltered application joins in an ordinary SELECT.
    query = compiler.query
    if type(query.select_related) is dict and (invalid := _validation_query(compiler)) is not None:
        return invalid
    if (
        type(query.where) is not WhereNode
        or type(query.where.children) is not list
        or (query.select_related is not False and type(query.select_related) is not dict)
        or query.group_by is not None
        or query.combinator is not None
        or query.select_for_update
        or query.subquery
        or query.explain_info is not None
        or query.annotations
        or query.extra
        or query._filtered_relations
        or type(query.alias_map) is not dict
        or query.high_mark is not None
        and query.high_mark < query.low_mark
    ):
        return None
    restrictions = {}
    aliases = query.alias_map.copy()
    for alias, join in query.alias_map.items():
        if type(join) is Join and _custom(join.join_field):
            if join.filtered_relation is not None or type(alias) is not str:
                return None
            # Validate the actual pairs, WHERE and projection as usual. Keep
            # just the user relation out of the recursive eligibility walk.
            aliases[alias] = copy(join)
            aliases[alias].join_field = None
            restrictions[alias] = Restriction(join)
    if not restrictions and not query.select_related:
        return None
    trusted = copy(compiler)
    trusted.query = copy(query)
    trusted.query.alias_map = aliases
    trusted.query.select_related = False
    trusted.query.where = copy(query.where)
    trusted.query.where.children = [
        _target_key(child, restrictions) if type(child) in (RelatedExact, RelatedIn) else child
        for child in query.where.children
    ]
    if not can_compile(trusted):
        return None
    if query.select_related:
        selected = _selected_restriction(query.model, query.select_related)
        if selected is None:
            return None
        trusted.query._bolt_related_restriction = selected
        trusted.query.select_related = query.select_related
    trusted.query.alias_map = query.alias_map
    trusted.query._bolt_join_restrictions = restrictions
    return trusted.query
