"""Run Django's lookup, insert and locked update sequence on PostgreSQL."""

from __future__ import annotations

from typing import Any

from django.db import DatabaseError, IntegrityError, NotSupportedError, router
from django.db.models import AutoField, BigAutoField, Field, Model, QuerySet, SmallAutoField
from django.db.models.query import ModelIterable
from django.db.models.signals import post_init, pre_init
from django.db.models.sql import Query
from django.db.models.utils import resolve_callables

from . import _orm_save, _orm_transaction, _orm_writes

_aget_or_create = QuerySet.aget_or_create
_aupdate_or_create = QuerySet.aupdate_or_create
_hooks = {
    name: getattr(QuerySet, name)
    for name in ("get", "create", "get_or_create", "update_or_create", "select_for_update")
}


def configure(enabled: bool) -> None:
    for name, method, original in (
        ("aget_or_create", aget_or_create, _aget_or_create),
        ("aupdate_or_create", aupdate_or_create, _aupdate_or_create),
    ):
        if enabled and QuerySet.__dict__[name] is original:
            setattr(QuerySet, name, method)
        elif not enabled and QuerySet.__dict__[name] is method:
            setattr(QuerySet, name, original)


def _eligible(qs: QuerySet, kwargs: dict, defaults: dict | None, updates: dict | None) -> bool:
    if (
        not _orm_save._helper_queryset(qs)
        or any(getattr(QuerySet, name) is not original for name, original in _hooks.items())
        or (defaults is not None and type(defaults) is not dict)
        or type(qs.query) is not Query
        or qs._iterable_class is not ModelIterable
        or qs.query.is_sliced
        or qs.query.combinator
        or qs.query.annotations
        or qs.query.extra
        or qs.query.deferred_loading[0]
        or qs.query.select_related
        or qs.query.select_for_update
        or qs._prefetch_related_lookups
        or not getattr(qs, "_cloning_enabled", True)
    ):
        return False
    model = qs.model
    opts = model._meta
    if (
        not _orm_save._ordinary(model, create_values=kwargs | defaults if defaults else kwargs)
        or model.__init__ is not _orm_save._init
        or model.__new__ is not object.__new__
        or getattr(model.from_db, "__func__", None) is not Model.from_db.__func__
        or model._prepare_related_fields_for_save is not Model._prepare_related_fields_for_save
        or model._is_pk_set is not Model._is_pk_set
        or model.get_deferred_fields is not Model.get_deferred_fields
        or pre_init.has_listeners(model)
        or post_init.has_listeners(model)
        or opts.order_with_respect_to
        or type(opts.pk) not in (AutoField, BigAutoField, SmallAutoField)
        or opts.pk.has_default()
        or len(opts.concrete_fields) < 2
        or list(opts.db_returning_fields) != [opts.pk]
        or any(f.generated or f.has_db_default() or "pre_save" in vars(f) for f in opts.concrete_fields)
    ):
        return False
    for values in (kwargs, defaults, updates):
        if values is None:
            continue
        if type(values) is not dict:
            return False
        for name, value in values.items():
            field = opts.pk if name == "pk" else opts._forward_fields_map.get(name)
            if (
                field is None
                or not field.concrete
                or (values is updates and field.is_relation and field.name == name and router.routers)
                or (field.primary_key and (values is updates or type(value) is not int))
                or (callable(value) and (values is kwargs or not _orm_save._safe_default(value)))
                or hasattr(value, "resolve_expression")
            ):
                return False
    return True


def _routed(qs: QuerySet, alias: str) -> QuerySet:
    """A transaction accepts only Django QuerySets. Preserve the entire routed clone."""
    clone = qs.using(alias)
    if type(clone) is QuerySet:
        return clone
    # _helper_queryset() excluded all changes to Django's methods and state.
    # Keep filters, hints, fetch mode, known relations and the write flag.
    plain = object.__new__(QuerySet)
    plain.__dict__.update(vars(clone))
    return plain


