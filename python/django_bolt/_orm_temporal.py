"""Validate Django's built-in date/time transforms and their output fields."""

from __future__ import annotations

import re
from datetime import datetime
from datetime import timezone as FixedOffset
from functools import partial
from types import FunctionType
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import models
from django.db.backends.utils import split_tzname_delta
from django.db.models import expressions, lookups
from django.db.models.functions import datetime as dt
from django.db.models.sql.query import Query
from django.utils import regex_helper, timezone
from django.utils.functional import SimpleLazyObject, empty

from . import _core
from ._orm_contrib import literal_context
from ._orm_hooks import class_hooks, constants, django_hooks, original

YEARS = {"year": dt.ExtractYear, "iso_year": dt.ExtractIsoYear}
DATE = {
    **YEARS,
    "month": dt.ExtractMonth,
    "day": dt.ExtractDay,
    "quarter": dt.ExtractQuarter,
    "week": dt.ExtractWeek,
    "week_day": dt.ExtractWeekDay,
    "iso_week_day": dt.ExtractIsoWeekDay,
}
# Django registers these comparisons on the function, not on its output field.
YEAR_LOOKUPS = {
    "exact": lookups.YearExact,
    "gt": lookups.YearGt,
    "gte": lookups.YearGte,
    "lt": lookups.YearLt,
    "lte": lookups.YearLte,
}
TIME = {"hour": dt.ExtractHour, "minute": dt.ExtractMinute, "second": dt.ExtractSecond}
CASTS = {"date": dt.TruncDate, "time": dt.TruncTime}
TRANSFORMS = DATE | TIME | CASTS
OUTPUTS = {
    **dict.fromkeys(DATE | TIME, (vars(dt.Extract).get("output_field"), models.IntegerField)),
    "date": (vars(dt.TruncDate).get("output_field"), models.DateField),
    "time": (vars(dt.TruncTime).get("output_field"), models.TimeField),
}
_METHODS = (
    "__getattribute__",
    "__init__",
    "as_sql",
    "as_postgresql",
    "resolve_expression",
    "copy",
    "get_source_expressions",
    "set_source_expressions",
    "get_bilateral_transforms",
    "get_tzname",
    "get_lookup",
    "get_transform",
    "get_lookups",
    "get_class_lookups",
    "merge_dicts",
    "get_instance_lookups",
    "_get_lookup",
)


def _checks(name, cls):
    base = dt.TruncBase if name in CASTS else dt.Extract
    extra = {"kind": name} if name in CASTS else {}
    checks = class_hooks(cls, _METHODS, lookup_name=name, bilateral=False, arity=1, **extra)
    if checks is None:
        return None
    owner = cls if name in CASTS else base
    return (
        *checks,
        *django_hooks((Query,), ("try_transform",)).values(),
        *django_hooks((expressions.Col,), ("get_transform",)).values(),
        constants(cls, ("lhs", "__new__") if cls is owner else ("lhs", "__new__", "output_field")),
        constants(base, ("lhs", "__new__")),
        constants(owner, output_field=OUTPUTS[name][0]),
        constants(dt.TimezoneMixin, ("lhs", "__new__")),
        constants(models.Transform, ("__new__",), lhs=original(models.Transform, "lhs", property)),
    )


CHECKS = {cls: _checks(name, cls) for name, cls in TRANSFORMS.items()}
GUARDS = {cls: None if checks is None else _core._OrmGuard(checks) for cls, checks in CHECKS.items()}


def own_lookup(name, lookup):
    """Return the lookup that a transform has itself. It takes precedence over the output field."""
    cls = TRANSFORMS[name]
    guard = GUARDS[cls]
    if guard is None or not guard.unchanged():
        return False
    for base in cls.__mro__:
        attrs = vars(base)
        if "class_lookups" in attrs and type(attrs["class_lookups"]) is not dict:
            return False
    merged = cls.get_class_lookups()
    return merged.get(lookup) if type(merged) is dict else False


def _time_zone_functions(*names):
    """Guard Django's functions. A guard also applies to each later read of a reused plan."""
    attrs = vars(timezone)
    present = {
        name: fn
        for name in names
        if type(fn := attrs.get(name)) is FunctionType and fn.__globals__ is attrs and fn.__name__ == name
    }
    return constants(attrs, set(names).difference(present), **present)


