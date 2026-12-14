"""Build Django objects and projections from decoded rows."""

from __future__ import annotations

from collections import namedtuple
from functools import _lru_cache_wrapper
from typing import Any, Protocol

from django.db import models
from django.db.models import DEFERRED, Model, QuerySet, query, utils
from django.db.models.base import ModelBase, ModelState
from django.db.models.fields.related_descriptors import ForeignKeyDeferredAttribute
from django.db.models.options import Options
from django.db.models.query import (
    BaseIterable,
    FlatValuesListIterable,
    ModelIterable,
    NamedValuesListIterable,
    ValuesIterable,
    ValuesListIterable,
)
from django.db.models.query_utils import DeferredAttribute
from django.db.models.signals import post_init, pre_init

from . import _core
from ._orm_hooks import constants, django_hooks, original, stock


def _uses(cls, name, original):
    """Check an inherited method without binding a descriptor."""
    if type(cls) is not type and type(cls) is not ModelBase:
        return False
    for base in cls.__mro__:
        if name in (attrs := vars(base)):
            return attrs[name] is original
    return False


_iterators = {
    cls: original(cls, "__iter__")
    for cls in (ModelIterable, ValuesIterable, ValuesListIterable, FlatValuesListIterable, NamedValuesListIterable)
}
_row_factory = vars(query).get("create_namedtuple_class")
_fetch_one = getattr(models, "FETCH_ONE", None)
_fetch_raise = getattr(models, "FETCH_RAISE", None)
_db_property = original(QuerySet, "db", property)
_from_db = original(Model, "from_db", classmethod)
_model_hooks = frozenset({"__init__", "__new__", "__setattr__", "__getattribute__", "__dict__", "_state", "from_db"})
_model_guard = _core._OrmGuard(
    (
        constants(
            vars(Model),
            ("__new__", "__setattr__", "__getattribute__", "_state"),
            __init__=original(Model, "__init__"),
            from_db=_from_db,
        ),
        constants(vars(DeferredAttribute), ("__set__",)),
    )
)
_fk_guard = _core._OrmGuard(
    (
        *django_hooks((models.ForeignKey, models.OneToOneField), ("is_cached",)).values(),
        constants(vars(ForeignKeyDeferredAttribute), __set__=original(ForeignKeyDeferredAttribute, "__set__")),
    )
)


def _named_checks():
    """NamedValuesListIterable calls Django's cached factory and its parent's iterator."""
    if type(_row_factory) is not _lru_cache_wrapper:
        return None
    wrapped = vars(_row_factory).get("__wrapped__")
    if (
        not stock("create_namedtuple_class", wrapped)
        or wrapped.__globals__ is not vars(utils)
        or wrapped.__qualname__ != "create_namedtuple_class"
    ):
        return None
    return _core._OrmGuard(
        (
            constants(
                vars(query), NamedValuesListIterable=NamedValuesListIterable, create_namedtuple_class=_row_factory
            ),
            constants(vars(utils), create_namedtuple_class=_row_factory, namedtuple=namedtuple),
            constants(vars(_row_factory), __wrapped__=wrapped),
            constants(vars(NamedValuesListIterable), ("__init__", "__new__")),
            constants(vars(ValuesListIterable), ("__init__", "__new__"), __iter__=_iterators[ValuesListIterable]),
            constants(vars(BaseIterable), ("__new__",), __init__=original(BaseIterable, "__init__")),
        )
    )


_named_guard = _named_checks()


def standard_iterator(iterable: type) -> bool:
    """Select only the original Django iterators that Bolt implements."""
    return (
        type(iterable) is type
        and (original := _iterators.get(iterable)) is not None
        and vars(iterable).get("__iter__") is original
    )


def _has_listeners(model: type[Model]) -> bool:
    # Signal.send() also skips the receiver lookup when no one has connected.
    return bool(
        (pre_init.receivers and pre_init.has_listeners(model))
        or (post_init.receivers and post_init.has_listeners(model))
    )


def _abstract_bases(model: type[Model]) -> bool:
    """Django copies fields from abstract bases but still inherits their hooks."""
    mro = model.__mro__
    # Exclude mixins after Model as well as those before it.
    tail = len(Model.__mro__)
    if mro[-tail:] != Model.__mro__:
        return False
    for base in mro[1:-tail]:
        if type(base) is not ModelBase:
            return False
        attrs = vars(base)
        options = attrs.get("_meta")
        if (
            type(options) is not Options
            or object.__getattribute__(options, "__dict__").get("abstract") is not True
            or not attrs.keys().isdisjoint(_model_hooks)
        ):
            return False
    return True


