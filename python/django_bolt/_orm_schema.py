"""Describe one PostgreSQL table. Recheck Django's mutable hooks before each native operation."""

from __future__ import annotations

import decimal
from functools import lru_cache

import django
from django.conf import settings
from django.db import models
from django.db.backends.postgresql.compiler import SQLAggregateCompiler, SQLCompiler
from django.db.models import expressions, lookups
from django.db.models.base import ModelBase
from django.db.models.fields import related_lookups
from django.db.models.fields.reverse_related import ManyToOneRel, OneToOneRel
from django.db.models.options import Options
from django.db.models.sql.compiler import PositionRef
from django.db.models.sql.datastructures import BaseTable
from django.db.models.sql.query import Query
from django.db.models.sql.where import WhereNode

from . import _core, _orm_nested, _orm_postgres, _orm_temporal
from ._orm_eligibility import (
    _COLUMN_CONSTRUCTION,
    _COLUMN_HOOKS,
    _COLUMN_MEMBERS,
    _FIELD_HOOKS,
    _LOOKUP_MEMBERS,
    _ORDER_BY,
    _SQL_HOOKS,
    _WHERE_MEMBERS,
    ordinary_options,
)
from ._orm_hooks import class_hooks, constants, custom_scalar, django_hooks

# Django adapts signed integers to psycopg's typed integers. Auto fields
# keep the original integer. Positive fields have a different lower bound.
_KINDS = {
    models.SmallIntegerField: "int2",
    models.IntegerField: "int4",
    models.BigIntegerField: "int8",
    models.SmallAutoField: "smallauto",
    models.AutoField: "auto",
    models.BigAutoField: "bigauto",
    models.PositiveSmallIntegerField: "positive2",
    models.PositiveIntegerField: "positive4",
    models.PositiveBigIntegerField: "positive8",
    models.UUIDField: "uuid",
    models.DateField: "date",
    models.DateTimeField: "datetime",
    models.TimeField: "time",
    models.DurationField: "duration",
    models.DecimalField: "decimal",
    models.BooleanField: "bool",
    models.FloatField: "float",
    models.CharField: "text",
    models.TextField: "longtext",
    models.SlugField: "slug",
    models.EmailField: "email",
    models.URLField: "url",
    models.FilePathField: "file",
    models.ImageField: "file",
    models.FileField: "file",
    models.JSONField: "other",
    # PostgreSQL supplies the final Python value. Leave non-null
    # comparisons on these columns to Django.
    models.BinaryField: "other",
    models.GenericIPAddressField: "other",
}
_RELATIONS = {models.ForeignKey: ManyToOneRel, models.OneToOneField: OneToOneRel}
# A readable column can still have file, JSON, or other save-time behavior.
# Keep this set independent of the read schema, including F() sources.
WRITE_FIELDS = frozenset(
    {
        models.SmallIntegerField,
        models.IntegerField,
        models.BigIntegerField,
        models.SmallAutoField,
        models.AutoField,
        models.BigAutoField,
        models.PositiveSmallIntegerField,
        models.PositiveIntegerField,
        models.PositiveBigIntegerField,
        models.DateField,
        models.DateTimeField,
        models.TimeField,
        models.DurationField,
        models.UUIDField,
        models.DecimalField,
        models.BooleanField,
        models.FloatField,
        models.CharField,
        models.TextField,
        models.SlugField,
        models.EmailField,
        models.URLField,
        models.FilePathField,
        models.ForeignKey,
        models.OneToOneField,
    }
)
_PLAIN = {
    "exact": lookups.Exact,
    "gt": lookups.GreaterThan,
    "gte": lookups.GreaterThanOrEqual,
    "lt": lookups.LessThan,
    "lte": lookups.LessThanOrEqual,
    "in": lookups.In,
    "range": lookups.Range,
    "isnull": lookups.IsNull,
    "contains": lookups.Contains,
    "startswith": lookups.StartsWith,
    "endswith": lookups.EndsWith,
    "iexact": lookups.IExact,
    "icontains": lookups.IContains,
    "istartswith": lookups.IStartsWith,
    "iendswith": lookups.IEndsWith,
    "regex": lookups.Regex,
    "iregex": lookups.IRegex,
}
_TEMPORAL = {
    models.DateField: _PLAIN | _orm_temporal.DATE,
    models.TimeField: _PLAIN | _orm_temporal.TIME,
    models.DateTimeField: _PLAIN | _orm_temporal.TRANSFORMS,
}
_INTEGER = _PLAIN | {
    "exact": lookups.IntegerFieldExact,
    "gt": lookups.IntegerGreaterThan,
    "gte": lookups.IntegerGreaterThanOrEqual,
    "lt": lookups.IntegerLessThan,
    "lte": lookups.IntegerLessThanOrEqual,
}
TRANSFORM_LOOKUPS = {
    name: _INTEGER if cls is models.IntegerField else _TEMPORAL[cls] for name, (_, cls) in _orm_temporal.OUTPUTS.items()
}
TRANSFORM_LOOKUPS.update(dict.fromkeys(_orm_temporal.YEARS, _INTEGER | _orm_temporal.YEAR_LOOKUPS))
# An exact comparison with None on a JSON column can mean JSON null.
# Only Django can interpret the value or a transform path.
_JSON = {"isnull": lookups.IsNull}
_RELATED = {
    "exact": related_lookups.RelatedExact,
    "gt": related_lookups.RelatedGreaterThan,
    "gte": related_lookups.RelatedGreaterThanOrEqual,
    "lt": related_lookups.RelatedLessThan,
    "lte": related_lookups.RelatedLessThanOrEqual,
    "in": related_lookups.RelatedIn,
    "isnull": related_lookups.RelatedIsNull,
}
_SQL_CLASSES = (
    SQLCompiler,
    SQLAggregateCompiler,
    Query,
    BaseTable,
    WhereNode,
    expressions.Col,
    PositionRef,
    expressions.OrderBy,
    expressions.Value,
    expressions.Star,
    models.Count,
)
_FIELD_OVERRIDES = _FIELD_HOOKS | {"target_field", "as_sql", "as_postgresql"}
_FIELD_GUARD = _core._OrmFieldGuard(expressions.Col, _FIELD_OVERRIDES, _COLUMN_HOOKS)
_ordinary = _FIELD_GUARD.ordinary
_DECIMAL = vars(decimal).get("Decimal")


