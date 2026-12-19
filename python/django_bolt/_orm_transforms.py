"""Validate transforms Django resolves late in ORDER BY and DISTINCT ON paths."""

from __future__ import annotations

from functools import lru_cache
from types import FunctionType, GetSetDescriptorType, NoneType

from django.db import models
from django.db.models import aggregates, expressions, functions
from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.db.models.sql.query import Query
from django.utils import deconstruct
from django.utils.functional import cached_property

from . import _core, _orm_nested
from ._orm_hooks import check_cached, constants, django_hooks, original, stock

_FUNCTIONS = frozenset(
    cls
    for cls in vars(functions).values()
    if type(cls) is type
    and issubclass(cls, expressions.Func)
    and cls.__module__.startswith("django.db.models.functions.")
)
_TRANSFORMS = frozenset(
    cls for cls in _FUNCTIONS if issubclass(cls, models.Transform) and type(vars(cls).get("lookup_name")) is str
)
_METHODS = (
    "__getattribute__",
    "__getattr__",
    "__bool__",
    "__len__",
    "__setattr__",
    "__copy__",
    "__getstate__",
    "__setstate__",
    "__init__",
    "_parse_expressions",
    "resolve_expression",
    "prefix_references",
    "reverse_ordering",
    "asc",
    "desc",
    "copy",
    "_resolve_output_field",
    "get_source_fields",
    "get_source_expressions",
    "set_source_expressions",
    "get_group_by_cols",
    "get_bilateral_transforms",
    "get_tzname",
    "get_lookup",
    "get_transform",
    "_get_lookup",
    "get_lookups",
    "get_instance_lookups",
    "get_class_lookups",
    "merge_dicts",
    "as_sql",
    "as_postgresql",
    "select_format",
)
_CONSTANTS = frozenset({"lookup_name", "function", "template", "arg_joiner", "arity", "kind", "bilateral"})
_ATTRIBUTES = _CONSTANTS | {
    "__new__",
    "lhs",
    "output_field",
    "_output_field_or_none",
    "source_expressions",
    "source_expression",
    "cases",
    "default",
    "result",
    "value",
    "query",
}
_COLUMNS = _core._OrmGuard(tuple(django_hooks((expressions.Col,), ("get_lookup", "get_transform")).values()))


def _guard(cls):
    checks = list(django_hooks((cls,), _METHODS).values())
    for base in cls.__mro__[:-1]:
        attrs = vars(base)
        expected = {name: attrs[name] for name in _CONSTANTS.intersection(attrs)}
        if any(type(value) not in (str, int, bool, NoneType) for value in expected.values()):
            return None
        if "__new__" in attrs:
            constructor = attrs.get("__new__")
            if (
                type(constructor) is not staticmethod
                or type(constructor.__func__) is not FunctionType
                or constructor.__func__.__globals__ is not vars(deconstruct)
            ):
                return None
            expected["__new__"] = constructor
        if base is models.Transform:
            expected["lhs"] = original(base, "lhs", property)
        if base is Query:
            expected["output_field"] = original(base, "output_field", property)
            expected["annotation_select"] = original(base, "annotation_select", property)
        elif base is expressions.BaseExpression:
            output = attrs.get("output_field")
            if type(output) is not cached_property or not stock("output_field", output.func):
                return None
            checks.append(constants(vars(output), func=output.func))
            expected["output_field"] = output
            expected["_output_field_or_none"] = original(base, "_output_field_or_none", property)
        elif "output_field" in attrs:
            output = attrs["output_field"]
            if type(output) not in (
                models.BooleanField,
                models.IntegerField,
                models.FloatField,
                models.CharField,
                models.TextField,
                models.TimeField,
                models.DateField,
                models.DateTimeField,
                models.UUIDField,
                models.JSONField,
            ):
                return None
            expected["output_field"] = output
        checks.append(constants(attrs, _ATTRIBUTES - expected.keys(), **expected))
    # Use the same exact Query.as_sql replacement as the SQL eligibility
    # walk. Installing Bolt's worker bridge must not hide a subquery's field.
    return _core._OrmGuard(tuple(checks), replacement=_orm_nested.REPLACEMENT if cls is Query else None)


