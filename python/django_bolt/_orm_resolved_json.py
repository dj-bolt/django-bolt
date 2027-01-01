"""Django JSON expressions supported by PostgreSQL's resolved renderer."""

from __future__ import annotations

import warnings
from functools import lru_cache

import django
from django.db.models import expressions, functions
from django.db.models.fields import json
from django.utils import deprecation
from django.utils.functional import cached_property

from . import _core, _orm_transforms
from ._orm_hooks import check_cached, class_hooks, constants, django_hooks

LOOKUPS = {
    "contains": (json.DataContains,),
    "contained_by": (json.ContainedBy,),
    "has_key": (json.HasKey,),
    "has_keys": (json.HasKeys,),
    "has_any_keys": (json.HasAnyKeys,),
    "exact": (json.JSONExact, json.KeyTransformExact),
    "iexact": (json.KeyTransformIExact,),
    "isnull": (json.KeyTransformIsNull,),
    "in": (json.KeyTransformIn,),
    "icontains": (json.JSONIContains, json.KeyTransformIContains),
    "startswith": (json.KeyTransformStartsWith,),
    "istartswith": (json.KeyTransformIStartsWith,),
    "endswith": (json.KeyTransformEndsWith,),
    "iendswith": (json.KeyTransformIEndsWith,),
    "regex": (json.KeyTransformRegex,),
    "iregex": (json.KeyTransformIRegex,),
    "lt": (json.KeyTransformLt,),
    "lte": (json.KeyTransformLte,),
    "gt": (json.KeyTransformGt,),
    "gte": (json.KeyTransformGte,),
}
if django.VERSION >= (6, 1):
    LOOKUPS["in"] += (json.JSONIn,)
OPERATORS = {
    json.DataContains: "@>",
    json.ContainedBy: "<@",
    json.HasKey: "?",
    json.HasKeys: "?&",
    json.HasAnyKeys: "?|",
}
JSON_LOOKUPS = tuple(cls for group in LOOKUPS.values() for cls in group)
_KEYS = (json.KeyTransform, json.KeyTextTransform)
NODES = (*JSON_LOOKUPS, *_KEYS)

_METHODS = (
    "__getattribute__",
    "encoder",
    "decoder",
    "get_col",
    "cached_col",
    "select_format",
    "get_db_converters",
    "from_db_value",
    "get_prep_value",
    "get_db_prep_value",
    "get_db_prep_save",
    "get_internal_type",
    "get_transform",
    "get_lookup",
    "_get_lookup",
    "get_lookups",
    "get_class_lookups",
    "get_instance_lookups",
    "merge_dicts",
)
_FIELD = _core._OrmGuard(tuple(django_hooks((json.JSONField,), _METHODS).values()))
ordinary_field = _FIELD.unchanged
_KEY_METHODS = (
    "__init__",
    "__getattribute__",
    "as_sql",
    "as_postgresql",
    "preprocess_lhs",
    "resolve_expression",
    "get_source_expressions",
    "get_transform",
    "_resolve_output_field",
    "get_lookup",
    "_get_lookup",
    "get_lookups",
    "get_class_lookups",
    "get_instance_lookups",
    "merge_dicts",
)
_EXACT = _core._OrmGuard(
    tuple(
        django_hooks(
            (json.KeyTransformExact,),
            ("__init__", "process_lhs", "process_rhs", "get_db_prep_lookup", "get_rhs_op", "as_sql", "as_postgresql"),
        ).values()
    )
)
_KEY_OVERRIDES = frozenset((*_KEY_METHODS, "postgres_operator", "postgres_nested_operator", "lhs"))


def _key_guard(cls, suffix):
    checks = class_hooks(cls, _KEY_METHODS, postgres_operator="->" + suffix, postgres_nested_operator="#>" + suffix)
    return None if checks is None else _core._OrmGuard(checks)


_KEY = _key_guard(json.KeyTransform, "")
_TEXT = _key_guard(json.KeyTextTransform, ">")
_FACTORY = _core._OrmGuard(
    (
        constants(vars(json), KeyTransformFactory=json.KeyTransformFactory, KeyTransform=json.KeyTransform),
        *django_hooks(
            (json.KeyTransformFactory,), ("__new__", "__init__", "__call__", "__setattr__", "__getattribute__")
        ).values(),
    )
)