_COLUMN_CLASS = tuple(django_hooks((expressions.Col,), ("__getattribute__",)).values())
_ROW_HOOKS = tuple(
    django_hooks(
        (SQLCompiler,),
        ("results_iter", "get_converters", "apply_converters", "has_composite_fields", "composite_fields_to_tuples"),
    ).values()
)
standard_row_hooks = _core._OrmGuard(_ROW_HOOKS).unchanged
_COMMON = (
    *_orm_postgres.SELECT_COMPILERS,
    *_ROW_HOOKS,
    *_COLUMN_CLASS,
    *_ORDER_BY,
    *_COLUMN_CONSTRUCTION,
    *django_hooks((expressions.Col,), _COLUMN_MEMBERS).values(),
    *django_hooks(_SQL_CLASSES, ("as_sql", "as_postgresql")).values(),
    *django_hooks((BaseTable,), ("table_name", "table_alias")).values(),
    *django_hooks(
        (expressions.OrderBy,), ("__init__", "resolve_expression", "get_source_expressions", "set_source_expressions")
    ).values(),
    *django_hooks((WhereNode,), _WHERE_MEMBERS).values(),
    *django_hooks(
        (SQLCompiler,),
        (
            "__init__",
            "__new__",
            "__getattribute__",
            "__getattr__",
            "__setattr__",
            "compile",
            "get_select",
            "get_order_by",
            "get_from_clause",
            "get_default_columns",
            "quote_name_unless_alias",
        ),
    ).values(),
    *django_hooks((Query,), ("get_compiler", "build_lookup", "_get_col", "get_count", "exists")).values(),
    *django_hooks((expressions.Col,), ("get_db_converters", "select_format", "get_lookup")).values(),
)
_FIELD_METHODS = (
    "__getattribute__",
    "attname",
    "name",
    "column",
    "get_db_converters",
    "from_db_value",
    "as_sql",
    "as_postgresql",
    "get_path_info",
    "get_extra_restriction",
    "get_col",
    "cached_col",
    "select_format",
    "get_internal_type",
    "get_prep_value",
    "get_db_prep_value",
    "to_python",
    "get_lookup",
    "get_transform",
    "get_lookups",
    "get_class_lookups",
    "merge_dicts",
    "get_instance_lookups",
    "_get_lookup",
    "target_field",
)
_FIELD_CLASSES = django_hooks((*_KINDS, *_RELATIONS), _FIELD_METHODS)
# The native writer checks the exact schema, including each FK target.
# Materialized writes may resolve arbitrary fields and need all these checks.
PREPARATION_METHODS = (
    "__repr__",
    "__str__",
    "pre_save",
    "get_db_prep_save",
    "get_db_prep_value",
    "get_prep_value",
    "get_placeholder",
    "get_placeholder_sql",
    "to_python",
    "get_internal_type",
    "get_col",
    "cached_col",
    "db_type",
    "cast_db_type",
    "db_type_parameters",
    "rel_db_type",
    "has_db_default",
)
_WRITE_CLASSES = django_hooks(WRITE_FIELDS, frozenset(PREPARATION_METHODS).difference(_FIELD_METHODS))
_FILTER_CHECKS = {
    cls: _core._OrmGuard((*_COLUMN_CLASS, *(_FIELD_CLASSES[base] for base in cls.__mro__[:-1])))
    for cls in (*_KINDS, *_RELATIONS)
}
_LOOKUP_METHODS = (
    # Query.chain() clones any lookup with a clone attribute.
    "clone",
    "__getattribute__",
    "__getattr__",
    *_LOOKUP_MEMBERS,
    "as_sql",
    "as_postgresql",
    "get_prep_lhs",
    "get_prep_lookup",
    "get_db_prep_lookup",
    "process_lhs",
    "process_rhs",
    "get_rhs_op",
    "rhs_is_direct_value",
    "get_group_by_cols",
)


