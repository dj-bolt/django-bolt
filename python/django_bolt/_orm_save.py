"""PostgreSQL saves for ordinary single-table models without save hooks."""

from __future__ import annotations

from datetime import date, datetime
from types import BuiltinFunctionType
from typing import Any
from uuid import uuid4

from asgiref.sync import sync_to_async
from django.core.exceptions import EmptyResultSet, SynchronousOnlyOperation
from django.db import DatabaseError, connections, router
from django.db.models import ForeignKey, Model, OneToOneField, QuerySet
from django.db.models.base import ModelBase
from django.db.models.signals import post_init, post_save, pre_init, pre_save
from django.db.models.sql import InsertQuery, UpdateQuery
from django.utils.timezone import now

from . import _orm_native_writes, _orm_transaction, _orm_writes, async_orm
from ._orm_construction import filter_for_read
from ._orm_eligibility import safe_value
from ._orm_queryset import standard_manager, standard_queryset

_asave = Model.asave
_acreate = QuerySet.acreate
_create = QuerySet.create
_init = Model.__init__
_SAVE_HOOKS = {
    name: getattr(Model, name)
    for name in (
        "save",
        "save_base",
        "_save_parents",
        "_save_table",
        "_do_insert",
        "_do_update",
        "_get_pk_val",
        "_set_pk_val",
        "_assign_returned_values",
    )
    if hasattr(Model, name)
}


def _plain_value(value: Any) -> bool:
    # A field can call user code during conversion, including __str__().
    return safe_value(value) and not hasattr(value, "resolve_expression")


def _safe_default(value: Any) -> bool:
    """Only known non-querying factories can run on the loop."""
    if not callable(value):
        return _plain_value(value)
    return (
        value is now
        or value is uuid4
        or (
            type(value) is BuiltinFunctionType
            and (
                (value.__self__ is date and value.__name__ == "today")
                or (value.__self__ is datetime and value.__name__ == "now")
            )
        )
    )


def _safe_relation(field: ForeignKey, value: Any) -> bool:
    """Assignment reads the target field. A deferred target needs a synchronous query."""
    if value is None:
        return True
    model = type(value)
    if (
        model is not field.remote_field.model
        or router.routers
        or model.__getattribute__ is not object.__getattribute__
        or model._is_pk_set is not Model._is_pk_set
    ):
        return False
    target = field.target_field
    name = target.attname
    return (
        type(vars(model).get(name)) is type(target).descriptor_class
        and name in vars(value)
        and _plain_value(vars(value)[name])
    )


def configure(enabled: bool) -> None:
    for cls, name, method, original in (
        (Model, "asave", asave, _asave),
        (QuerySet, "acreate", acreate, _acreate),
    ):
        if enabled and cls.__dict__[name] is original:
            setattr(cls, name, method)
        elif not enabled and cls.__dict__[name] is method:
            setattr(cls, name, original)


def _ordinary(model: type[Model], *, create_values: dict | None = None) -> bool:
    """Check descriptors before accessing attributes or constructing a new model."""
    # Abstract parents can contribute ordinary fields. Keep custom hooks,
    # concrete inheritance and non-model mixins on Django's save path.
    for base in model.__mro__:
        if base is Model:
            break
        if (
            type(base) is not ModelBase
            or (base is not model and not base._meta.abstract)
            or not {"pk", "_state", "_validate_force_insert", "__getattr__"}.isdisjoint(vars(base))
        ):
            return False
    attrs = vars(model)
    for field in model._meta.concrete_fields:
        cls = type(field)
        if cls in (ForeignKey, OneToOneField):
            if type(attrs.get(field.name)) is not cls.forward_related_accessor_class:
                return False
            if (
                create_values is not None
                and field.name in create_values
                and not _safe_relation(field, create_values[field.name])
            ):
                return False
        elif cls.__module__ != "django.db.models.fields":
            return False
        if type(attrs.get(field.attname)) is not cls.descriptor_class:
            return False
        if (
            create_values is not None
            and field.name not in create_values
            and field.attname not in create_values
            and field.has_default()
            and not _safe_default(field.default)
        ):
            return False
    opts = model._meta
    return (
        not opts.proxy
        and not opts.abstract
        and not opts.parents
        and not opts.select_on_save
        and not opts.private_fields
        and standard_manager(model._base_manager)
        and model.__getattribute__ is object.__getattribute__
        and model.__setattr__ is object.__setattr__
        and all(getattr(model, name) is original for name, original in _SAVE_HOOKS.items())
        and not pre_save.has_listeners(model)
        and not post_save.has_listeners(model)
    )