_SOURCES = _FUNCTIONS | {aggregates.Min, aggregates.Max, aggregates.Sum, aggregates.Avg}
_ANNOTATIONS = _SOURCES | {
    Query,
    expressions.Subquery,
    expressions.Exists,
    expressions.Col,
    expressions.Window,
    expressions.Case,
    expressions.When,
    expressions.CombinedExpression,
    expressions.ExpressionWrapper,
    expressions.Value,
    aggregates.Count,
}
_GUARDS = {cls: _guard(cls) for cls in _ANNOTATIONS | {KeyTransform, KeyTextTransform}}
_optional_guard = lru_cache(maxsize=1)(_guard)


def json_transform():
    guard = _GUARDS[KeyTransform]
    return guard is not None and guard.unchanged()


def class_lookup(cls, name):
    # A transform's own registry takes precedence over its output field.
    lookup = None
    for base in cls.__mro__:
        table = vars(base).get("class_lookups", {})
        if type(table) is not dict or any(type(key) is not str for key in table):
            return False
        if lookup is None and name in table:
            lookup = table[name]
            if type(lookup) is not type:
                return False
    merged = cls.get_class_lookups()
    if type(merged) is not dict or any(type(key) is not str for key in merged):
        return False
    return lookup if merged.get(name) is lookup else False


def registered(field, name, expected):
    """Check instance overrides and the live and cached class registries."""
    if type(field) is type:
        return class_lookup(field, name) is expected
    data = vars(field)
    for registry in ("instance_lookups", "class_lookups"):
        if registry not in data:
            continue
        table = data[registry]
        if type(table) is not dict or any(type(key) is not str for key in table):
            return False
        if name in table and (expected is None or table[name] is not expected):
            return False
    return class_lookup(type(field), name) is expected


_INHERIT = object()
DEFERRED = object()


def _output_type(cls):
    """Distinguish fixed fields from a first-argument field or a calculated type."""
    for base in cls.__mro__:
        if base is expressions.BaseExpression:
            return _INHERIT
        if "output_field" in vars(base):
            return vars(base)["output_field"]
        if "_resolve_output_field" in vars(base):
            return None
    return None


def ordering(field, path, *, relation=None, missing=False):
    """Validate both a registration and the field whose lookups it uses."""
    from . import _orm_contrib, _orm_schema  # noqa: PLC0415 - imports eligibility's field guards
    from ._orm_eligibility import _field, _registered  # noqa: PLC0415

    if not _COLUMNS.unchanged():
        return False
    # A trimmed join calls get_col() on the originating ForeignKey with
    # the target column as its output field. Both must retain stock hooks.
    if relation is not None and not _orm_schema._FILTER_CHECKS[type(relation)].unchanged():
        return False
    for index, name in enumerate(path):
        kind = type(field)
        if type(kind) is not type and kind is not models.AutoField:
            return False
        if kind not in _orm_schema._KINDS or kind is models.JSONField:
            return False
        if not _orm_schema._FILTER_CHECKS[kind].unchanged() or not _field(field):
            return False
        col = vars(field).get("cached_col")
        if col is not None and (type(col) is not expressions.Col or vars(col).get("output_field") is not field):
            return False
        cls = _registered(field, name)
        if cls is False or cls is not _orm_schema._registered(field, name):
            return False
        if cls is None and missing and len(path) == 1:
            # The related field does not exist. Django suggests alternatives
            # from this registry when raising the original FieldError.
            for source in (vars(field), *_orm_schema._REGISTRIES[kind]):
                for key in ("instance_lookups", "class_lookups"):
                    if key in source:
                        table = source[key]
                        if type(table) is not dict or any(type(item) is not str for item in table):
                            return False
            merged = kind.get_class_lookups()
            return type(merged) is dict and all(type(item) is str for item in merged)
        if type(cls) is not type:
            return False
        if cls in _TRANSFORMS:
            if (guard := _GUARDS[cls]) is None or not guard.unchanged():
                return False
        # Importing contrib.postgres can register lookups. Inspect the
        # actual registered class only once Django has loaded it.
        elif not (name == "unaccent" and _orm_contrib.unaccent_chain([cls]) and check_cached(_optional_guard, cls)):
            return False
        if index + 1 < len(path):
            if class_lookup(cls, path[index + 1]) is not None:
                return False
            output = _output_type(cls)
            if output is not _INHERIT:
                field = output
    return True