def _plain(model: type[Model], names: tuple[str, ...] | list[str]) -> bool:
    """Check the constructor and signals for each batch, even on a SQL cache hit."""
    if type(model) is not ModelBase or (model.__bases__ != (Model,) and not _abstract_bases(model)):
        return False
    attrs = vars(model)
    if (
        not attrs.keys().isdisjoint(_model_hooks)
        or not _model_guard.unchanged()
        or model._meta.abstract
        or _has_listeners(model)
    ):
        return False
    fields = model._meta.concrete_fields
    if len(fields) != len(names):
        return False
    has_fk = False
    for name, field in zip(names, fields, strict=True):
        descriptor = attrs.get(name)
        cls = type(field)
        if cls is models.ForeignKey or cls is models.OneToOneField:
            # On a fresh model Django's setter cannot invalidate a cached relation.
            has_fk = True
            if type(descriptor) is not ForeignKeyDeferredAttribute or "is_cached" in vars(field):
                return False
        elif cls.__module__ != "django.db.models.fields" or type(descriptor) is not DeferredAttribute:
            return False
        if name != field.attname or descriptor.field is not field:
            return False
    return not has_fk or _fk_guard.unchanged()


def native_supported(queryset: QuerySet, names: tuple[str, ...]) -> bool:
    """Check the result shape before SQL. The native compiler checks field converters."""
    iterable = queryset._iterable_class
    if not names or not standard_iterator(iterable) or not _uses(type(queryset), "db", _db_property):
        return False
    if iterable is NamedValuesListIterable:
        return (
            _named_guard is not None
            and _named_guard.unchanged()
            and type(names) is tuple
            and all(type(name) is str for name in names)
        )
    if iterable is not ModelIterable:
        return True
    model = queryset.model
    mode = getattr(queryset, "_fetch_mode", None)
    return (
        not queryset._known_related_objects
        and (mode is None or mode is _fetch_one or mode is _fetch_raise)
        and _plain(model, names)
    )


def native_shape(queryset: QuerySet, names: tuple[str, ...]) -> tuple[str, ...] | type[tuple]:
    """Django validates names before SQL and uses the same row class for every chunk."""
    if queryset._iterable_class is NamedValuesListIterable:
        return _row_factory(*names)
    return names


class RowShape(Protocol):
    """Metadata for SELECTs with additional columns or conversions."""

    def build(self, queryset: QuerySet, rows: list, alias: str, *, defer_hooks: bool) -> list | None: ...


def native_rows(
    queryset: QuerySet,
    shape: tuple[str, ...] | type[tuple] | RowShape,
    rows: list,
    alias: str,
    *,
    defer_hooks: bool = False,
) -> list | None:
    """Build decoded rows. With defer_hooks, return None before running new hooks that can query on a thread."""
    if type(shape) is type:
        new = tuple.__new__
        return [new(shape, row) for row in rows]
    if type(shape) is not tuple:
        return shape.build(queryset, rows, alias, defer_hooks=defer_hooks)
    names = shape
    iterable = queryset._iterable_class
    if not rows or iterable is ValuesListIterable:
        # The driver already returns a list of tuples.
        return rows
    if iterable is FlatValuesListIterable:
        return [row[0] for row in rows]
    if iterable is ValuesIterable:
        return _core._orm_dict_rows(names, rows)
    model = queryset.model
    mode = getattr(queryset, "_fetch_mode", None)
    # A receiver or model hook can change while PostgreSQL processes the query.
    if not _plain(model, names):
        if defer_hooks:
            return None
        return _django_rows(model.from_db, alias, list(names), rows, mode)
    return _core._orm_model_rows(model, names, rows, alias, ModelState, mode, DEFERRED)


def _django_rows(from_db: Any, alias: str, names: tuple[str, ...] | list[str], rows: Any, mode: Any) -> list:
    if mode is None:  # Django 5.2 and 6.0
        return [from_db(alias, names, row) for row in rows]
    return [from_db(alias, names, row, fetch_mode=mode) for row in rows]


def model_rows(queryset: QuerySet, compiler: Any, rows: list, alias: str) -> list | None:
    """Return None when ModelIterable must populate relationships, peers, or custom hooks."""
    info = compiler.klass_info
    if (
        not info
        or compiler.annotation_col_map
        or info.get("related_klass_infos")
        or queryset._known_related_objects
        or not standard_iterator(ModelIterable)
        or not _uses(type(queryset), "db", _db_property)
    ):
        return None
    model = info["model"]
    mode = getattr(queryset, "_fetch_mode", None)
    positions = info["select_fields"]
    if (
        not _uses(model, "from_db", _from_db)
        or (mode is not None and mode.track_peers)
        or not positions
        or positions[0] != 0
        or positions[-1] + 1 != compiler.col_count
    ):
        return None

    names = [compiler.select[i][0].target.attname for i in positions]
    # The checks cost more than the constructor savings for small results.
    if len(rows) >= 4 and _plain(model, names):
        converted = compiler.results_iter((rows,), tuple_expected=True)
        return _core._orm_model_rows(model, tuple(names), converted, alias, ModelState, mode, DEFERRED)
    return _django_rows(model.from_db, alias, names, compiler.results_iter((rows,)), mode)
