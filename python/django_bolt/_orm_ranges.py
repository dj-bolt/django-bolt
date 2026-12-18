"""Validate psycopg's range wrapper without running user conversion code."""

from __future__ import annotations

import datetime as dt
import sys
from decimal import Decimal
from functools import lru_cache
from types import FunctionType, MemberDescriptorType, ModuleType, NoneType

from django.db import models

from . import _core
from ._orm_hooks import check_cached, constants

BASES = {
    "IntegerRangeField": models.IntegerField,
    "BigIntegerRangeField": models.BigIntegerField,
    "DecimalRangeField": models.DecimalField,
    "DateRangeField": models.DateField,
    "DateTimeRangeField": models.DateTimeField,
}
_BOUNDS = ("[)", "()", "(]", "[]")
# PostgreSQL also accepts textual bounds. Preserve them for the server's
# range cast, including its session timezone for unqualified timestamps.
_ENDPOINTS = (NoneType, int, float, Decimal, str, dt.date, dt.datetime)


def is_range(cls):
    """Never import a PostgreSQL driver to inspect a scalar or another backend."""
    source = sys.modules.get("psycopg.types.range")
    return type(source) is ModuleType and type(cls) is type and vars(source).get("Range") is cls


@lru_cache(maxsize=1)
def _guard(cls):
    source = sys.modules["psycopg.types.range"]
    attrs = vars(cls)
    checks = {}
    for name in ("_lower", "_upper", "_bounds"):
        slot = attrs.get(name)
        if type(slot) is not MemberDescriptorType or slot.__objclass__ is not cls or slot.__name__ != name:
            return None
        checks[name] = slot
    for name in (
        "__init__",
        "__bool__",
        "__eq__",
        "__hash__",
        "lower",
        "upper",
        "bounds",
        "isempty",
        "lower_inf",
        "upper_inf",
        "lower_inc",
        "upper_inc",
    ):
        item = attrs.get(name)
        method = item.fget if type(item) is property else item
        if (
            type(method) is not FunctionType
            or method.__globals__ is not vars(source)
            or method.__qualname__ != f"Range.{name}"
        ):
            return None
        checks[name] = item
    return _core._OrmGuard((constants(attrs, ("__getattr__", "__getattribute__", "__setattr__", "__new__"), **checks),))


def field(value):
    """The caller checks the class, methods and the nested base field."""
    cls = type(value)
    data = vars(value)
    source = sys.modules.get("django.contrib.postgres.fields.ranges")
    return (
        is_range(driver := vars(cls).get("range_type"))
        and check_cached(_guard, driver)
        and type(source) is ModuleType
        and vars(source).get("Range") is driver
        and "range_type" not in data
        and vars(cls).get("base_field") is BASES[cls.__name__]
        and type(data.get("base_field")) is BASES[cls.__name__]
        and type(data.get("default_bounds", "[)")) is str
        and data.get("default_bounds", "[)") in _BOUNDS
    )


def endpoints(value, pending):
    if not check_cached(_guard, type(value)):
        return False
    try:
        bounds = value._bounds
        lower, upper = value._lower, value._upper
    except AttributeError:
        return False
    if type(bounds) is not str or (bounds and bounds not in _BOUNDS):
        return False
    for item in (lower, upper):
        if type(type(item)) is not type or type(item) not in _ENDPOINTS:
            return False
        pending.append(item)  # Also check timezone objects on datetime endpoints.
    return True


def date_rhs(value, field):
    """Return whether the RHS needs a Value wrapper and a base-type cast."""
    if type(value) in (dt.date, dt.datetime):
        return True, True
    if not isinstance(value, models.Expression):
        return False, False
    output = value._output_field_or_none
    return False, output is not None and type(output) is not type(field)