def transformed_lookup(field, path, suffix="exact"):
    """Identify the explicit or implicit lookup after a CASE transform."""
    from . import _orm_resolved_json, _orm_schema  # noqa: PLC0415
    from ._orm_eligibility import _field, _registered  # noqa: PLC0415

    if type(field) is models.JSONField:
        if (
            not _orm_resolved_json.ordering(field, path)
            or not _orm_schema._FILTER_CHECKS[models.JSONField].unchanged()
            or any(_orm_schema._registered(field, name) is not None for name in path)
        ):
            return None
        transform = KeyTransform
    else:
        if not ordering(field, path):
            return None
        # Follow the already checked path to the final transform. Its own
        # lookup can take precedence over the output field's registration.
        for name in path[:-1]:
            output = _output_type(_registered(field, name))
            if output is not _INHERIT:
                field = output
        transform = _registered(field, path[-1])
    if (lookup := class_lookup(transform, suffix)) is not None:
        return lookup
    output = _output_type(transform)
    if output is not _INHERIT:
        field = output
    guard = _orm_schema._FILTER_CHECKS.get(type(field))
    if guard is None or not guard.unchanged() or not _field(field):
        return None
    lookup = _registered(field, suffix)
    if _orm_schema._registered(field, suffix) is not lookup:
        return None
    if suffix != "exact" and (
        (type(field) is models.JSONField and lookup is None)
        or (type(lookup) is type and issubclass(lookup, models.Transform))
    ):
        # No lookup was found. Django tries one final transform and exact.
        return transformed_lookup(field, (suffix,))
    return lookup


_EXPRESSION_FIELD = original(expressions.BaseExpression, "field", property)


def _selected_transform(value):
    # Query.output_field reads select.target or select.field. A normal
    # transform has no target and inherits BaseExpression.field, an alias
    # for output_field. The next walk step validates the transform itself.
    cls = type(value)
    if (
        type(cls) is not type
        or not issubclass(cls, models.Transform)
        or vars(expressions.BaseExpression).get("field") is not _EXPRESSION_FIELD
    ):
        return False
    for base in cls.__mro__[:-1]:
        attrs = vars(base)
        if (
            "target" in attrs
            or ("field" in attrs and attrs["field"] is not _EXPRESSION_FIELD)
            or ("__dict__" in attrs and type(attrs["__dict__"]) is not GetSetDescriptorType)
        ):
            return False
    data = object.__getattribute__(value, "__dict__")
    return type(data) is dict and "target" not in data and "field" not in data


def _query_source(data, *, postgres):
    """Read the single selected column or annotation of a scalar subquery."""
    selected = data.get("select", ())
    if type(selected) is not tuple:
        return None
    if len(selected) == 1 and (type(selected[0]) is expressions.Col or (postgres and _selected_transform(selected[0]))):
        return selected[0]
    annotations = data.get("annotations")
    if selected or type(annotations) is not dict:
        return None
    mask = data.get("annotation_select_mask")
    if mask is None:
        mask = annotations
    elif type(mask) is not set:
        return None
    if len(mask) != 1 or type(name := next(iter(mask))) is not str or name not in annotations:
        return None
    value = annotations[name]
    cache = data.get("_annotation_select_cache")
    if cache is not None and (type(cache) is not dict or len(cache) != 1 or cache.get(name) is not value):
        return None
    return value