_ZONE_NAMES = _core._OrmGuard(
    (
        constants(vars(dt), timezone=timezone),
        _time_zone_functions("get_current_timezone", "get_current_timezone_name", "_get_timezone_name"),
    )
)


def timezone_name(explicit=None):
    """Read the active or explicit time zone without invoking a custom tzinfo."""
    if not _ZONE_NAMES.unchanged():
        return None
    active = timezone.get_current_timezone() if explicit is None else explicit
    if type(active) is not ZoneInfo and type(active) is not FixedOffset:
        return None
    name = timezone._get_timezone_name(active)
    return name if type(name) is str and name else None


# The functions that the native compiler describes. None is a unit that the caller gives.
FUNCTIONS = {
    dt.Now: "",
    dt.Extract: None,
    dt.ExtractYear: "year",
    dt.ExtractIsoYear: "iso_year",
    dt.Trunc: None,
    **{getattr(dt, f"Trunc{unit.title()}"): unit for unit in ("year", "quarter", "month", "week", "day")},
    **{cls: unit for unit, cls in TRANSFORMS.items()},
    **{getattr(dt, f"Trunc{unit.title()}"): unit for unit in TIME},
}
# The names of the instance attributes that these functions add to those of Func.
ATTRIBUTES = {
    cls: frozenset(() if cls is dt.Now else ("tzinfo",) if unit is not None else ("tzinfo", key))
    for cls, unit in FUNCTIONS.items()
    for key in ("lookup_name" if issubclass(cls, dt.Extract) else "kind",)
}
# These bits of a plan tell which settings it depends on.
AWARE, NAIVE, ZONE = 2, 4, 8


def describe(cls, data):
    """Return the unit, USE_TZ and the time zone of a date function. The active time zone is read later."""
    if (unit := FUNCTIONS[cls]) is None:
        unit = data.get("lookup_name" if cls is dt.Extract else "kind")
    tzinfo = data.get("tzinfo")
    zone = None
    if type(unit) is not str:
        return None
    if tzinfo is not None:
        if (zone := timezone_name(tzinfo)) is None:
            return None
        # PostgreSQL reverses the sign of a fixed offset.
        zone, sign, offset = split_tzname_delta(zone)
        if offset:
            zone = f"{zone}{'-' if sign == '+' else '+'}{offset}"
    return unit, bool(settings.USE_TZ), zone, tzinfo


def zone_lookups(needs, ops):
    """Return a lookup that requests the active time zone, or None if a setting changed."""
    if needs & (NAIVE if settings.USE_TZ else AWARE):
        return None
    if needs & (NAIVE | AWARE) and not _standard_unit_pattern(ops):
        return None
    return ((0, "date"),) if needs & ZONE else ()


def _aware(tzinfo, value):
    return timezone.make_aware(value.replace(tzinfo=None), tzinfo)


def _date(value):
    return value.date() if isinstance(value, datetime) else value


def _time(value):
    return value.time() if isinstance(value, datetime) else value


def converter(kind):
    """Return the function that does the work of TruncBase.convert_value()."""
    if type(kind) is tuple:
        return partial(_aware, timezone.get_current_timezone() if kind[1] is None else kind[1])
    return _date if kind == "date" else _time


_TEMPORAL_NODES = tuple(
    cls for cls in vars(dt).values() if type(cls) is type and issubclass(cls, (dt.Extract, dt.TruncBase, dt.Now))
)
_RESOLVED = _core._OrmGuard(
    (
        *django_hooks(_TEMPORAL_NODES, ("get_tzname", "get_source_expressions", "as_sql", "as_postgresql")).values(),
        constants(models.Transform, lhs=original(models.Transform, "lhs", property)),
    )
)


def standard_moments():
    """Check the functions that put the ends of a year in the active time zone."""
    for name in ("make_aware", "is_aware"):
        fn = vars(timezone).get(name)
        if type(fn) is not FunctionType or fn.__globals__ is not vars(timezone) or fn.__name__ != name:
            return False
    return True


