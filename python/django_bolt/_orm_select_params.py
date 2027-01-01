"""Django's parameter containers inside compiler.select differ by expression and release."""

from __future__ import annotations

from django import VERSION
from django.db.models import Aggregate, Func, expressions, lookups
from django.db.models.fields.json import KeyTransform
from django.db.models.functions.datetime import Extract, TruncBase
from django.db.models.sql.where import WhereNode

from ._orm_contrib import resolved_kind


def _postgres_format(node):
    """Optional PostgreSQL classes can be imported after compiler startup."""
    kind = resolved_kind(node)
    if kind is None:
        return "tuple"
    if kind == "PostgresArrayLenTransform":
        return "lhs"
    if kind == "PostgresSearchConfig":
        return "config"
    if kind in {
        "PostgresIndexTransform",
        "PostgresSliceTransform",
        "PostgresKeyTransform",
        "PostgresArrayAgg",
        "PostgresStringAgg",
        "PostgresJSONBAgg",
    }:
        return "tuple"
    if kind in {"PostgresSearchLookup", "PostgresSearchVectorExact"}:
        return "list"
    cls = type(node)
    if issubclass(cls, Aggregate):
        return "aggregate"
    if issubclass(cls, (expressions.CombinedExpression, Func, lookups.BuiltinLookup)):
        return "list"
    return "tuple"


def parameter_formats(nodes):
    """Keep the common tuple case implicit and resolve classes once, without binding descriptors."""
    formats = {
        WhereNode: "list",
        expressions.RawSQL: "raw",
        expressions.ExpressionWrapper: "expression",
        expressions.NegatedExpression: "expression",
        expressions.OrderBy: "expression",
    }
    if VERSION < (6, 0):
        formats["postgres"] = _postgres_format
    if VERSION < (6, 1):
        formats[expressions.Exists] = "exists"
        for cls in nodes:
            if cls in (
                expressions.Value,
                expressions.Case,
                expressions.CombinedExpression,
                expressions.DurationExpression,
            ) or issubclass(cls, lookups.IsNull):
                formats[cls] = "list"
            elif VERSION < (6, 0):
                if issubclass(cls, Aggregate):
                    formats[cls] = "aggregate"
                elif issubclass(cls, (KeyTransform, Extract, TruncBase)):
                    continue
                elif issubclass(
                    cls,
                    (
                        Func,
                        lookups.BuiltinLookup,
                        expressions.Col,
                        expressions.ColPairs,
                        expressions.Ref,
                        expressions.Star,
                    ),
                ):
                    formats[cls] = "list"
    return formats
