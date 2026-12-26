"""Run Django's lookup, insert and locked update sequence on PostgreSQL."""

from __future__ import annotations

from typing import Any

from asgiref.sync import sync_to_async
from django.db import DatabaseError, IntegrityError, NotSupportedError, transaction
from django.db.models import AutoField, BigAutoField, Field, Model, QuerySet, SmallAutoField
from django.db.models.query import BaseIterable, ModelIterable
from django.db.models.signals import post_init, post_save, pre_init, pre_save
from django.db.models.sql import Query
from django.db.models.utils import resolve_callables

from . import _core, _orm_direct, _orm_save, _orm_transaction, _orm_writes, async_orm
from ._orm_hooks import configure_method, constants, original
from ._orm_queryset import standard_queryset
from ._orm_rows import standard_iterator

_aget_or_create = QuerySet.aget_or_create
_aupdate_or_create = QuerySet.aupdate_or_create
_methods = {
    name: original(QuerySet, name)
    for name in (
        "get",
        "create",
        "get_or_create",
        "update_or_create",
        "_extract_model_params",
        "using",
        "select_for_update",
    )
}
_standard_methods = _core._OrmGuard(
    (
        constants(QuerySet, **_methods),
        constants(ModelIterable, ("__init__", "__new__")),
        constants(BaseIterable, ("__new__",), __init__=original(BaseIterable, "__init__")),
    )
).unchanged


def _standard_lookup() -> bool:
    # Django's get() evaluates len(clone) and constructs a ModelIterable.
    return _standard_methods() and _orm_direct._standard_evaluation() and standard_iterator(ModelIterable)


def configure(enabled: bool) -> None:
    configure_method(QuerySet, "aget_or_create", _aget_or_create, aget_or_create, enabled=enabled)
    configure_method(QuerySet, "aupdate_or_create", _aupdate_or_create, aupdate_or_create, enabled=enabled)


def _eligible(qs: QuerySet, kwargs: dict, defaults: dict | None, updates: dict | None) -> bool:
    if (
        not standard_queryset(qs)
        or not _standard_lookup()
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
        not _orm_save._ordinary(model, create_values=kwargs | defaults if defaults else kwargs, resolve_defaults=True)
        or model.__init__ is not _orm_save._init
        or model.__new__ is not object.__new__
        or getattr(model.from_db, "__func__", None) is not Model.from_db.__func__
        or model._prepare_related_fields_for_save is not Model._prepare_related_fields_for_save
        or model._is_pk_set is not Model._is_pk_set
        or model.get_deferred_fields is not Model.get_deferred_fields
        or opts.order_with_respect_to
        or type(opts.pk) not in (AutoField, BigAutoField, SmallAutoField)
        or opts.pk.has_default()
        or len(opts.concrete_fields) < 2
        or any(
            f.generated
            or "pre_save" in vars(f)
            or (f.has_db_default() and (f.primary_key or len(opts.db_returning_fields) == 1))
            for f in opts.concrete_fields
        )
    ):
        return False
    return _can_save(model, kwargs, defaults, updates)


def _can_save(model: type[Model], kwargs: dict | None, defaults: dict | None, updates: dict | None) -> bool:
    """Recheck mutable inputs, receivers and default factories after routing and awaits."""
    for signal in (pre_init, post_init, pre_save, post_save):
        if signal.receivers and signal.has_listeners(model):
            return False
    if _orm_save._insert_returning(model) is None:
        return False
    opts = model._meta
    for values in (kwargs, defaults, updates if updates is not defaults else None):
        if values is None:
            continue
        if type(values) is not dict:
            return False
        for name, value in values.items():
            field = opts.pk if name == "pk" else opts._forward_fields_map.get(name)
            if (
                field is None
                or not field.concrete
                or (field.primary_key and (values is updates or type(value) is not int))
                or (values is kwargs and callable(value))
            ):
                return False
            if field.is_relation and field.name == name:
                if not _orm_save._safe_relation(field, value):
                    return False
            elif not _orm_save._safe_default(value):
                return False
    return True


class _Unavailable(Exception):  # noqa: N818 - no write or application save hook has run
    pass