def year_source(node):
    """Year lookups compare the original column against local year bounds."""
    if type(node) not in (dt.ExtractYear, dt.ExtractIsoYear) or not _RESOLVED.unchanged():
        return None
    data = vars(node)
    expressions = data.get("source_expressions")
    if type(expressions) is not list or len(expressions) != 1 or "lhs" in data:
        return None
    source = expressions[0]
    # Unlike an extraction, Django uses the active timezone for the
    # bounds even when the expression carries an explicit tzinfo.
    if (
        type(source.output_field) is models.DateTimeField
        and settings.USE_TZ
        and (timezone_name() is None or not standard_moments())
    ):
        return None
    return source


def _standard_unit_pattern(ops):
    """Check the PostgreSQL allowlist without forcing Django's lazy regex."""
    if "_extract_format_re" in vars(ops):
        return False
    pattern = vars(type(ops)).get("_extract_format_re")
    if type(pattern) is SimpleLazyObject:
        data = object.__getattribute__(pattern, "__dict__")
        if type(data) is not dict or "fullmatch" in data:
            return False
        pattern = data.get("_wrapped")
        if pattern is empty:
            setup = data.get("_setupfunc")
            if (
                type(setup) is not FunctionType
                or setup.__globals__ is not vars(regex_helper)
                or setup.__code__.co_freevars != ("flags", "regex")
                or setup.__qualname__ != "_lazy_re_compile.<locals>._compile"
            ):
                return False
            flags, unit = setup.__closure__
            return (
                type(flags.cell_contents) is int
                and flags.cell_contents == 0
                and type(unit.cell_contents) is str
                and unit.cell_contents == "[A-Z_]+"
            )
    return (
        type(pattern) is re.Pattern
        and type(pattern.pattern) is str
        and pattern.pattern == "[A-Z_]+"
        and pattern.flags == re.UNICODE
    )


def resolved_temporal(node, ops):
    """Identify stock function units and adapt the timezone parameter at compilation."""
    cls = type(node)
    if cls not in _TEMPORAL_NODES or not _RESOLVED.unchanged():
        return None
    attrs = vars(node)
    if not {"as_sql", "as_postgresql", "lhs", "get_tzname"}.isdisjoint(attrs):
        return None
    # Now.as_postgresql() overrides the constructor template with a fixed
    # statement timestamp. Func still calls arg_joiner.join() on the empty list.
    extra = attrs.get("extra")
    if type(extra) is not dict or (
        # Extract and Trunc render the unit and timezone directly. Their
        # inherited extra options (such as is_dst) do not affect the SQL.
        extra and (not literal_context(extra) or (cls is dt.Now and type(extra.get("arg_joiner", "")) is not str))
    ):
        return None
    sources = attrs.get("source_expressions")
    if type(sources) is not list:
        return None
    if cls is dt.Now:
        return ("", False, None) if not sources else None
    if len(sources) != 1:
        return None
    extract = issubclass(cls, dt.Extract)
    key = "lookup_name" if extract else "kind"
    unit = attrs.get(key, vars(cls).get(key))
    if type(unit) is not str or (not unit and not extract):
        return None
    if extract:
        # Only PostgreSQL's stock identifier rule is implemented in Rust.
        # Never call an application-supplied pattern while checking it.
        if not _standard_unit_pattern(ops):
            return None
        if not unit.isascii():
            # Django normalizes Unicode before applying the ASCII allowlist.
            unit = unit.upper()
    source = type(sources[0].output_field)
    if source not in (models.DateField, models.TimeField, models.DateTimeField, models.DurationField):
        return None
    zone = None
    explicit = attrs.get("tzinfo")
    # TruncDate and TruncTime use Django's datetime casts even when their
    # input is already a date or time, including the result of another cast.
    if source is models.DateTimeField or cls in (dt.TruncDate, dt.TruncTime):
        if settings.USE_TZ:
            name = timezone_name(explicit)
            if name is None:
                return None
            zone = ops._prepare_tzname_delta(name)
    elif explicit is not None:
        # A missing unit signals a timezone error. The renderer must first
        # compile the input expression, which can raise an earlier error.
        return None, False, None
    output = type(node.output_field)
    if not extract and output not in (models.DateField, models.DateTimeField, models.TimeField):
        return None
    return unit, output is models.TimeField, zone