def _lookup_guard(name, cls, methods=_LOOKUP_METHODS):
    pattern = issubclass(cls, lookups.PatternLookup)
    defaults = {
        "lookup_name": name,
        "can_use_none_as_rhs": False,
        "prepare_rhs": not pattern and name not in ("iexact", "isnull", "regex", "iregex"),
    }
    if issubclass(cls, lookups.FieldGetDbPrepValueMixin):
        defaults["get_db_prep_lookup_value_is_iterable"] = name in ("in", "range")
    if name in ("in", "range"):
        methods += ("batch_process_rhs", "resolve_expression_parameter")
    if pattern:
        defaults["param_pattern"] = {"startswith": "%s%%", "endswith": "%%%s"}.get(name.removeprefix("i"), "%%%s%%")
        if django.VERSION >= (6, 1):
            methods += ("is_simple_lookup",)
    if issubclass(cls, lookups.YearLookup):
        methods += ("year_lookup_bounds", "get_direct_rhs_sql", "get_bound_params")
    checks = class_hooks(cls, methods, **defaults)
    return None if checks is None else _core._OrmGuard(checks)


_LOOKUP_CLASSES = {
    cls: _lookup_guard(name, cls)
    for name, cls in {*_PLAIN.items(), *_INTEGER.items(), *_RELATED.items(), *_orm_temporal.YEAR_LOOKUPS.items()}
}
_LOOKUP_CLASSES.update(_orm_temporal.GUARDS)

# The private terminal checks an already-resolved lookup. Combine its SQL
# and binding hooks to inspect each class dictionary only once.
_COMPARISON_METHODS = tuple(_SQL_HOOKS.union(_LOOKUP_METHODS))
TERMINAL_COMPARISONS = {
    cls: (name, _lookup_guard(name, cls, _COMPARISON_METHODS))
    for mapping in (_INTEGER, _PLAIN, _RELATED, _orm_temporal.YEAR_LOOKUPS)
    for name, cls in mapping.items()
}
# A date or time function between the column and the lookup. A resolved
# lookup reads the values through the output field of this function.
TERMINAL_COMPARISONS.update(
    (
        cls,
        (
            name,
            None
            if (checks := _orm_temporal.CHECKS[cls]) is None
            else _core._OrmGuard(
                (
                    *checks,
                    *(_FIELD_CLASSES[base] for base in _orm_temporal.OUTPUTS[name][1].__mro__[:-1]),
                    constants(vars(_orm_temporal.OUTPUTS[name][0]), _FIELD_OVERRIDES),
                )
            ),
            TRANSFORM_LOOKUPS[name],
        ),
    )
    for name, cls in _orm_temporal.TRANSFORMS.items()
)
# A nested OR or NOT group has no lookup rule. Rust reads its children.
TERMINAL_COMPARISONS[WhereNode] = None


