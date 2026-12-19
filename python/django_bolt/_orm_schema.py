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
from ._orm_hooks import class_hooks, custom_scalar, django_hooks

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
    models.TextField: "text",
    models.SlugField: "text",
    models.EmailField: "text",
    models.URLField: "text",
    models.FilePathField: "text",
    models.ImageField: "text",
    models.FileField: "text",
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
_COMMON = (
    *_orm_postgres.SELECT_COMPILERS,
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
            "get_converters",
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
)


def _lookup_guard(name, cls, methods=_LOOKUP_METHODS):
    pattern = issubclass(cls, lookups.PatternLookup)
    defaults = {
        "lookup_name": name,
        "can_use_none_as_rhs": False,
        "prepare_rhs": not pattern and name not in ("iexact", "isnull"),
    }
    if issubclass(cls, lookups.FieldGetDbPrepValueMixin):
        defaults["get_db_prep_lookup_value_is_iterable"] = name in ("in", "range")
    if name in ("in", "range"):
        methods += ("batch_process_rhs", "resolve_expression_parameter")
    if pattern:
        defaults["param_pattern"] = {"startswith": "%s%%", "endswith": "%%%s"}.get(name.removeprefix("i"), "%%%s%%")
        if django.VERSION >= (6, 1):
            methods += ("is_simple_lookup",)
    checks = class_hooks(cls, methods, **defaults)
    return None if checks is None else _core._OrmGuard(checks)


_LOOKUP_CLASSES = {
    cls: _lookup_guard(name, cls) for name, cls in {*_PLAIN.items(), *_INTEGER.items(), *_RELATED.items()}
}
_LOOKUP_CLASSES.update(_orm_temporal.GUARDS)

# The private terminal checks an already-resolved lookup. Combine its SQL
# and binding hooks to inspect each class dictionary only once.
_COMPARISON_METHODS = tuple(_SQL_HOOKS.union(_LOOKUP_METHODS))
TERMINAL_COMPARISONS = {
    cls: (name, _lookup_guard(name, cls, _COMPARISON_METHODS))
    for mapping in (_INTEGER, _PLAIN, _RELATED)
    for name, cls in mapping.items()
    if name in ("exact", "lt", "lte", "gt", "gte")
}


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
    return (
        guard is not None
        and guard.unchanged()
        and _orm_temporal.delegates(name, lookup)
        and type(output) is cls
        and _FILTER_CHECKS[cls].unchanged()
        and _FIELD_OVERRIDES.isdisjoint(vars(output))
        and _registered(output, lookup) is expected
    )


def _options(model):
    if type(model) is not ModelBase or type(opts := vars(model).get("_meta")) is not Options:
        return None
    data = object.__getattribute__(opts, "__dict__")
    if (
        type(data) is not dict
        or data.get("model") is not model
        or data["abstract"] is not False
        or type(data["parents"]) is not dict
        or data["parents"]
        or data["proxy"] is not False
        or type(data["private_fields"]) is not list
        or data["private_fields"]
        or data["order_with_respect_to"] is not None
        or type(data["db_table"]) is not str
        or type(data["local_fields"]) is not list
        or (type(data["ordering"]) is not tuple and type(data["ordering"]) is not list)
    ):
        return None
    return data


def _target(field):
    """Read a scalar foreign key without resolving descriptors or following joins."""
    data = object.__getattribute__(field, "__dict__")
    if type(data) is not dict:
        return None
    rel = data.get("remote_field")
    names = data.get("to_fields")
    if type(rel) is not _RELATIONS[type(field)] or (type(names) is not list and type(names) is not tuple):
        return None
    names = tuple(names)
    if len(names) != 1:
        return None
    attrs = object.__getattribute__(rel, "__dict__")
    if type(attrs) is not dict:
        return None
    opts = _options(attrs.get("model"))
    if opts is None:
        return None
    if names[0] is None:
        return opts["pk"], opts
    if type(names[0]) is str:
        for candidate in opts["local_fields"]:
            if type(candidate) is not models.AutoField and type(type(candidate)) is not type:
                return None
            if type(candidate) not in _KINDS and type(candidate) not in _RELATIONS:
                return None
            attrs = object.__getattribute__(candidate, "__dict__")
            if type(attrs) is not dict:
                return None
            name = attrs.get("name")
            if type(name) is str and name == names[0]:
                return candidate, opts
    return None


def _same_target(field, target, cls) -> bool:
    resolved = _target(field)
    if resolved is None or resolved[0] is not target:
        return False
    opts = resolved[1]
    return _ordinary(target, cls, opts["db_table"], opts["model"])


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


class Schema:
    """Share only the empty plan and column metadata across requests."""

    __slots__ = (
        "_checks",
        "_fields",
        "_indirect",
        "_model",
        "_ordering",
        "_positions",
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
        self._positions = {id(field): index for index, (field, _, _, _) in enumerate(fields)}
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
        bases = {base for cls in classes for base in cls.__mro__[:-1]}
        self._checks = _core._OrmSchemaGuard(
            model,
            self._table,
            self._fields,
            _core._OrmGuard((*_COMMON, *(_FIELD_CLASSES[base] for base in bases)), replacement=_orm_nested.REPLACEMENT),
            _FIELD_GUARD,
            tuple(
                (
                    _FILTER_CHECKS[cls],
                    _REGISTRIES[cls],
                    allowed is _RELATED or cls in _TEMPORAL or cls is models.DecimalField,
                )
                for _, cls, _, allowed in fields
            ),
            _LOOKUP_CLASSES,
        )
        self.write_checks = (
            _core._OrmGuard(tuple(_WRITE_CLASSES[base] for base in bases)) if classes <= WRITE_FIELDS else None
        )

        # Recheck Django's live field map against these columns for assignments and F() inputs.
        self.write_fields = (
            {name: field for field, _, column, _ in fields for name in column[:2]}
            if self.write_checks is not None
            else None
        )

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
            if column[3] == "decimal" and (
                vars(models.fields).get("decimal") is not decimal or vars(decimal).get("Decimal") is not _DECIMAL
            ):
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

    def accepts(self, lookups: tuple[tuple[int, str], ...]) -> bool:
        opts = _options(self._model)
        if (
            opts is None
            or opts["db_table"] is not self._table
            or opts["pk"] is not self._pk
            # Another thread can resize a list between len() and indexing.
            or len(order := tuple(opts["ordering"])) != len(self._ordering)
        ):
            return False
        fields = tuple(opts["local_fields"])
        if not self.names:
            fields = _native_fields(fields)
        for i, key in enumerate(self._ordering):
            if order[i] is not key:
                return False
        valid = self._checks.accepts(fields, lookups)
        if valid is False:
            return False
        if self.conversions and not all(_standard_json(field) for field in self.conversions.values()):
            return False
        for field, target, cls in self._targets.values():
            if not _same_target(field, target, cls):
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