def inferred_array_element(expr):
    """A stock arithmetic expression can defer its element type until SELECT."""
    if type(expr) is not expressions.CombinedExpression:
        return False
    guard = _GUARDS[expressions.CombinedExpression]
    if guard is None or not guard.unchanged():
        return False
    data = vars(expr)
    return type(data) is dict and "output_field" not in data and data.keys().isdisjoint(_METHODS)


def _untyped_null(expr):
    """Django skips an untyped NULL when choosing a result field."""
    for cls in (expressions.When, expressions.Value):
        if type(expr) is not cls:
            continue
        guard = _GUARDS[cls]
        if guard is None or not guard.unchanged():
            return False
        data = vars(expr)
        if type(data) is not dict or "output_field" in data or not data.keys().isdisjoint(_METHODS):
            return False
        if cls is expressions.Value:
            return "value" in data and data["value"] is None
        expr = data.get("result")
    return False


def annotation_field(expr, name, *, allow_trimmed_column=False, postgres=False):
    """Trace only the output types Django derives from a known source column."""
    visited = set()
    while id(expr) not in visited:
        cls = type(expr)
        if type(cls) is not type:
            return None
        if postgres and cls not in _GUARDS:
            from . import _orm_contrib  # noqa: PLC0415 - contrib also needs core transform guards

            return _orm_contrib.transform_field(expr, None if visited else name)
        if (guard := _GUARDS.get(cls)) is None or not guard.unchanged():
            return None
        data = vars(expr)
        if type(data) is not dict or not data.keys().isdisjoint(_METHODS):
            return None
        # A CASE predicate validates the transform's own lookup separately.
        if (
            not visited
            and issubclass(cls, models.Transform)
            and ("instance_lookups" in data or (name is not None and class_lookup(cls, name) is not None))
        ):
            return None
        visited.add(id(expr))
        if cls is Query:
            expr = _query_source(data, postgres=postgres)
            continue
        # Array elements and generated key lookups use the resolved output
        # field even when a trimmed join leaves a foreign key in Col.target.
        if cls is expressions.Col and not allow_trimmed_column and data.get("output_field") is not data.get("target"):
            return None
        if "output_field" in data:
            return data["output_field"]
        if cls is expressions.Window:
            expr = data.get("source_expression")
        elif cls is expressions.Subquery:
            expr = data.get("query")
        elif postgres and cls is expressions.Case:
            # Only skip a provably untyped NULL. An explicit field on a
            # null value may have its own lookup registrations.
            cases = data.get("cases")
            if type(cases) is not list or any(type(case) is not expressions.When for case in cases):
                return None
            expr = next((case for case in cases if not _untyped_null(case)), data.get("default"))
        elif postgres and cls is expressions.When:
            expr = data.get("result")
        elif cls in _SOURCES or (postgres and cls is KeyTransform):
            # Default expressions take the first source field. Never infer
            # a numeric conversion or call a custom field resolver here.
            # LAG and LEAD take the field of the first argument regardless
            # of the offset and default arguments.
            output = _INHERIT if cls in (functions.Lag, functions.Lead) else _output_type(cls)
            if output is not _INHERIT:
                if output is None and name is None:
                    return DEFERRED
                return output
            sources = data.get("source_expressions")
            if type(sources) is not list or not sources:
                return None
            if postgres and cls is functions.Coalesce:
                expr = next((source for source in sources if not _untyped_null(source)), None)
            else:
                expr = sources[0]
        else:
            if name is None and cls in (expressions.Value, expressions.Case, expressions.CombinedExpression):
                # Only the Django worker may request lazy type inference.
                return DEFERRED
            return vars(cls).get("output_field")
    return None