def _standard_decimal():
    return vars(models.fields).get("decimal") is decimal and vars(decimal).get("Decimal") is _DECIMAL


def _registries(cls):
    # The class guards already check Django's registry methods. Keep the
    # dictionaries live so register_lookup() takes effect on a cache hit.
    for base in cls.__mro__[:-1]:
        yield vars(base)
        if base is models.ForeignObject:
            break


_REGISTRIES = {cls: tuple(_registries(cls)) for cls in (*_KINDS, *_RELATIONS)}


def _registered(field, name):
    return _core._orm_registered(field, name, _REGISTRIES[type(field)])


def _transform_lookup(lookups, pos):
    """Check the next transform or lookup against the current output field."""
    index, name = lookups[pos]
    if pos + 1 >= len(lookups) or lookups[pos + 1][0] != index:
        return False
    lookup = lookups[pos + 1][1]
    # A null RHS can turn an exact lookup into an isnull lookup.
    if (
        lookup in ("exact", "iexact")
        and pos + 2 < len(lookups)
        and lookups[pos + 2] == (index, "isnull")
        and not _output_lookup(name, "isnull")
    ):
        return False
    return _output_lookup(name, lookup)


def _output_lookup(name, lookup):
    output, cls = _orm_temporal.OUTPUTS[name]
    expected = TRANSFORM_LOOKUPS[name].get(lookup)
    guard = _LOOKUP_CLASSES.get(expected)
    if guard is None or not guard.unchanged():
        return False
    if (own := _orm_temporal.own_lookup(name, lookup)) is not None:
        return own is expected
    return (
        type(output) is cls
        and _FILTER_CHECKS[cls].unchanged()
        and _FIELD_OVERRIDES.isdisjoint(vars(output))
        and _registered(output, lookup) is expected
    )


# Keep exact class identities only. Model and field state are always read live.
_MODEL_GUARD = _core._OrmModelGuard(
    ModelBase,
    Options,
    object.__getattribute__,
    _FIELD_GUARD,
    tuple(cls for cls in (*_KINDS, *_RELATIONS) if cls is models.AutoField or type(cls) is type),
    tuple(_RELATIONS.items()),
)
_options = _MODEL_GUARD.options
_target = _MODEL_GUARD.target
_same_target = _MODEL_GUARD.same_target


def _standard_json(field):
    data = object.__getattribute__(field, "__dict__")
    return type(data) is dict and data.get("decoder") is None and data.get("encoder") is None


def _native_fields(fields):
    """Exclude scalar columns that require application code. Reject unknown layouts in _schema()."""
    included = []
    for field in fields:
        cls = type(field)
        if cls is models.JSONField:
            if not _standard_json(field):
                continue
        elif type(cls) is type and cls not in _KINDS and cls not in _RELATIONS and custom_scalar(field, cls, _KINDS):
            continue
        included.append(field)
    return tuple(included)


@lru_cache(maxsize=128)
def _class_guards(bases, *, root=False, writes=False):
    # These guards contain Django's class dictionaries and our expected
    # hooks only. Share them across models, checking live values on every use.
    common = _COMMON if root else ()
    checks = (*common, *(_FIELD_CLASSES[base] for base in bases))
    return (
        _core._OrmGuard(checks, replacement=_orm_nested.REPLACEMENT),
        _core._OrmGuard(tuple(_WRITE_CLASSES[base] for base in bases)) if writes else None,
    )