_ANNOTATIONS = frozenset(
    (
        functions.JSONObject,
        functions.JSONArray,
        functions.Cast,
        expressions.Value,
        expressions.Col,
        expressions.ExpressionWrapper,
        expressions.Case,
        expressions.Subquery,
    )
)
_ANNOTATION = _core._OrmGuard(tuple(django_hooks(_ANNOTATIONS, ("__getattribute__", "get_transform")).values()))


def annotation_field(expression):
    """Read an existing JSON output field without resolving an application descriptor."""
    cls = type(expression)
    if type(cls) is not type or cls not in _ANNOTATIONS or not _ANNOTATION.unchanged():
        return None
    data = vars(expression)
    if type(data) is not dict or "get_transform" in data:
        return None
    for base in cls.__mro__:
        if "output_field" not in (namespace := vars(base)):
            continue
        default = namespace["output_field"]
        if base is expressions.BaseExpression and type(default) is cached_property:
            # A cached_property yields to an instance entry. Do not infer a
            # missing output field during eligibility checks.
            default = None
        elif type(default) is not json.JSONField:
            return None
        field = data.get("output_field", default)
        return field if type(field) is json.JSONField else None
    return None


def ordering(field, path):
    """Validate late resolution of a string ordering path, including the transform registry."""
    if (
        not _FIELD.unchanged()
        or not _FACTORY.unchanged()
        or _KEY is None
        or not _KEY.unchanged()
        or not _orm_transforms.json_transform()
    ):
        return False
    # JSONField.get_transform() uses KeyTransformFactory only when no
    # application transform has been registered for that particular key.
    # A nested key consults the preceding transform's registry first.
    return all(_orm_transforms.registered(field, name, None) for name in path) and all(
        _orm_transforms.registered(json.KeyTransform, name, None) for name in path[1:]
    )


def json_path(node):
    """Read the chain from its source expressions, without invoking a compiler."""
    names = []
    # Brent's cycle check only needs one reference. The list of key names
    # remains the only container allocated while walking a JSON path.
    checkpoint = node
    next_checkpoint = 1
    while type(node) in _KEYS:
        guard = _TEXT if type(node) is json.KeyTextTransform else _KEY
        data = vars(node)
        if (
            guard is None
            or not guard.unchanged()
            or not _KEY_OVERRIDES.isdisjoint(data)
            or type(key := data.get("key_name")) is not str
            or type(sources := data.get("source_expressions")) is not list
            or len(sources) != 1
            or data.get("extra")
        ):
            return None
        names.append(key)
        node = sources[0]
        if node is checkpoint:
            return None
        if len(names) == next_checkpoint:
            checkpoint = node
            next_checkpoint *= 2
    names.reverse()
    return node, names


@lru_cache(maxsize=1)
def _backend(features):
    checks = class_hooks(features, (), has_native_json_field=True)
    if checks is None:
        return None
    return _core._OrmGuard(checks)


def json_guard(node, connection):
    """Preserve custom JSON adapters and Django 6.1's delegated exact lookup."""
    if (
        not check_cached(_backend, type(connection.features))
        or not _FIELD.unchanged()
        or "has_native_json_field" in vars(connection.features)
    ):
        return False
    if type(node) is json.KeyTransformIExact and node.rhs is None:
        # Django creates a fresh KeyTransform and resolves its exact lookup.
        if django.VERSION < (6, 1) or _KEY is None or not _KEY.unchanged() or not _EXACT.unchanged():
            return False
        registry = vars(json.KeyTransform).get("class_lookups")
        return type(registry) is dict and registry.get("exact") is json.KeyTransformExact
    if type(node) is getattr(expressions, "JSONNull", None):
        return (
            "as_sql" not in vars(node)
            and "as_postgresql" not in vars(node)
            and type(node.output_field) is json.JSONField
        )
    return True


def warn_json_none():
    """Emit the stock warning only if the entire statement compiled natively."""
    warnings.warn(
        "Using None as the right-hand side of an exact lookup on JSONField to "
        "mean JSON scalar 'null' is deprecated. Use JSONNull() instead (or use "
        "the __isnull lookup if you meant SQL NULL).",
        deprecation.RemovedInDjango2028Warning,
        skip_file_prefixes=deprecation.django_file_prefixes(),
    )