class _Unavailable(Exception):  # noqa: N818 - no transaction could be acquired
    pass


async def _get_or_create(qs: QuerySet, kwargs: dict, defaults: dict | None, tx: Any = None) -> tuple[Model, bool]:
    async def get() -> Model:
        return await tx.get(qs, **kwargs) if tx is not None else await qs.aget(**kwargs)

    try:
        return await get(), False
    except qs.model.DoesNotExist:
        pass
    params = qs._extract_model_params(defaults, **kwargs)
    # Just the insert is atomic in get_or_create(). update_or_create() also
    # holds a lock across both lookups and the update in an outer transaction.
    scope = tx.savepoint() if tx is not None else _orm_transaction.write_transaction(qs.db)
    entered = False
    try:
        async with scope as lease:
            entered = True
            obj = qs.model(**dict(resolve_callables(params)))
            obj._prepare_related_fields_for_save(operation_name="save")
            fields = _orm_writes._insert_fields(qs, [obj])
            if not fields or not await _orm_save._insert(obj, fields, lease.orm_pool):
                raise NotSupportedError("The insert requires Django's synchronous save path.")
            obj._state.adding = False
            obj._state.db = qs.db
            if hasattr(qs, "_fetch_mode"):
                obj._state.fetch_mode = qs._fetch_mode
            return obj, True
    except NotSupportedError as error:
        if not entered and tx is None:
            raise _Unavailable from error
        raise
    except IntegrityError:
        # A concurrent insert may have won. The failed insert has already
        # rolled back. Preserve its error if the requested row is still absent.
        try:
            return await get(), False
        except qs.model.DoesNotExist:
            pass
        raise


async def aget_or_create(self: QuerySet, defaults: dict | None = None, **kwargs: Any) -> tuple[Model, bool]:
    if _eligible(self, kwargs, defaults, None):
        pool = await _orm_writes._writer(self)
        if pool is not None:
            try:
                return await _get_or_create(_routed(self, pool.alias), kwargs, defaults)
            except _Unavailable:
                pass
    _orm_transaction.allow_fallback()
    return await _aget_or_create(self, defaults=defaults, **kwargs)


aget_or_create.alters_data = True


async def _update(tx: Any, qs: QuerySet, obj: Model, defaults: dict | None) -> None:
    defaults = defaults or {}
    for name, value in resolve_callables(defaults):
        setattr(obj, name, value)
    obj._prepare_related_fields_for_save(operation_name="save")
    # Match Django's update_fields expansion, including auto_now fields.
    values = {
        field.attname: field.pre_save(obj, False)
        for field in obj._meta.local_concrete_fields
        if not field.primary_key
        and (field.name in defaults or field.attname in defaults or type(field).pre_save is not Field.pre_save)
    }
    if values:
        target = qs.model._base_manager.using(qs.db).filter(pk=obj.pk)
        if not await tx.update(target, **values):
            error = getattr(qs.model, "NotUpdated", DatabaseError)
            raise error("Save with update_fields did not affect any rows.")


async def aupdate_or_create(
    self: QuerySet, defaults: dict | None = None, create_defaults: dict | None = None, **kwargs: Any
) -> tuple[Model, bool]:
    initial = defaults if create_defaults is None else create_defaults
    if _eligible(self, kwargs, initial, defaults):
        pool = await _orm_writes._writer(self)
        if pool is not None:
            entered = False
            try:
                async with _orm_transaction.write_transaction(pool.alias) as tx:
                    entered = True
                    qs = _routed(self, pool.alias).select_for_update()
                    obj, created = await _get_or_create(qs, kwargs, initial, tx)
                    if not created:
                        await _update(tx, qs, obj, defaults)
                    return obj, created
            except NotSupportedError:
                if entered:
                    raise
    _orm_transaction.allow_fallback()
    return await _aupdate_or_create(self, defaults=defaults, create_defaults=create_defaults, **kwargs)


aupdate_or_create.alters_data = True