class Schema:
    """Share only the empty plan and column metadata across requests."""

    __slots__ = (
        "_bases",
        "_checks",
        "_decimal",
        "_fields",
        "_graph_guard",
        "_indirect",
        "_model",
        "_ordering",
        "_pk",
        "_table",
        "_targets",
        "conversions",
        "names",
        "plan",
        "write_checks",
        "write_fields",
    )

    def __init__(self, model, opts, fields, targets, ordering, plan, indirect=()):
        self._model = model
        self._table = opts["db_table"]
        self._pk = opts["pk"]
        self._ordering = ordering
        self._fields = tuple(fields)
        self._targets = targets
        self._indirect = indirect
        # An empty tuple disallows implicit all-column projections on a partial schema.
        self.names = tuple(column[1] for _, _, column, _ in fields) if len(fields) == len(opts["local_fields"]) else ()
        self.conversions = {col[1]: field for field, cls, col, _ in fields if cls is models.JSONField} or None
        self.plan = plan
        classes = {cls for _, cls, _, _ in fields}
        classes.update(cls for _, _, cls in targets.values())
        classes.update(cls for _, _, cls in indirect)
        # A field class can share several base classes with another column.
        self._bases = frozenset(base for cls in classes for base in cls.__mro__[:-1])
        self._graph_guard = None
        self._decimal = models.DecimalField in classes
        hooks, self.write_checks = _class_guards(self._bases, root=True, writes=classes <= WRITE_FIELDS)
        self._checks = self._guard(hooks)

        # Recheck Django's live field map against these columns for assignments and F() inputs.
        self.write_fields = (
            {name: field for field, _, column, _ in fields for name in column[:2]}
            if self.write_checks is not None
            else None
        )

    def _guard(self, hooks):
        return _core._OrmSchemaGuard(
            self._model,
            (self._table, self._pk, self._ordering),
            self._fields,
            hooks,
            _MODEL_GUARD,
            tuple(
                (
                    _FILTER_CHECKS[cls],
                    _REGISTRIES[cls],
                    allowed is _RELATED or cls in _TEMPORAL or cls is models.DecimalField,
                )
                for _, cls, _, allowed in self._fields
            ),
            _LOOKUP_CLASSES,
        )

    def graph_guard(self, covered):
        """Partition the class checks at graph construction, never their results."""
        if not covered:
            # The root checks all compiler hooks as for a standalone SELECT.
            covered.update(self._bases)
            return self._checks
        classes = self._bases - covered
        covered.update(classes)
        # Different paths often join the same table. Keep one immutable
        # guard with this schema and reuse it only for the same class set.
        previous = self._graph_guard
        if previous is not None and previous[0] == classes:
            return previous[1]
        hooks, _ = _class_guards(classes)
        guard = self._guard(hooks)
        self._graph_guard = classes, guard
        return guard

    def resolves_fields(self) -> bool:
        """Check the current name bindings when adding a step, before any deferred SQL."""
        opts = vars(self._model).get("_meta")
        return (
            ordinary_options(opts) and (data := vars(opts)).get("pk") is self._pk and self._checks.resolves_fields(data)
        )

    def can_filter(self, lookups: tuple[tuple[int, str], ...]) -> bool:
        """Check only the fields touched by this filter before deferring it."""
        valid = self._checks.can_filter(lookups)
        return self._extra_lookups(lookups, True) if valid is None else valid

    def changed_lookups(self, lookups):
        """Return the lookup classes that a newer registration would replace."""
        changed = {}
        for pos, (index, name) in enumerate(lookups):
            field, cls, _, allowed = self._fields[index]
            if (
                type(field) is not cls
                or not _FILTER_CHECKS[cls].unchanged()
                or _registered(field, name) is not allowed[name]
                or (name in _orm_temporal.TRANSFORMS and not _transform_lookup(lookups, pos))
            ):
                changed[field] = allowed
        return changed

    def _extra_lookups(self, lookups, filtering) -> bool:
        """Keep time zone, decimal and foreign key checks with Django."""
        last = None
        for pos, key in enumerate(lookups):
            if key == last:
                continue
            last = key
            index, name = key
            field, _, column, allowed = self._fields[index]
            if name in _orm_temporal.TRANSFORMS:
                if column[3] == "datetime" and not settings.USE_TZ:
                    return False
                if not _transform_lookup(lookups, pos):
                    return False
            if column[3] == "decimal" and not _standard_decimal():
                return False
            if column[3] == "naive_datetime" and settings.USE_TZ:
                # A queryset can outlive override_settings(). Django must warn
                # and interpret naive values in the current default time zone.
                return False
            if allowed is _RELATED:
                # Django resolves a path through related fields before looking for
                # a lookup. Even link_id__exact can require a join.
                _, target, cls = self._targets[index]
                if filtering and (not _FILTER_CHECKS[cls].unchanged() or not _same_target(field, target, cls)):
                    return False
                opts = target.model._meta
                if name in opts._forward_fields_map or name in opts.fields_map:
                    return False
        return True

    def accepts(self, lookups: tuple[tuple[int, str], ...], guard=None) -> bool:
        checks = self._checks if guard is None else guard
        valid = checks.accepts(lookups, None if self.names else _native_fields)
        if valid is False:
            return False
        if self.conversions and not all(_standard_json(field) for field in self.conversions.values()):
            return False
        for field, target, cls in self._targets.values():
            if not _same_target(field, target, cls):
                return False
        # A prebuilt filter has no lookups here, but it can have a Decimal.
        if self._decimal and not lookups and not _standard_decimal():
            return False
        return self._extra_lookups(lookups, False) if valid is None else valid