@sync_to_async
def _create(qs: QuerySet, params: dict | None, defaults: dict | None, kwargs: dict) -> Model:
    """Complete Django's missing-row branch without repeating its lookup."""
    if params is None:
        params = qs._extract_model_params(defaults, **kwargs)
    with transaction.atomic(using=qs.db):
        return qs.create(**dict(resolve_callables(params)))


async def _get_or_create(
    qs: QuerySet, kwargs: dict, defaults: dict | None, tx: Any = None, updates: dict | None = None
) -> tuple[Model, bool]:
    if not _can_save(qs.model, kwargs, defaults, updates):
        raise _Unavailable

    async def get() -> Model:
        # Django calls get(), including on an IntegrityError retry. Do not
        # dispatch to an aget() override installed while awaiting the pool.
        return await tx.get(qs, **kwargs) if tx is not None else await async_orm._aget(qs, **kwargs)

    try:
        return await get(), False
    except qs.model.DoesNotExist:
        pass
    # The lookup can install an application hook. In that case, let Django
    # extract the parameters on the same worker that will perform the insert.
    params = qs._extract_model_params(defaults, **kwargs) if _standard_methods() else None
    # Just the insert is atomic in get_or_create(). update_or_create() also
    # holds a lock across both lookups and the update in an outer transaction.
    scope = tx.savepoint() if tx is not None else _orm_transaction.write_transaction(qs.db)
    entered = False
    try:
        async with scope as lease:
            entered = True
            # Check again after the lookup and lease, before calling factories or model hooks.
            if (
                params is not None
                and _standard_methods()
                and _can_save(qs.model, None, params, None)
                and _orm_save._ordinary(qs.model, create_values=params, resolve_defaults=True)
            ):
                obj = qs.model(**dict(resolve_callables(params)))
                obj._prepare_related_fields_for_save(operation_name="save")
                db_defaults = len(qs.model._meta.db_returning_fields) > 1
                fields = _orm_writes._insert_fields(qs, [obj], allow_db_defaults=db_defaults)
                if not fields or not await _orm_save._insert(obj, fields, lease.orm_pool, resolved=db_defaults):
                    raise NotSupportedError("The insert requires Django's synchronous save path.")
                obj._state.adding = False
                obj._state.db = qs.db
                if hasattr(qs, "_fetch_mode"):
                    obj._state.fetch_mode = qs._fetch_mode
                return obj, True
            if tx is not None:
                # Django must acquire its own lock after the private transaction ends.
                raise _Unavailable
        return await _orm_transaction.fallback(_create, qs, params, defaults, kwargs), True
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
    if vars(QuerySet).get("aget") is async_orm._aget and _eligible(self, kwargs, defaults, None):
        db = await _orm_writes._writer(self)
        # A connection receiver can replace using() while acquiring the pool.
        if db is not None and _standard_lookup():
            try:
                return await _get_or_create(self.using(db.pool.alias), kwargs, defaults)
            except _Unavailable:
                pass
    return await _orm_transaction.fallback(_aget_or_create, self, defaults=defaults, **kwargs)


aget_or_create.alters_data = True


async def _update(tx: Any, qs: QuerySet, obj: Model, defaults: dict | None) -> None:
    if not _standard_lookup() or not _can_save(qs.model, None, None, defaults) or not _orm_save._ordinary(qs.model):
        raise _Unavailable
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
        db = await _orm_writes._writer(self)
        if db is not None:
            entered = False
            try:
                async with _orm_transaction.write_transaction(db.pool.alias) as tx:
                    entered = True
                    # Check before calling either clone method, including after BEGIN.
                    if not _standard_lookup():
                        raise _Unavailable
                    qs = self.using(db.pool.alias).select_for_update()
                    obj, created = await _get_or_create(qs, kwargs, initial, tx, defaults)
                    if not created:
                        await _update(tx, qs, obj, defaults)
                    return obj, created
            except _Unavailable:
                pass
            except NotSupportedError:
                if entered:
                    raise
    return await _orm_transaction.fallback(
        _aupdate_or_create, self, defaults=defaults, create_defaults=create_defaults, **kwargs
    )


aupdate_or_create.alters_data = True