async def _insert(obj: Model, fields: list, pool: Any, wrapper: Any = None) -> bool:
    """Insert once. False means the pool never sent a statement."""
    if wrapper is None:
        # An upsert or a zero-row UPDATE can run hooks before the INSERT.
        wrapper = connections[pool.alias]
    compiler = None
    try:
        statement = _orm_native_writes.compile_insert(type(obj), fields, [obj], wrapper, {})
        if statement is None:
            query = InsertQuery(type(obj))
            query.insert_values(fields, [obj])
            compiler = query.get_compiler(using=pool.alias)
            compiler.returning_fields = [obj._meta.pk]
            (statement,) = compiler.as_sql()
    except SynchronousOnlyOperation:
        return False
    rows = await pool.insert(wrapper, *statement)
    if rows is None:
        return False
    if rows:
        converted = _orm_native_writes.returning_rows(type(obj), wrapper, rows, compiler)
        obj.pk = next(iter(converted))[0]
    return True


async def _save(obj: Model, qs: QuerySet, force_insert: bool, force_update: bool, update_fields: Any) -> bool:
    """Return False only when the entire save can still run safely on a thread."""
    fields = _orm_writes._insert_fields(qs, [obj])
    if not fields or any(name in vars(obj) for name in _SAVE_HOOKS):
        return False
    # Django can refresh expressions with UPDATE/INSERT RETURNING, depending
    # on its version. Let it handle expressions and deferred values together.
    if any(not _plain_value(getattr(obj, f.attname)) for f in fields):
        return False
    if update_fields is not None:
        if type(update_fields) not in (list, tuple, set, frozenset) or not update_fields:
            return False
        update_fields = frozenset(update_fields)
        if not update_fields.issubset(obj._meta._non_pk_concrete_field_names):
            return False
    if (force_update or update_fields) and (force_insert or obj.pk is None):
        return False
    obj._prepare_related_fields_for_save(operation_name="save")
    db = await _orm_writes._writer(qs)
    if db is None:
        return False
    pool, wrapper = db
    if force_insert or obj.pk is None:
        if not await _insert(obj, fields, pool, wrapper):
            return False
    else:
        values = [
            (f, None, f.pre_save(obj, False))
            for f in fields
            if not f.primary_key and (not update_fields or f.name in update_fields or f.attname in update_fields)
        ]
        if not values:
            return False
        base = type(obj)._base_manager.using(pool.alias)
        try:
            statement = _orm_native_writes.compile_update(
                base, wrapper, {f.attname: value for f, _, value in values}, filters={"pk": obj.pk}
            )
            if statement is None:
                query = filter_for_read(base, pk=obj.pk).query.chain(UpdateQuery)
                query.add_update_fields(values)
                statement = query.get_compiler(using=pool.alias).as_sql()
            sql, params = statement
        except EmptyResultSet:
            count = 0
        except SynchronousOnlyOperation:
            return False
        else:
            count = await pool.command(wrapper, sql, params) if sql else 0
            if count is None:
                return False
        if count == 0:
            # Django 5.2 raises DatabaseError, 6.0+ a per-model subclass.
            error = getattr(type(obj), "NotUpdated", DatabaseError)
            if force_update:
                raise error("Forced update did not affect any rows.")
            if update_fields:
                raise error("Save with update_fields did not affect any rows.")
            # A confirmed zero-row UPDATE is the one case where save()
            # proceeds to INSERT. Never reissue that UPDATE.
            if not await _insert(obj, fields, pool):
                await _orm_transaction.fallback(_asave, obj, force_insert=True, using=pool.alias)
                return True
    obj._state.db = pool.alias
    obj._state.adding = False
    return True


async def asave(
    self: Model,
    *args: Any,
    force_insert: bool = False,
    force_update: bool = False,
    using: str | None = None,
    update_fields: Any = None,
) -> None:
    if (
        not args
        and type(force_insert) is bool
        and type(force_update) is bool
        and async_orm._loop_for_reads() is not None
        and _ordinary(type(self))
    ):
        # Model.save() routes with the instance hint. QuerySet.create()
        # instead routes with the original queryset and its hints.
        qs = QuerySet(model=type(self), using=using, hints={"instance": self})
        if await _save(self, qs, force_insert, force_update, update_fields):
            return
    return await _orm_transaction.fallback(
        _asave,
        self,
        *args,
        force_insert=force_insert,
        force_update=force_update,
        using=using,
        update_fields=update_fields,
    )


asave.alters_data = True


async def acreate(self: QuerySet, **kwargs: Any) -> Model:
    if async_orm._loop_for_reads() is None or not standard_queryset(self) or QuerySet.create is not _create:
        return await _orm_transaction.fallback(_acreate, self, **kwargs)
    model = self.model
    if (
        not _ordinary(model, create_values=kwargs)
        or model.__init__ is not _init
        or model.__new__ is not object.__new__
        or pre_init.has_listeners(model)
        or post_init.has_listeners(model)
        or any(name != "pk" and name not in model._meta._forward_fields_map for name in kwargs)
    ):
        return await _orm_transaction.fallback(_acreate, self, **kwargs)
    obj = model(**kwargs)
    self._for_write = True
    if not await _save(obj, self, True, False, None):
        # Do not run the constructor or defaults again after fallback.
        _orm_transaction.allow_fallback()
        await sync_to_async(lambda: obj.save(force_insert=True, using=self.db))()
    if hasattr(self, "_fetch_mode"):
        obj._state.fetch_mode = self._fetch_mode
    return obj


acreate.alters_data = True