@lru_cache(maxsize=128)
def _schema(model, use_tz: bool, for_join=False) -> Schema | None:
    opts = _options(model)
    if opts is None or any(type(key) is not str for key in opts["ordering"]):
        return None
    columns = []
    targets = {}
    indirect = []
    pk = None
    for i, field in enumerate(_native_fields(opts["local_fields"])):
        cls = type(field)
        if cls is not models.AutoField and type(cls) is not type:
            return None
        if cls in _RELATIONS:
            resolved = _target(field)
            if resolved is None:
                return None
            target = resolved[0]
            if (
                type(target) is models.JSONField
                or type(target) is not models.AutoField
                and type(type(target)) is not type
            ):
                return None
            targets[i] = (field, target, type(target))
            kind = _KINDS.get(type(target))
            allowed = _RELATED
            # A one-to-one primary key may itself be the target of a join.
            # Read its scalar value but leave nested key coercion to Django.
            if for_join and type(target) in _RELATIONS:
                leaf = _target(target)
                if (
                    leaf is None
                    or type(leaf[0]) is models.JSONField
                    or type(leaf[0]) is not models.AutoField
                    and type(type(leaf[0])) is not type
                ):
                    return None
                indirect.append((target, leaf[0], type(leaf[0])))
                kind = _KINDS.get(type(leaf[0]))
                allowed = {}
        elif cls is models.JSONField:
            if field is opts["pk"]:
                return None
            kind = _KINDS[cls]
            allowed = _JSON
        else:
            kind = _KINDS.get(cls)
            allowed = (
                _INTEGER if kind is not None and issubclass(cls, models.IntegerField) else _TEMPORAL.get(cls, _PLAIN)
            )
        if kind == "datetime" and not use_tz:
            kind = "naive_datetime"
        if kind is None:
            return None
        # The first request can arrive after an application has replaced
        # __getattribute__. Check the class before using normal access.
        data = object.__getattribute__(field, "__dict__")
        if (
            type(data) is not dict
            or type(name := data.get("name")) is not str
            or type(attname := data.get("attname")) is not str
            or type(column := data.get("column")) is not str
            or type(nullable := data.get("null")) is not bool
            or data.get("concrete") is not True
            or data.get("model") is not model
        ):
            return None
        if field is opts["pk"]:
            pk = i
        columns.append((field, cls, (name, attname, column, kind, nullable), allowed))
    if pk is None:
        return None
    ordering = tuple(opts["ordering"])
    try:
        plan = _core._orm_query(
            opts["db_table"],
            tuple(column for _, _, column, _ in columns),
            pk,
            () if for_join else ordering,
            django.VERSION[:2],
        )
    except UnicodeEncodeError:
        # A lone surrogate cannot cross the Rust boundary. Let Django report
        # the driver's error at execution time.
        return None
    return None if plan is None else Schema(model, opts, columns, targets, ordering, plan, tuple(indirect))


def schema_for(model: type) -> Schema | None:
    # Never hash an application metaclass.
    return _schema(model, bool(settings.USE_TZ)) if type(model) is ModelBase else None


def clear() -> None:
    _schema.cache_clear()
    _class_guards.cache_clear()
