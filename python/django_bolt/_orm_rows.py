"""Materialize plain model rows without reentering Django's query machinery."""

from __future__ import annotations

from typing import Any

from django.db.models import DEFERRED, Model, QuerySet
from django.db.models.base import ModelBase, ModelState
from django.db.models.query import ModelIterable
from django.db.models.query_utils import DeferredAttribute
from django.db.models.signals import post_init, pre_init

_model_iter = ModelIterable.__iter__
_init = Model.__init__
_from_db = Model.from_db.__func__


def _plain(model: type[Model], names: list[str]) -> bool:
    """Check the constructor and signals for each batch, even on a SQL cache hit."""
    if (
        type(model) is not ModelBase
        or model.__bases__ != (Model,)
        or model.__init__ is not _init
        or model.__new__ is not object.__new__
        or model.__setattr__ is not object.__setattr__
        or model.__getattribute__ is not object.__getattribute__
        or model._meta.abstract
        or "_state" in vars(model)
        or pre_init.has_listeners(model)
        or post_init.has_listeners(model)
    ):
        return False
    fields = model._meta.concrete_fields
    if len(fields) != len(names):
        return False
    attrs = vars(model)
    return all(
        name == field.attname
        and type(field).__module__ == "django.db.models.fields"
        and type(attrs.get(name)) is DeferredAttribute
        for name, field in zip(names, fields, strict=True)
    )


def model_rows(queryset: QuerySet, compiler: Any, rows: list, alias: str) -> list | None:
    """Return None when ModelIterable must populate relationships, peers, or custom hooks."""
    info = compiler.klass_info
    if (
        not info
        or compiler.annotation_col_map
        or info.get("related_klass_infos")
        or queryset._known_related_objects
        or ModelIterable.__iter__ is not _model_iter
        or type(queryset).db is not QuerySet.db
    ):
        return None
    model = info["model"]
    from_db = model.from_db
    mode = getattr(queryset, "_fetch_mode", None)
    positions = info["select_fields"]
    if (
        getattr(from_db, "__func__", None) is not _from_db
        or (mode is not None and mode.track_peers)
        or not positions
        or positions[0] != 0
        or positions[-1] + 1 != compiler.col_count
    ):
        return None

    names = [compiler.select[i][0].target.attname for i in positions]
    converted = compiler.results_iter((rows,))
    # The checks cost more than the constructor savings for small results.
    if len(rows) < 8 or not _plain(model, names):
        if mode is None:  # Django 5.2 and 6.0
            return [from_db(alias, names, row) for row in converted]
        return [from_db(alias, names, row, fetch_mode=mode) for row in converted]

    # For a complete positional row, the stock Model.__init__ assigns the
    # fields and Model.from_db sets the state. Use a fresh state per object.
    result = []
    for row in converted:
        obj = object.__new__(model)
        obj._state = state = ModelState()
        for name, value in zip(names, row, strict=True):
            if value is not DEFERRED:
                setattr(obj, name, value)
        state.adding = False
        state.db = alias
        if mode is not None:
            state.fetch_mode = mode
        result.append(obj)
    return result
